"""Flash dump via U-Boot serial console.

Reads the entire SPI/NAND flash contents through U-Boot's memory
display command (md.b) and saves as a binary file.

Flow:
1. sf probe 0         → detect SPI flash type and size
2. sf read ADDR 0 SZ  → read flash into RAM
3. md.b ADDR SZ       → hex dump RAM over serial
4. Parse hex output   → binary file

When ``sf probe`` finds no SPI NOR, ``nand info`` is tried: the NAND is read
with ``nand read`` around its bad blocks (which stay 0xFF in the image), so
the dump keeps flash order.

The md.b output format:
    82000000: ff ff ff ff ff ff ff ff ff ff ff ff ff ff ff ff    ................
    82000010: 48 69 53 69 6c 69 63 6f 6e 00 00 00 00 00 00 00    HiSilico........
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import zlib
from dataclasses import dataclass
from typing import Awaitable, Callable

from defib.transport.base import Transport, TransportError, TransportTimeout
from defib.uboot_tftp import run_uboot_tftp

logger = logging.getLogger(__name__)

# RAM base addresses by SoC family (from qemu-hisilicon/hw/arm/hisilicon.c)
# Used to derive safe staging address for flash readout via md.b
RAM_BASE: dict[str, int] = {
    # 0x80000000 family
    "hi3516cv100": 0x80000000,
    "hi3516cv200": 0x80000000,
    "hi3516av100": 0x80000000,
    "hi3516av200": 0x80000000,
    "hi3516cv300": 0x80000000,
    "hi3516cv500": 0x80000000,
    "hi3519v101": 0x80000000,
    "hi3516a": 0x80000000,
    "hi3516dv100": 0x80000000,
    "hi3516dv300": 0x80000000,
    "hi3518": 0x80000000,
    "hi3518ev100": 0x80000000,
    "hi3518ev200": 0x80000000,
    "hi3520d": 0x80000000,
    "hi3531": 0x80000000,
    "hi3531a": 0x80000000,
    "hi3535": 0x80000000,
    "hi3536": 0x80000000,
    "hi3519": 0x80000000,
    "hi3559v100": 0x80000000,
    # 0x40000000 family
    "hi3516ev200": 0x40000000,
    "hi3516ev300": 0x40000000,
    "hi3518ev300": 0x40000000,
    "hi3516dv200": 0x40000000,
    "gk7205v200": 0x40000000,
    "gk7205v300": 0x40000000,
    "gk7202v300": 0x40000000,
    "gk7605v100": 0x40000000,
    "gk7205v500": 0x40000000,
    "hi3516cv608": 0x40000000,
    "hi3516cv610": 0x40000000,
    "hi3516cv613": 0x40000000,
    # hi3516dv500 is the same die as hi3519dv500; the CV6xx protocol loads
    # U-Boot at 0x41000000 on both, and neither has a profile to derive it from.
    "hi3516dv500": 0x40000000,
    "hi3519dv500": 0x40000000,
}
# Offset from RAM base for flash staging area (leaves room for U-Boot)
RAM_STAGING_OFFSET = 0x2000000  # 32MB into RAM
# Common SPI flash sizes (bytes)
FLASH_SIZES = {
    "8MB": 0x800000,
    "16MB": 0x1000000,
    "32MB": 0x2000000,
}
# How long to wait for sf read to complete (large flash can be slow)
# sf read timeout: 16MB at SPI ~50MHz takes ~3s, but some chips/modes are
# much slower. 120s handles even worst-case 1MHz SPI clock.
SF_READ_TIMEOUT = 120.0
# Regex for md.b output line
# The start of an md.b line, which its text column may end with "# ".
_MD_ADDR_RE = re.compile(r"\s*[0-9a-fA-F]{8}:")

# U-Boot prints " %02x" per byte, then pads a short last row so that its
# text column lines up: the bytes are single-space separated and end at a
# blank or the line's end, so "41 42" padded and followed by the text "AB"
# stays two bytes.
MD_LINE_RE = re.compile(
    r"^([0-9a-fA-F]{8}):\s+"
    r"((?:[0-9a-fA-F]{2} ){0,15}[0-9a-fA-F]{2})(?=\s|$)"
)


def _exact_ram_staging_addr(chip: str) -> int | None:
    """Staging address for a chip known to the RAM table or a profile, else None."""
    # Board/vendor selectors use ``soc:variant`` but RAM geometry belongs to
    # the SoC.  Strip the suffix before the exact table lookup so staging does
    # not depend on the order of the broad legacy prefix fallbacks.
    chip_lower = chip.lower().split(":", 1)[0]
    # Direct match
    if chip_lower in RAM_BASE:
        return RAM_BASE[chip_lower] + RAM_STAGING_OFFSET
    # Try resolving via profile (some chips alias to others)
    try:
        from defib.profiles.loader import load_profile
        profile = load_profile(chip_lower)
        # The property raises for USB-recovery chips, which have no load
        # addresses at all — the caller then falls back to the prefix
        # lookup, which is the right answer for them.
        uboot_addr = profile.uboot_address
        # Derive RAM base from U-Boot address (aligned to 0x40000000 boundary)
        ram_base = uboot_addr & 0xF0000000
        return ram_base + RAM_STAGING_OFFSET
    except Exception:
        return None


def get_ram_staging_addr(chip: str) -> int:
    """Get safe RAM address for flash staging based on SoC type.

    Looks up the chip's RAM base from the known table, falling back to
    the profile's U-Boot load address if not found.
    """
    exact = _exact_ram_staging_addr(chip)
    if exact is not None:
        return exact
    chip_lower = chip.lower().split(":", 1)[0]
    # Last resort: use profile name for lookup
    for prefix, base in RAM_BASE.items():
        if chip_lower.startswith(prefix[:8]):
            return base + RAM_STAGING_OFFSET
    # Default for unknown chips
    return 0x82000000


def parse_md_line(line: str) -> tuple[int, bytes] | None:
    """Parse a single md.b output line into (address, data).

    Returns None if the line doesn't match the expected format.

    Example input:
        "82000000: ff ff ff ff ff ff ff ff ff ff ff ff ff ff ff ff    ................"
    Returns:
        (0x82000000, b'\\xff' * 16)
    """
    m = MD_LINE_RE.match(line.strip())
    if not m:
        return None
    addr = int(m.group(1), 16)
    hex_bytes = m.group(2).strip().split()
    data = bytes(int(b, 16) for b in hex_bytes)
    return addr, data


def parse_md_output(text: str) -> bytes:
    """Parse complete md.b output into binary data.

    Handles multi-line output, ignoring non-data lines.
    Lines are sorted by address to handle out-of-order output.
    """
    entries: list[tuple[int, bytes]] = []
    for line in text.splitlines():
        result = parse_md_line(line)
        if result:
            entries.append(result)

    if not entries:
        return b""

    entries.sort(key=lambda e: e[0])
    base_addr = entries[0][0]
    # Calculate total size from address range
    last_addr, last_data = entries[-1]
    total_size = (last_addr - base_addr) + len(last_data)

    buf = bytearray(total_size)
    for addr, data in entries:
        offset = addr - base_addr
        buf[offset:offset + len(data)] = data

    return bytes(buf)


async def _read_until_prompt(
    transport: Transport,
    prompt: bytes = b"# ",
    timeout: float = 2.0,
) -> bytes:
    """Collect bytes until a U-Boot prompt appears or timeout expires."""
    buf = bytearray()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            data = await transport.read(256, timeout=0.1)
        except TransportTimeout:
            continue
        if not data:
            continue
        buf.extend(data)
        if prompt in buf[-128:]:
            break
    return bytes(buf)


_CANCEL_LIMIT = 6.0


async def _cancel_partial_uboot_line(transport: Transport) -> None:
    """Abort a partially entered U-Boot line and return to a clean prompt.

    Ctrl-C alone: the line editor drops the line and prints a fresh prompt.
    No Enter, which would run the half-typed (maybe corrupted) line if the
    Ctrl-C was lost on this unreliable link. Waits until the console is
    quiet at a fresh prompt, so late echoes cannot spoil the retyped line.
    Raises ConsoleLost when none comes: the old line may still be in the
    editor, and anything typed now would be appended to it.
    """
    await _quiet_console(transport, quiet=0.3, limit=_CANCEL_LIMIT, every=1.0)


async def write_uboot_line_with_echo_verify(
    transport: Transport,
    cmd: str,
    *,
    retries: int = 8,
    echo_timeout: float = 0.35,
) -> None:
    """Enter a U-Boot command only after every character echoes correctly.

    The Hi3518E vendor UART path under test occasionally corrupts individual
    bytes even though the host-side Serial.write() received the right data.
    U-Boot echoes line-editor input before execution, so use that echo as an
    acknowledgement channel.  The terminating CR is sent only after every
    printable command byte has been acknowledged byte-for-byte.
    """
    encoded = cmd.encode("ascii")

    for attempt in range(1, retries + 1):
        mismatch: tuple[int, int, bytes] | None = None

        for pos, expected in enumerate(encoded):
            await transport.write(bytes((expected,)))
            try:
                echoed = await transport.read(1, timeout=echo_timeout)
            except TransportTimeout:
                echoed = b""

            if echoed != bytes((expected,)):
                mismatch = (pos, expected, echoed)
                break

        if mismatch is None:
            # Only execute after the complete line was echoed correctly.
            await transport.write(b"\r")
            await transport.flush_output()
            logger.debug(
                "UART command echo verified (%d bytes): %r", len(encoded), cmd
            )
            return

        pos, expected, echoed = mismatch
        logger.warning(
            "UART echo mismatch entering command (attempt %d/%d, pos=%d, "
            "tx=%02x, rx=%s); cancelling line and retrying",
            attempt,
            retries,
            pos,
            expected,
            echoed.hex() if echoed else "timeout",
        )
        await _cancel_partial_uboot_line(transport)

        # Clear anything that arrived after the prompt before retyping.
        try:
            avail = await transport.bytes_waiting()
            if avail:
                await transport.read(avail, timeout=0.1)
        except Exception:
            pass

    raise TransportTimeout(
        f"UART command echo verification failed after {retries} attempts: {cmd!r}"
    )


# Commands that change flash. A byte corrupted on the wire must not run as a
# different offset or length, so these are always entered echo-verified,
# whatever the caller asked for (#148: an H5SVX-50PSD-V2 on Windows received
# "sf write"/"sf read" with one byte's high bit set -- harmless only because
# it hit the command name, so U-Boot printed its usage).
#
# The echo is checked after each byte has reached U-Boot, so a byte that
# arrived as CR or LF would run the line typed so far before the mismatch is
# seen. None of the bytes these commands are built from -- lowercase letters,
# digits, "x", ".", "_" and space -- is one bit away from CR (0x0D) or LF
# (0x0A); "-" (0x2D) and "M" (0x4D) are, and do not occur in them
# (test_flash_command_bytes_cannot_flip_to_enter).
_FLASH_CHANGING_COMMAND = re.compile(
    r"^\s*(?:(?:sf|nand)\s+(?:erase|write|update)"
    r"|ubi\s+(?:create|write|remove)"
    r"|mmc\s+(?:erase|write))\b"
)


def changes_flash(cmd: str) -> bool:
    """True for a U-Boot command that erases or writes flash: sf/nand
    erase, write or update, ubi create, write or remove, mmc erase or write."""
    return _FLASH_CHANGING_COMMAND.match(cmd) is not None


async def send_command(
    transport: Transport,
    cmd: str,
    timeout: float = 5.0,
    wait_for: str | None = None,
    verify_echo: bool = False,
    require_prompt: bool = False,
) -> str:
    """Send a command to U-Boot and collect the response.

    ``verify_echo`` is intended for fragile legacy UART consoles.  When set,
    the command is entered one character at a time and U-Boot must echo every
    byte correctly before the final carriage return is sent.  This prevents a
    corrupted ``sf erase/write/read`` line from ever being executed.

    Historically callers using ``wait_for`` received the partial buffer when the
    deadline expired. Keep that behavior by default because dump/restore probes
    use timeout as capability information. Installer writes opt into strict prompt
    completion with ``require_prompt=True``.

    A command that erases or writes flash (``changes_flash``) is always
    echo-verified.
    """
    # Clear any pending input.
    try:
        avail = await transport.bytes_waiting()
        if avail > 0:
            await transport.read(avail, timeout=0.1)
    except Exception:
        pass

    logger.debug("UART CMD: %r", cmd)

    if verify_echo or changes_flash(cmd):
        await write_uboot_line_with_echo_verify(transport, cmd)
    else:
        await transport.write((cmd + "\r").encode("ascii"))

    buf = bytearray()
    start = time.monotonic()
    idle_time = 0.0

    while time.monotonic() - start < timeout:
        try:
            data = await transport.read(4096, timeout=0.1)
            if data:
                buf.extend(data)
                idle_time = 0.0
                if wait_for:
                    tail = buf[-64:].decode("ascii", errors="replace")
                    if wait_for in tail:
                        return buf.decode("ascii", errors="replace")
            else:
                idle_time += 0.1
                if not wait_for and len(buf) > 0 and idle_time > 0.5:
                    return buf.decode("ascii", errors="replace")
        except TransportTimeout:
            idle_time += 0.1
            if not wait_for and len(buf) > 0 and idle_time > 0.5:
                return buf.decode("ascii", errors="replace")
            continue

    response = buf.decode("ascii", errors="replace")
    if wait_for and require_prompt:
        partial = response.strip()[-200:] or "<no response>"
        raise TransportTimeout(
            f"Timed out waiting for {wait_for!r} after U-Boot command {cmd!r}; "
            f"partial response: {partial}"
        )
    return response


async def tftp_to_ram(
    transport: Transport,
    addr: int,
    filename: str,
    timeout: float = 120.0,
) -> str:
    """Download a file via TFTP into RAM using legacy lenient prompt handling."""

    async def run_command(command: str, command_timeout: float) -> tuple[bool, str]:
        response = await send_command(
            transport,
            command,
            timeout=command_timeout,
            wait_for="# ",
        )
        return True, response

    return await run_uboot_tftp(
        run_command,
        filename,
        addr,
        use_loadaddr=False,
        timeout=timeout,
    )


def detect_flash_from_text(text: str) -> int | None:
    """Parse flash size from any U-Boot output text.

    Recognizes patterns from boot log and sf probe output:
      "Chip:16MB"
      "SPI Nor total size: 16MB"
      "total size: 8MB"
      "0x1000000" (in flash-related context)
    """
    # Look for flash size patterns like "Chip:16MB", "total size: 16MB"
    # Use word-boundary-aware regex to avoid matching "128MB" as "8MB"
    # Search for patterns in flash-related context (near "chip", "flash", "size", "nor")
    # Mainline U-Boot's sf probe ends "..., total 8 MiB"; HiSilicon's says MB.
    for m in re.finditer(
        r"(?:chip|flash|size|nor|total)[^0-9]*?(\d+)\s*mi?b\b", text, re.IGNORECASE,
    ):
        mb = int(m.group(1))
        if mb in (4, 8, 16, 32, 64):
            return mb * 1024 * 1024

    # Fallback: any standalone NMB where N is a valid flash size
    for m in re.finditer(r"\b(\d+)\s*MB\b", text):
        mb = int(m.group(1))
        if mb in (4, 8, 16, 32, 64):
            return mb * 1024 * 1024

    # Try hex sizes — find all matches and pick valid flash sizes
    for hex_match in re.finditer(r"0x([0-9a-fA-F]{6,8})", text):
        try:
            size = int(hex_match.group(1), 16)
            # Must be a power-of-two flash size (1MB, 2MB, 4MB, 8MB, 16MB, 32MB, 64MB)
            if 0x100000 <= size <= 0x4000000 and (size & (size - 1)) == 0:
                return size
        except ValueError:
            pass

    return None


async def detect_flash(
    transport: Transport,
    on_log: Callable[[str], None] | None = None,
    boot_log: str = "",
) -> int | None:
    """Detect SPI flash size.

    First checks the boot log (already captured by the console reader),
    then falls back to running sf probe 0.

    Args:
        transport: Serial transport with U-Boot console active.
        on_log: Callback for log messages.
        boot_log: Previously captured boot/console output to search first.

    Returns flash size in bytes, or None if detection fails.
    """
    # First: check boot log we already have
    if boot_log:
        size = detect_flash_from_text(boot_log)
        if size:
            if on_log:
                on_log(f"Flash size from boot log: {size // (1024*1024)}MB")
            return size

    # Second: try sf probe 0
    if on_log:
        on_log("Probing SPI flash...")

    resp = await send_command(transport, "sf probe 0", timeout=5.0, wait_for="# ")
    size = detect_flash_from_text(resp)
    if size:
        if on_log:
            on_log(f"Detected flash: {size // (1024*1024)}MB")
        return size

    if on_log:
        on_log("Could not detect flash size automatically")
    return None


NO_UBOOT_CONSOLE = (
    "Nothing on this port answered like a U-Boot prompt. dump-flash needs "
    "U-Boot stopped at its console: interrupt autoboot, or, when the board "
    "boots straight through, load a U-Boot into RAM first with "
    "'defib burn -c <chip> -b' (it writes nothing to flash)."
)


def at_uboot_prompt(resp: str) -> bool:
    """Whether a command's answer ended at a U-Boot prompt.

    Silence, a booting kernel's log, or a Linux shell (whose ``# `` would
    otherwise pass) all mean the commands went somewhere other than U-Boot.
    """
    if re.search(r"not found|No such file or directory", resp):
        return False
    return "# " in resp[-64:] or resp.rstrip().endswith("#")


# SPI and parallel NAND chips come in powers of two; read.raw probes these.
NAND_SIZES = tuple(1 << n for n in range(24, 34))  # 16 MiB .. 8 GiB
# Room left under U-Boot's stack ("sp start" in bdinfo) for the stack itself.
STACK_MARGIN = 0x1000000
# RAM window when bdinfo says nothing of where U-Boot sits.
NAND_FALLBACK_WINDOW = 0x2000000
# One `nand read` covers at most this much: U-Boot prints nothing until a
# read ends, so a long one is indistinguishable from a hung board, and keys
# typed while it runs pile up as commands. Its budget assumes a slow
# controller; a read that overruns it is reported as such, never as an error.
NAND_READ_CHUNK = 0x800000
NAND_READ_MIN_BYTES_PER_SECOND = 128 * 1024
NAND_READ_TIMEOUT_FLOOR = 30.0


def size_text(n: int) -> str:
    """A byte count as people read it: 128 MiB, 1152 KiB, or bytes."""
    if n and n % (1 << 20) == 0:
        return f"{n >> 20} MiB"
    if n and n % 1024 == 0:
        return f"{n >> 10} KiB"
    return f"{n} bytes"


def parse_size(text: str) -> int:
    """A flash size as typed: 16MB, 128M, 128MiB, 1G, 0x8000000 or 8388608."""
    m = re.fullmatch(r"\s*(\d+)\s*([KMG])(?:i?B)?\s*", text, re.IGNORECASE)
    if m:
        return int(m.group(1)) << {"K": 10, "M": 20, "G": 30}[m.group(2).upper()]
    return int(text.strip(), 0)


async def _uboot_strict(transport: Transport, cmd: str, timeout: float) -> str:
    """Run one command of the NAND path, so that its answer is its own.

    The line is typed with every character's echo checked before Enter, so
    a busy U-Boot (still in an earlier read) or a dropped byte stops it
    instead of running something else, and stale output cannot pass for
    this command's. A missing prompt is a timeout, not a failed command.
    """
    try:
        return await send_command(
            transport, cmd, timeout=timeout, wait_for="# ",
            verify_echo=True, require_prompt=True,
        )
    except TransportTimeout as exc:
        raise RuntimeError(
            f"U-Boot did not finish '{cmd}' within {timeout:.0f} s ({exc}). It may "
            "still be busy: power-cycle the board and load U-Boot again before "
            "retrying."
        ) from exc


@dataclass(frozen=True)
class NandFlash:
    """What ``nand info``, ``nand bad`` and the size probe found."""

    size: int
    erase_size: int
    bad_blocks: tuple[int, ...]
    page_size: int | None = None  # from ``nand info``, when it says


async def detect_nand(
    transport: Transport,
    ram_addr: int,
    size: int | None = None,
    on_log: Callable[[str], None] | None = None,
) -> NandFlash | None:
    """Find a NAND through U-Boot's ``nand`` command, or None if there is none.

    See probe_nand(); this runs it on a U-Boot console transport.
    """
    async def run(cmd: str, timeout: float, strict: bool) -> str:
        if strict:
            return await _uboot_strict(transport, cmd, timeout)
        return await send_command(transport, cmd, timeout=timeout, wait_for="# ")

    return await probe_nand(run, ram_addr, size, on_log)


async def probe_nand(
    run: Callable[[str, float, bool], Awaitable[str]],
    ram_addr: int,
    size: int | None = None,
    on_log: Callable[[str], None] | None = None,
) -> NandFlash | None:
    """Find a NAND through U-Boot's ``nand`` command, or None if there is none.

    ``run(cmd, timeout, strict)`` runs one U-Boot command and returns its
    output; ``strict`` asks for the echo-checked form where it matters.

    ``nand info`` gives the erase block but not the chip size, so the size is
    the largest power of two at which ``nand read.raw`` of the last block's
    first page gets past argument checking: beyond the end U-Boot answers
    "Offset exceeds device limit" before it reads anything. Whether the read
    itself then succeeds does not matter (the last blocks may hold the bad
    block table, and a controller may refuse raw reads). The probe reads at
    most one page and its OOB into ``ram_addr``. ``size``, when given, skips
    the probe.
    """
    resp = await run("nand info", 5.0, False)
    m = re.search(r"Device \d+:.*?sector size (\d+) KiB", resp)
    if not m:
        return None
    erase = int(m.group(1)) * 1024
    page_m = re.search(r"Page size\s+(\d+)\s*b", resp)
    page = int(page_m.group(1)) if page_m else None

    given = size is not None
    if size is None:
        # Only "exceeds" ends the probe. Any other answer (a usage line, an
        # unknown command, text of something else) would otherwise end it
        # early and pass a short chip for a whole one.
        for cand in NAND_SIZES:
            r = await run(f"nand read.raw 0x{ram_addr:x} 0x{cand - erase:x} 1", 10.0, True)
            if "exceeds" in r:
                break
            if "bytes read:" not in r:
                raise RuntimeError(
                    "Found a NAND, but could not probe its size; specify it with "
                    f"--size (e.g. --size 128MB). U-Boot said: {r.strip()[-200:]}"
                )
            size = cand
        if size is None:
            raise RuntimeError(
                "Found a NAND, but U-Boot would not tell its size. "
                "Specify it with --size."
            )

    resp = await run("nand bad", 60.0, True)
    bad = sorted({
        int(b, 16) for b in re.findall(r"(?m)^\s+([0-9a-fA-F]{8,16})\s*$", resp)
        if int(b, 16) < size
    })
    if on_log:
        on_log(
            f"NAND: {size_text(size)}{' to read (--size)' if given else ''}, "
            f"{erase // 1024} KiB blocks, {len(bad)} bad"
            + (": " + ", ".join(f"0x{b:x}" for b in bad) if bad else "")
        )
    return NandFlash(size, erase, tuple(bad), page)


async def nand_ram_window(
    transport: Transport, ram_addr: int, erase_size: int,
) -> int:
    """How much NAND can be staged at ``ram_addr`` in one go.

    NOR fits in RAM whole; a NAND may not (512 MiB of it on a 1 GiB board
    with U-Boot relocated to 0x5ff00000). U-Boot's stack start bounds what
    is free above the staging address.
    """
    resp = await _uboot_strict(transport, "bdinfo", 10.0)
    m = (re.search(r"sp start\s*=\s*(0x[0-9a-fA-F]+)", resp)
         or re.search(r"relocaddr\s*=\s*(0x[0-9a-fA-F]+)", resp))
    if m:
        window = int(m.group(1), 16) - STACK_MARGIN - ram_addr
    else:
        window = NAND_FALLBACK_WINDOW
    window -= window % erase_size
    if window <= 0:
        raise RuntimeError(
            f"No room in RAM at 0x{ram_addr:x} below U-Boot for a NAND block"
        )
    return window


async def stage_nand(
    transport: Transport,
    nand: NandFlash,
    ram_addr: int,
    offset: int,
    length: int,
    on_log: Callable[[str], None] | None = None,
) -> None:
    """Read ``length`` bytes of NAND from ``offset`` into RAM, in flash order.

    ``nand read`` skips bad blocks, which would shift everything after one,
    so each read covers only a run of good blocks and the bad ones are
    filled with 0xFF. Reads are at most NAND_READ_CHUNK long. One that
    U-Boot answers with an error is read again block by block; a block that
    still fails ends the dump, since what U-Boot left in RAM for it is
    unknown and a backup must not carry it unmarked. U-Boot's own words go
    into the error.
    """
    block = nand.erase_size
    chunk = max(block, NAND_READ_CHUNK - NAND_READ_CHUNK % block)
    bad = set(nand.bad_blocks)
    end = offset + length
    pos = offset
    done = 0
    next_report = 0x1000000
    started = time.monotonic()
    while pos < end:
        is_bad = pos in bad
        run_end = pos + block
        while run_end < end and (run_end in bad) == is_bad and (
            is_bad or run_end - pos < chunk
        ):
            run_end += block
        run_end = min(run_end, end)
        n = run_end - pos
        dst = ram_addr + (pos - offset)
        if is_bad:
            await _uboot_strict(transport, f"mw.b 0x{dst:x} 0xff 0x{n:x}", 30.0)
        else:
            resp = await _nand_read(transport, dst, pos, n)
            if "read: OK" not in resp:
                for b in range(pos, run_end, block):
                    bn = min(block, run_end - b)
                    resp = await _nand_read(transport, dst + (b - pos), b, bn)
                    if "read: OK" not in resp:
                        raise RuntimeError(
                            f"nand read of the block at 0x{b:x} failed; the dump "
                            "stops rather than keep unknown bytes. U-Boot said: "
                            f"{resp.strip()[-200:]}"
                        )
        pos = run_end
        done += n
        if on_log and (pos == end or done >= next_report):
            next_report = done + 0x1000000
            secs = max(time.monotonic() - started, 1e-3)
            on_log(
                f"  NAND read to 0x{pos:x}: {done // 1024} KiB in {secs:.0f} s "
                f"({done / 1024 / secs:.0f} KiB/s)"
            )


async def _nand_read(transport: Transport, dst: int, offset: int, n: int) -> str:
    return await _uboot_strict(
        transport, f"nand read 0x{dst:x} 0x{offset:x} 0x{n:x}",
        NAND_READ_TIMEOUT_FLOOR + n / NAND_READ_MIN_BYTES_PER_SECOND,
    )


async def probe_flash(
    transport: Transport,
    ram_addr: int,
    flash_size: int | None,
    on_log: Callable[[str], None] | None = None,
    boot_log: str = "",
) -> tuple[int, NandFlash | None]:
    """Size the flash: SPI NOR through ``sf probe``, else NAND.

    Returns the size to dump and, for NAND, its geometry. NOR boards see
    exactly the commands they always did; ``nand info`` is sent only after
    ``sf probe`` came up empty.
    """
    probe = ""
    nor_size = flash_size
    if nor_size is None:
        nor_size = await detect_flash(transport, on_log, boot_log=boot_log)
    if nor_size is not None:
        # Always run sf probe before sf read — even if we already know the
        # flash size from boot log. Without sf probe, the SPI flash subsystem
        # isn't initialized and sf read silently writes nothing to RAM.
        if on_log:
            on_log("Probing SPI NOR flash...")
        probe = await send_command(transport, "sf probe 0", timeout=5.0, wait_for="# ")
        if not at_uboot_prompt(probe):
            raise RuntimeError(NO_UBOOT_CONSOLE)
        # OpenIPC's NAND builds have no sf at all: "Unknown command 'sf'"
        # is no NOR, not a probe that went through.
        if not any(w in probe.lower() for w in ("error", "fail", "unknown command")):
            return nor_size, None

    # A size read off the boot log is a NOR guess (it may be a NAND read
    # offset such as 0x100000); only a size the caller gave skips the probe.
    nand = await detect_nand(transport, ram_addr, flash_size, on_log)
    if nand is not None:
        return min(flash_size or nand.size, nand.size), nand

    if probe:
        raise RuntimeError(f"sf probe failed: {probe.strip()}")
    resp = await send_command(transport, "", timeout=2.0, wait_for="# ")
    if not at_uboot_prompt(resp):
        raise RuntimeError(NO_UBOOT_CONSOLE)
    raise RuntimeError("Could not detect flash size. Specify manually with --size.")


async def _detect_crc32(transport: Transport, tries: int = 3) -> bool:
    """Whether U-Boot has crc32: yes, or an explicit "Unknown command".

    Only "Unknown command" turns verification off. An answer that says
    neither (a garbled line, firmware#3101) is asked again, and if it stays
    unclear the dump stops: carrying on unverified on a line that loses
    bytes would save a corrupt image as good.
    """
    for _ in range(tries):
        try:
            resp = await send_command(
                transport, "crc32 0 0", timeout=3.0, wait_for="# ", verify_echo=True,
            )
        except ConsoleLost:
            raise
        except TransportTimeout:
            resp = ""
        text = resp.lower()
        if "unknown command" in text:
            return False
        # A supported crc32 prints a checksum or its usage text.
        if re.search(r"==>\s*[0-9a-f]{8}|crc32 for", text) or (
            "usage:" in text and "crc32" in text
        ):
            return True
        await _quiet_console(transport)
    raise RuntimeError(
        f"crc32 gave no clear answer in {tries} tries, so the dump could not be "
        "verified; the serial line is probably losing bytes. Check the wiring "
        "and rerun."
    )


async def _get_device_crc32(
    transport: Transport, addr: int, size: int, timeout: float = 5.0
) -> int | None:
    """Run crc32 on the device and parse the result.

    U-Boot crc32 output: "CRC32 for 42000000 ... 42000fff ==> abcd1234"
    """
    cmd = f"crc32 0x{addr:x} 0x{size:x}"
    resp = await send_command(transport, cmd, timeout=timeout, wait_for="# ", verify_echo=True)
    # Parse "==> XXXXXXXX" pattern
    m = re.search(r"==>\s*([0-9a-fA-F]{8})", resp)
    if m:
        return int(m.group(1), 16)
    return None


class ConsoleLost(TransportError):
    """U-Boot did not come back to its prompt; typing more would be lost."""


def _ends_at_prompt(buf: bytes | bytearray) -> bool:
    """Whether the last line is a prompt: ends in "#" (or mainline's "=>")
    and is no md line.

    An md.b line may end in "# " from its text column; it starts with its
    address, a prompt does not.
    """
    lines = bytes(buf[-160:]).decode("ascii", errors="replace").splitlines()
    last = next((ln for ln in reversed(lines) if ln.strip()), "")
    return last.rstrip().endswith(("#", "=>")) and not _MD_ADDR_RE.match(last)


async def _quiet_console(
    transport: Transport, quiet: float = 0.5, limit: float = 30.0, every: float = 2.0,
) -> None:
    """Stop what U-Boot is printing (Ctrl-C) and get its prompt back.

    U-Boot's md checks for Ctrl-C after every line, so an md.b whose answer
    was cut short stops here instead of running on under the next command.
    Ctrl-C is sent again every ``every`` seconds until the console has gone
    quiet at a prompt: at an idle prompt, or over a half-typed line, it only
    prints "<INTERRUPT>" and a fresh prompt, so a repeat is harmless, and a
    key lost on a marginal line gets another chance (firmware#3101 lost the
    one Ctrl-C and Enter it used to get). Nothing but Ctrl-C is typed: an
    empty Enter would rerun the last md.b. Raises ConsoleLost when no
    prompt comes back within ``limit``.
    """
    buf = bytearray()
    now = time.monotonic()
    end = now + limit
    next_ctrlc = last = now
    while time.monotonic() < end:
        # A prompt waiting out its quiet spell gets no Ctrl-C on top: a
        # slow answer to the last one is still an answer.
        if time.monotonic() >= next_ctrlc and not _ends_at_prompt(buf):
            await transport.write(b"\x03")
            next_ctrlc = time.monotonic() + every
        try:
            data = await transport.read(4096, timeout=0.1)
        except TransportTimeout:
            data = b""
        if data:
            buf.extend(data)
            last = time.monotonic()
        elif time.monotonic() - last >= quiet and _ends_at_prompt(buf):
            return
    raise ConsoleLost(
        f"U-Boot did not return to its prompt within {limit:.0f} s of Ctrl-C; "
        "power-cycle the board, load U-Boot again, and rerun the same command "
        "to resume."
    )


_RESUME_HINT = (
    "What was read so far is kept: power-cycle the board, load U-Boot again "
    "and rerun the same command to resume from there."
)


async def _md_read(
    transport: Transport, addr: int, n: int, timeout: float = 15.0,
) -> bytes:
    """``md.b`` one window: exactly its ``n`` bytes, or b"" if the answer is not whole.

    md.b prints the bytes as text as well, so "# " in the data is no prompt
    (a NAND boot image at 0x8000 had one, firmware#3101): the answer ends at
    a prompt after the window's last line. Only lines for addresses inside
    the window count, so output left over from an earlier command cannot
    pass for this one's. An answer that does not end is stopped with Ctrl-C.
    """
    try:
        avail = await transport.bytes_waiting()
        if avail:
            await transport.read(avail, timeout=0.1)
    except Exception:
        pass
    # Typed with its echo checked: a digit flipped on the way in would make
    # it read another address, and one U-Boot may not touch aborts and
    # resets the board (firmware#3101).
    await write_uboot_line_with_echo_verify(transport, f"md.b 0x{addr:x} 0x{n:x}")

    buf = bytearray()
    deadline = time.monotonic() + timeout
    done = False
    while time.monotonic() < deadline:
        try:
            data = await transport.read(4096, timeout=0.1)
        except TransportTimeout:
            continue
        if not data:
            continue
        buf.extend(data)
        if _ends_at_prompt(buf):
            done = True
            break
    if not done:
        await _quiet_console(transport)
        return b""

    got = bytearray(n)
    seen: set[int] = set()
    for line in buf.decode("ascii", errors="replace").splitlines():
        entry = parse_md_line(line)
        if entry is None:
            continue
        a, data = entry
        off = a - addr
        if off < 0 or off >= n or off % 16 or len(data) != min(16, n - off):
            continue
        got[off:off + len(data)] = data
        seen.add(off)
    if len(seen) != (n + 15) // 16:
        return b""
    return bytes(got)


async def verify_and_repair(
    transport: Transport,
    output_path: str,
    ram_addr: int,
    size: int,
    on_log: Callable[[str], None] | None = None,
    block: int = 0x10000,
    chunk: int = 0x1000,
    max_retries: int = 5,
) -> int:
    """Check the whole file against the copy in RAM, and re-read what differs.

    The per-chunk check in the dump loop only covers chunks read in this run:
    a resumed dump keeps whatever the earlier run wrote, and a chunk is kept
    unverified when the check itself fails on the wire. This compares the
    whole file with one ``crc32`` of the RAM copy; on a mismatch it narrows
    down by ``block`` and re-reads each differing ``chunk`` until it matches,
    writing it to the file at once, so a later failure keeps the repairs
    made so far. Raises if a chunk never matches, or if the device never
    answers a ``crc32`` (the image is then unverified, not known bad).
    Returns the number of chunks rewritten.
    """
    import zlib

    async def device_crc(addr: int, n: int, timeout: float = 5.0) -> int:
        for _ in range(3):
            try:
                crc = await _get_device_crc32(transport, addr, n, timeout)
            except ConsoleLost:
                raise
            except TransportTimeout:  # the line's echo never came back right
                crc = None
            if crc is not None:
                return crc
            await _quiet_console(transport)
        raise RuntimeError(
            f"No crc32 answer for 0x{addr:x}+0x{n:x}: the dump could not be verified"
        )

    # crc32 runs at a few MB/s on the slowest SoCs
    whole_timeout = 5.0 + size / (1 << 20)
    with open(output_path, "rb") as src:
        data = bytearray(src.read(size))
    if len(data) != size:
        raise RuntimeError(f"{output_path} holds {len(data)} bytes, expected {size}")

    if await device_crc(ram_addr, size, whole_timeout) == zlib.crc32(data):
        if on_log:
            on_log("Whole-image CRC32 matches the device")
        return 0

    if on_log:
        on_log("Whole-image CRC32 differs from the device, re-reading what differs")
    fixed = 0
    with open(output_path, "r+b") as f:
        for boff in range(0, size, block):
            bend = min(boff + block, size)
            if await device_crc(ram_addr + boff, bend - boff) == zlib.crc32(data[boff:bend]):
                continue
            for off in range(boff, bend, chunk):
                n = min(chunk, bend - off)
                want = await device_crc(ram_addr + off, n)
                if want == zlib.crc32(data[off:off + n]):
                    continue
                for _ in range(max_retries + 1):
                    try:
                        got = await _md_read(transport, ram_addr + off, n)
                    except ConsoleLost:
                        raise
                    except TransportTimeout:
                        await _quiet_console(transport)
                        continue
                    if len(got) == n and zlib.crc32(got) == want:
                        data[off:off + n] = got
                        f.seek(off)
                        f.write(got)
                        f.flush()
                        fixed += 1
                        break
                else:
                    raise RuntimeError(f"Could not read a matching copy of 0x{off:x}")

    if await device_crc(ram_addr, size, whole_timeout) != zlib.crc32(data):
        raise RuntimeError("Whole-image CRC32 still differs from the device after repair")
    if on_log:
        on_log(f"Re-read {fixed} chunk(s); whole-image CRC32 now matches the device")
    return fixed


async def detect_ram_staging_addr(
    transport: Transport,
    on_log: Callable[[str], None] | None = None,
) -> int:
    """Ask the running U-Boot where DRAM is, for callers that know no chip.

    There is no safe guess: DRAM starts at 0x40000000 on ev200-era parts and
    at 0x80000000 on older ones, and an ``sf read`` aimed at the wrong half
    wedges U-Boot.  Mainline ``bdinfo`` reports the bank start; vendor builds
    without it (XM's xm720x0200 U-Boot) usually still carry ``soc=`` in the
    env.  When neither answers, refuse rather than guess.
    """
    bdinfo = await send_command(transport, "bdinfo", timeout=3.0, wait_for="# ")
    m = re.search(r"(?:->\s*start|memstart)\s*=\s*(0x[0-9a-fA-F]+)", bdinfo)
    if m:
        ram_base = int(m.group(1), 16)
        if on_log:
            on_log(f"DRAM start from bdinfo: 0x{ram_base:08x}")
        return ram_base + RAM_STAGING_OFFSET

    resp = await send_command(transport, "printenv soc", timeout=3.0, wait_for="# ")
    m = re.search(r"(?m)^soc=([\w:.-]+)\s*$", resp)
    if m:
        addr = _exact_ram_staging_addr(m.group(1))
        if addr is not None:
            if on_log:
                on_log(f"SoC from U-Boot env: {m.group(1)}")
            return addr

    if not (at_uboot_prompt(bdinfo) or at_uboot_prompt(resp)):
        raise RuntimeError(NO_UBOOT_CONSOLE)
    raise RuntimeError(
        "Could not tell where this board's RAM is (no bdinfo, no known soc= "
        "in the U-Boot env). Pass the chip with -c, e.g. -c gk7205v200."
    )


def sf_read_ok(resp: str) -> bool:
    """Whether ``sf read`` answered as a successful read.

    Mainline U-Boot says "Read: OK". U-Boot 2010.06, which the older HiSilicon
    SDKs and OpenIPC's legacy hi3516cv300 build ship, prints nothing at all on
    success and returns to the prompt. Only that exact shape counts: the echo,
    then the prompt with no other output. Anything else without "Read: OK"
    (an error, a usage line, a mainline answer cut short, a timeout before
    the prompt) is a failure. The content check that follows still judges
    the bytes.
    """
    if "Read: OK" in resp:
        return True
    lines = [ln.strip() for ln in resp.replace("\r", "\n").split("\n")]
    lines = [ln for ln in lines if ln and not ln.startswith("sf read")]
    return len(lines) == 1 and lines[0].endswith("#")


async def dump_flash(
    transport: Transport,
    output_path: str,
    flash_size: int | None = None,
    ram_addr: int | None = None,
    chip: str = "",
    on_progress: Callable[[int, int], None] | None = None,
    on_log: Callable[[str], None] | None = None,
    on_stats: Callable[[dict[str, object]], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    boot_log: str = "",
) -> int:
    """Dump entire flash to a binary file via U-Boot md.b command.

    Args:
        transport: Serial transport with U-Boot console active.
        output_path: Path to save the binary dump.
        flash_size: Flash size in bytes (auto-detected if None).
        ram_addr: RAM address to load flash contents into.
        chip: SoC name that picks ``ram_addr`` when it is not given; with
            neither, the address is asked from U-Boot itself.
        on_progress: Callback(bytes_done, bytes_total).
        on_log: Callback for log messages.

    Returns:
        Number of bytes dumped.

    Raises:
        RuntimeError: If flash detection or reading fails.
    """

    # Resolve RAM staging address
    if ram_addr is None:
        # Only an exact table/profile hit is trusted: a mistyped -c must not
        # reach get_ram_staging_addr()'s prefix or 0x82000000 fallbacks.
        if chip:
            ram_addr = _exact_ram_staging_addr(chip)
            if ram_addr is None and on_log:
                on_log(f"Unknown chip {chip!r}; asking U-Boot where RAM is")
        if ram_addr is None:
            ram_addr = await detect_ram_staging_addr(transport, on_log)
    if on_log:
        on_log(f"RAM staging address: 0x{ram_addr:08x}")

    flash_size, nand = await probe_flash(
        transport, ram_addr, flash_size, on_log, boot_log=boot_log,
    )
    size_mb = flash_size / (1024 * 1024)

    if nand is not None:
        window = await nand_ram_window(transport, ram_addr, nand.erase_size)
        if window < flash_size:
            raise RuntimeError(
                f"{size_mb:.0f} MiB of NAND does not fit in RAM below U-Boot "
                f"({window // (1024 * 1024)} MiB free at 0x{ram_addr:08x}). "
                "Dump it with --tftp, which reads it in parts, or pass a "
                "smaller --size."
            )
        if on_log:
            on_log(f"Reading {size_text(flash_size)} of NAND into RAM at 0x{ram_addr:08x}...")
            if flash_size > 0x1000000:
                on_log(
                    "md.b over 115200 baud moves about 2 KiB/s, so this takes "
                    f"~{flash_size / 2400 / 3600:.0f} h; --tftp takes minutes"
                )
        await stage_nand(transport, nand, ram_addr, 0, flash_size, on_log)
    else:
        if on_log:
            on_log(f"Reading {size_text(flash_size)} of flash into RAM at 0x{ram_addr:08x}...")
        cmd = f"sf read 0x{ram_addr:x} 0x0 0x{flash_size:x}"
        resp = await send_command(transport, cmd, timeout=SF_READ_TIMEOUT, wait_for="# ")
        if not sf_read_ok(resp):
            raise RuntimeError(
                f"sf read failed or timed out. Response: {resp.strip()[-200:]}"
            )

    # Sanity check: read first 16 bytes and verify they look like flash content.
    # Valid SPI NOR flash starts with ARM vectors (0xEA branch opcodes) or
    # a bootloader header — never all-zeros, all-0xFF, or all-0x55.
    check_resp = await send_command(
        transport, f"md.b 0x{ram_addr:x} 10", timeout=5.0, wait_for="# ",
        verify_echo=True,
    )
    check_data = parse_md_output(check_resp)
    # NAND reads were each checked for "read: OK", and an erased or bad
    # first block is legitimately all 0xFF there.
    if len(check_data) >= 16 and nand is None:
        # Detect garbage patterns
        unique = len(set(check_data[:16]))
        all_same = unique == 1
        if all_same:
            bad_byte = check_data[0]
            raise RuntimeError(
                f"Flash read sanity check failed: first 16 bytes are all "
                f"0x{bad_byte:02x}. This usually means sf probe/sf read "
                f"failed silently. Try running 'sf probe 0' manually first."
            )
        if on_log:
            on_log(f"Sanity check OK: first bytes {check_data[:4].hex()}")

    # Detect if U-Boot has crc32 command for per-block verification
    has_crc32 = await _detect_crc32(transport)
    if on_log:
        if has_crc32:
            on_log("CRC32 verification enabled")
        else:
            on_log("CRC32 not available — dumping without verification")

    if on_log:
        on_log(f"Dumping {size_text(flash_size)} via md.b...")

    chunk_size = 0x1000  # 4KB chunks
    max_retries = 5

    # Resume support: if output file exists with partial data, continue
    # from where it left off instead of starting over.
    import os
    offset = 0
    file_mode = "wb"
    if os.path.exists(output_path):
        existing = os.path.getsize(output_path)
        # Round down to chunk boundary
        resume_offset = (existing // chunk_size) * chunk_size
        if 0 < resume_offset < flash_size:
            offset = resume_offset
            file_mode = "r+b"
            if on_log:
                pct = offset * 100 // flash_size
                on_log(f"Resuming from 0x{offset:x} ({pct}% already done)")
        elif existing == flash_size and has_crc32:
            # A complete file from an earlier run: check it, repair what differs
            offset = flash_size
            file_mode = "r+b"
            if on_log:
                on_log("Output file is complete; verifying it against the device")

    verified = 0
    errors = 0
    retries_total = 0
    start_time = time.monotonic()

    with open(output_path, file_mode) as f:
        if offset > 0:
            f.seek(offset)
        while offset < flash_size:
            remaining = min(chunk_size, flash_size - offset)
            addr = ram_addr + offset
            chunk_data = b""

            for attempt in range(max_retries + 1):
                try:
                    chunk_data = await _md_read(transport, addr, remaining)
                except ConsoleLost:
                    f.truncate(offset)
                    raise
                except Exception as exc:
                    # Transport error (serial disconnect, timeout, etc.)
                    retries_total += 1
                    if attempt < max_retries:
                        if on_log:
                            on_log(f"Transport error at 0x{offset:x}: {exc}, retry {attempt + 1}")
                        # Back to a prompt before retyping; an empty Enter
                        # would rerun the last md.b.
                        try:
                            await _quiet_console(transport)
                        except ConsoleLost:
                            f.truncate(offset)
                            raise
                        continue
                    f.truncate(offset)
                    raise RuntimeError(
                        f"Could not read 0x{offset:x} after {max_retries} retries ({exc}). "
                        f"{_RESUME_HINT}"
                    ) from exc

                if len(chunk_data) == 0:
                    retries_total += 1
                    if attempt < max_retries:
                        if on_log:
                            on_log(f"Retry {attempt + 1}: no data at 0x{offset:x}")
                        continue
                    f.truncate(offset)
                    raise RuntimeError(
                        f"md.b never gave a whole copy of 0x{offset:x} "
                        f"(0x{remaining:x} bytes) in {max_retries + 1} tries. {_RESUME_HINT}"
                    )

                # With crc32 a chunk is kept only once the device has
                # confirmed it: a hex digit flipped on the wire still parses
                # (firmware#3101 got "baudrate=1152?0" into a dump that way).
                if has_crc32:
                    import zlib
                    local_crc = zlib.crc32(chunk_data) & 0xFFFFFFFF
                    try:
                        device_crc = await _get_device_crc32(transport, addr, remaining)
                    except ConsoleLost:
                        f.truncate(offset)
                        raise
                    except Exception:
                        device_crc = None
                    if device_crc != local_crc:
                        errors += 1
                        retries_total += 1
                        if attempt < max_retries:
                            if on_log:
                                dev = "?" if device_crc is None else f"{device_crc:08x}"
                                on_log(
                                    f"CRC mismatch at 0x{offset:x} "
                                    f"(local={local_crc:08x} device={dev}), "
                                    f"retry {attempt + 1}"
                                )
                            try:
                                await _quiet_console(transport)
                            except ConsoleLost:
                                f.truncate(offset)
                                raise
                            continue
                        f.truncate(offset)
                        raise RuntimeError(
                            f"0x{offset:x} never matched the device's crc32 in "
                            f"{max_retries + 1} tries. {_RESUME_HINT}"
                        )
                    verified += 1
                break

            f.write(chunk_data)
            offset += len(chunk_data)

            if on_progress:
                on_progress(offset, flash_size)

            # Check for cancellation between blocks
            if is_cancelled is not None and is_cancelled():
                if on_log:
                    on_log(f"Cancelled at {offset // 1024}KB / {flash_size // 1024}KB")
                break

            if on_stats:
                elapsed = time.monotonic() - start_time
                total_blocks = (flash_size + chunk_size - 1) // chunk_size
                blocks_done = offset // chunk_size
                bps = offset / elapsed if elapsed > 0 else 0
                eta = (flash_size - offset) / bps if bps > 0 else 0
                on_stats({
                    "blocks_done": blocks_done,
                    "blocks_total": total_blocks,
                    "verified": verified,
                    "errors": errors,
                    "retries": retries_total,
                    "elapsed_s": elapsed,
                    "bytes_per_s": bps,
                    "eta_s": eta,
                    "crc_enabled": has_crc32,
                })

    if has_crc32 and offset == flash_size:
        await verify_and_repair(transport, output_path, ram_addr, flash_size, on_log)

    if on_log:
        msg = f"Flash dump saved: {output_path} ({offset} bytes)"
        if has_crc32:
            total_blocks = (flash_size + chunk_size - 1) // chunk_size
            msg += f" — {verified}/{total_blocks} blocks verified"
            if errors:
                msg += f", {errors} errors"
        on_log(msg)

    return offset


# tftpput sends 8 MiB in a few seconds on a 100 Mbit link; allow for a slow
# one (10 Mbit half duplex, retransmits) on top of a floor for small flashes.
TFTPPUT_MIN_TIMEOUT = 60.0
TFTPPUT_BYTES_PER_SECOND = 200 * 1024
# U-Boot's TFTP timer (tftptimeout, 5 s by default). Up to 2022.10 at least,
# tftpput arms it once and never on an ACK, so it goes off every 5 s of a
# healthy upload and gives up after tftptimeoutcountmax (10) of them: any
# upload past about 55 s fails with "Retry count exceeded". Each 16-bit
# block-number wrap clears the count, too seldom to help.
UBOOT_TFTP_TIMER = 5.0
# U-Boot raises a tftptimeout below this to it.
UBOOT_TFTP_TIMER_MIN = 1.0


def _tftpput_timeout(size: int) -> float:
    """How long defib waits for an upload of ``size`` bytes."""
    return TFTPPUT_MIN_TIMEOUT + size / TFTPPUT_BYTES_PER_SECOND


def _tftp_timeout_count_max(size: int, timer: float = UBOOT_TFTP_TIMER) -> int:
    """A tftptimeoutcountmax that lets a ``size``-byte tftpput run as long as
    defib waits for it, with U-Boot's timer going off every ``timer`` seconds
    on a healthy link."""
    return int(_tftpput_timeout(size) / max(timer, UBOOT_TFTP_TIMER_MIN)) + 10


def _tftp_timer_seconds(value: str | None) -> float:
    """U-Boot's TFTP timer interval for a tftptimeout value (milliseconds),
    or the default when it is unset or not a number."""
    if not value:
        return UBOOT_TFTP_TIMER
    try:
        ms = int(value.strip(), 10)
    except ValueError:
        return UBOOT_TFTP_TIMER
    return max(ms / 1000, UBOOT_TFTP_TIMER_MIN)


def _upload_name() -> str:
    """A fresh, unguessable upload name per dump.

    The server takes this one name only, so another host on the network
    cannot get its own data in first under a name it could predict.
    """
    import secrets

    return f"defib-dump-{secrets.token_hex(8)}.bin"


# What U-Boot prints when a tftpput cannot succeed; seeing one ends the wait
# for the upload early.
_TFTPPUT_FAILURES = (
    "unknown command", "retry count exceeded", "tftp error", "could not",
    "no ethernet found", "usage:",
)


async def _tftpput(
    transport: Transport, proto: object, name: str, command: str, timeout: float,
) -> tuple[bytes | None, str]:
    """Run ``tftpput`` and wait for its upload to arrive in full.

    Completion is the upload itself, not a prompt: a prompt seen right
    after the command was sent may belong to the command before it, and the
    console says nothing about the data until the transfer is over. The
    console is watched only for failures, to stop waiting early.
    """
    from defib.network.tftp_server import TFTPServerProtocol

    assert isinstance(proto, TFTPServerProtocol)
    try:
        avail = await transport.bytes_waiting()
        if avail:
            await transport.read(avail, timeout=0.1)
    except Exception:
        pass
    # Typed with every key's echo checked: one key that reached a board as a
    # backspace ate the space before the file name, and U-Boot ran
    # "tftpput <addr> <size><name>" (firmware#3101).
    try:
        await write_uboot_line_with_echo_verify(transport, command)
    except TransportTimeout as exc:
        raise RuntimeError(
            f"U-Boot did not echo '{command}' back intact ({exc}). If it is still "
            "busy, power-cycle the board and load U-Boot again before retrying."
        ) from exc

    upload = asyncio.ensure_future(proto.wait_for_upload(name, timeout=timeout))
    console = bytearray()
    try:
        while not upload.done():
            try:
                chunk = await transport.read(4096, timeout=0.2)
            except TransportTimeout:
                continue
            console.extend(chunk)
            text = console.decode("ascii", errors="replace").lower()
            if any(f in text for f in _TFTPPUT_FAILURES):
                # Let a retrying client finish printing before reporting.
                if b"# " not in console[-128:]:
                    console.extend(await _read_until_prompt(transport, timeout=5.0))
                if not _ends_at_prompt(console):
                    console.extend(await _stop_tftpput(transport))
                return None, console.decode("ascii", errors="replace")
        data = upload.result()
    finally:
        if not upload.done():
            upload.cancel()
    if data is None:
        # defib stopped waiting, but U-Boot may go on retrying for as long
        # as tftptimeoutcountmax lets it; stop it, so the board is ready for
        # a retry.
        console.extend(await _stop_tftpput(transport))
        return None, console.decode("ascii", errors="replace")
    # U-Boot prints its summary and prompt after the last ACK; that may have
    # been read already, while the upload was being marked complete.
    if b"# " not in console[-128:]:
        console.extend(await _read_until_prompt(transport, timeout=10.0))
    return data, console.decode("ascii", errors="replace")


async def _stop_tftpput(transport: Transport) -> bytes:
    """Ctrl-C a tftpput still running (U-Boot's net loop checks for it) and
    get the prompt back. Returns a note for the error message if it did not
    come back."""
    try:
        await _quiet_console(transport, limit=15.0)
    except ConsoleLost:
        return (
            b"\n[defib: U-Boot did not return to its prompt after Ctrl-C and may "
            b"still be busy; power-cycle the board before retrying]"
        )
    return b""


async def dump_flash_tftp(
    transport: Transport,
    output_path: str,
    *,
    server_ip: str,
    device_ip: str | None = None,
    tftp_port: int = 69,
    bind_addr: str = "0.0.0.0",
    flash_size: int | None = None,
    ram_addr: int | None = None,
    chip: str = "",
    env: dict[str, str] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    on_log: Callable[[str], None] | None = None,
    boot_log: str = "",
) -> int:
    """Dump the whole flash through U-Boot's ``tftpput`` instead of md.b.

    U-Boot reads the flash into RAM and checksums it there, then uploads the
    RAM copy to a TFTP server defib runs for the purpose; the file is written
    only when its CRC32 equals the device's. About 300 times faster than the
    hex dump over 115200 baud. It needs a U-Boot built with ``tftpput``
    (OpenIPC's, not most vendor ones) and ``crc32``, and the board on a
    network that reaches this host.

    ``server_ip`` is this host's address as the board sees it (U-Boot's
    ``serverip``); the server itself listens on ``bind_addr``. A ``tftp_port``
    other than 69 is set as U-Boot's ``tftpdstp``, which only a U-Boot built
    with CONFIG_TFTP_PORT honours (OpenIPC's Xiongmai RAM build is); it lets
    the dump run without root. ``env`` holds further runtime-only settings
    (e.g. ``ethaddr``); nothing is saved.

    A NAND bigger than the RAM free below U-Boot goes up in several uploads,
    each checked against its own crc32 before the next is read.
    """
    from pathlib import Path

    from defib.network.tftp_server import start_tftp_server

    if ram_addr is None:
        if chip:
            ram_addr = _exact_ram_staging_addr(chip)
        if ram_addr is None:
            ram_addr = await detect_ram_staging_addr(transport, on_log)
    if on_log:
        on_log(f"RAM staging address: 0x{ram_addr:08x}")

    if flash_size is not None and flash_size <= 0:
        raise ValueError(f"Flash size must be positive, not {flash_size}")
    flash_size, nand = await probe_flash(
        transport, ram_addr, flash_size, on_log, boot_log=boot_log,
    )
    if flash_size <= 0:
        raise RuntimeError(f"Flash size {flash_size} is not usable")
    # NOR goes up in one piece. NAND may be bigger than the RAM below
    # U-Boot, so it goes up in windows, each read, checked and sent alone.
    window = flash_size
    if nand is not None:
        window = min(flash_size, await nand_ram_window(transport, ram_addr, nand.erase_size))
    parts = [(off, min(window, flash_size - off)) for off in range(0, flash_size, window)]
    names = [_upload_name() for _ in parts]

    settings: dict[str, str] = dict(env or {})
    settings["serverip"] = server_ip
    if device_ip:
        settings["ipaddr"] = device_ip
    if tftp_port != 69:
        settings["tftpdstp"] = str(tftp_port)
    # Ignored by a U-Boot built without CONFIG_NET_TFTP_VARS.
    if "tftptimeoutcountmax" not in settings:
        timer = settings.get("tftptimeout")
        if timer is None:
            timer = await _uboot_env_value(transport, "tftptimeout")
        settings["tftptimeoutcountmax"] = str(
            _tftp_timeout_count_max(max(n for _, n in parts), _tftp_timer_seconds(timer)),
        )

    # Every 64 KiB: a callback per 1468-byte block floods a terminal.
    reported = -1
    part_base = 0

    def upload_progress(_name: str, received: int) -> None:
        nonlocal reported
        done = part_base + received
        step = done >> 16
        if on_progress and (step != reported or done == flash_size):
            reported = step
            on_progress(done, flash_size)

    out = Path(output_path)
    tmp = out.with_name(out.name + ".part")
    image_crc = 0
    server, proto = await start_tftp_server(
        bind_addr=bind_addr, port=tftp_port,
        uploads=dict(zip(names, (n for _, n in parts))),
        on_upload_progress=upload_progress,
    )
    try:
        with open(tmp, "wb") as f:
            for i, ((off, n), name) in enumerate(zip(parts, names)):
                part_base = off
                where = f" (part {i + 1}/{len(parts)})" if len(parts) > 1 else ""
                if on_log:
                    on_log(f"Reading {n // 1024} KiB of flash at 0x{off:x} into RAM{where}...")
                if nand is not None:
                    await stage_nand(transport, nand, ram_addr, off, n, on_log)
                else:
                    resp = await send_command(
                        transport, f"sf read 0x{ram_addr:x} 0x{off:x} 0x{n:x}",
                        timeout=SF_READ_TIMEOUT, wait_for="# ",
                    )
                    if not sf_read_ok(resp):
                        raise RuntimeError(
                            f"sf read failed or timed out. Response: {resp.strip()[-200:]}"
                        )

                crc_timeout = max(10.0, n / (1024 * 1024) * 3)
                device_crc = await _get_device_crc32(transport, ram_addr, n, crc_timeout)
                if device_crc is None:
                    raise RuntimeError(
                        "U-Boot gave no crc32 of the RAM copy, so an upload could not be checked"
                    )
                if on_log:
                    on_log(f"Device CRC32 of the RAM copy: {device_crc:08x}")

                if i == 0:
                    await _set_uboot_env(transport, settings)
                if on_log:
                    on_log(f"tftpput to {server_ip}:{tftp_port}...")
                timeout = _tftpput_timeout(n)
                data, console = await _tftpput(
                    transport, proto, name,
                    f"tftpput 0x{ram_addr:x} 0x{n:x} {name}", timeout,
                )
                if data is None:
                    raise RuntimeError(
                        "No upload arrived. Check that the board reaches "
                        f"{server_ip}:{tftp_port} (U-Boot said: {console.strip()[-300:]})"
                    )
                if len(data) != n:
                    raise RuntimeError(f"Upload is {len(data)} bytes, expected {n}")
                host_crc = zlib.crc32(data) & 0xFFFFFFFF
                if host_crc != device_crc:
                    raise RuntimeError(
                        f"Uploaded image CRC32 {host_crc:08x} differs from "
                        f"the device's {device_crc:08x}"
                    )
                f.write(data)
                image_crc = zlib.crc32(data, image_crc)
                # Parts of a 512 MiB NAND must not pile up in host memory.
                proto.release_upload(name)
                del data
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    finally:
        server.close()

    tmp.replace(out)
    if on_log:
        what = "every part" if len(parts) > 1 else "the device"
        on_log(f"CRC32 {image_crc:08x}; each upload matched {what}")
    return flash_size


async def _uboot_env_value(transport: Transport, key: str) -> str | None:
    """``key``'s value in U-Boot's environment, or None when it is unset."""
    from defib.uboot_env import parse_printenv_value

    reply = await send_command(transport, f"printenv {key}", timeout=3.0, wait_for="# ")
    return parse_printenv_value(reply, key)


async def _set_uboot_env(transport: Transport, settings: dict[str, str]) -> None:
    """setenv each value for this boot only, reading every one back.

    A line typed while U-Boot was still printing can lose characters in the
    UART FIFO and set something else.
    """
    from defib.uboot_env import parse_printenv_value

    for key, value in settings.items():
        for _ in range(3):
            await send_command(transport, f"setenv {key} {value}", timeout=3.0, wait_for="# ")
            reply = await send_command(transport, f"printenv {key}", timeout=3.0, wait_for="# ")
            if parse_printenv_value(reply, key) == value:
                break
        else:
            raise RuntimeError(f"Could not set U-Boot {key}={value}")
