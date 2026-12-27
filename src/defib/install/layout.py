"""Flash layouts and U-Boot helpers shared by install orchestration."""

from __future__ import annotations

import asyncio
import logging
import re
import zlib
from collections.abc import Awaitable, Callable

from defib.uboot_env import parse_printenv_value

Command = Callable[..., Awaitable[str]]
logger = logging.getLogger(__name__)


NOR8M_LAYOUT = {
    "boot": (0x000000, 0x40000),
    "env": (0x040000, 0x10000),
    "kernel": (0x050000, 0x200000),
    "rootfs": (0x250000, 0x500000),
}

NOR16M_LAYOUT = {
    "boot": (0x000000, 0x40000),
    "env": (0x040000, 0x10000),
    "kernel": (0x050000, 0x300000),
    "rootfs": (0x350000, 0xA00000),
}

NOR32M_LAYOUT = {
    "boot": (0x000000, 0x40000),
    "env": (0x040000, 0x10000),
    "kernel": (0x050000, 0x300000),
    "rootfs": (0x350000, 0x1800000),
}

# Legacy split NAND layout (boot, env, raw kernel, UBI) of the retired
# u-boot-hi3516ev200 build. OpenIPC no longer ships it for the SoCs in
# defib.firmware.PER_FLASH_TYPE_UBOOT, which use NAND_UBI_LAYOUT instead. It is
# kept only for `install --nand` on other chips, whose U-Boot defines no layout.
NAND_LAYOUT = {
    "boot": (0x000000, 0x100000),
    "env": (0x100000, 0x100000),
    "kernel": (0x200000, 0x800000),
    "rootfs": (0xA00000, 0x7600000),
}

# UBI-only NAND layout of the u-boot-xmedia NAND builds:
#   <hinand|nand>:768k(boot),256k(env),-(ubi)
# The ubi partition runs to the end of the chip and holds one UBI image with
# the rootfs volume (UBIFS, kernel inside as /boot/fitImage) and rootfs_data.
# U-Boot's default environment carries mtdids/mtdparts/bootcmd/bootargs for it.
NAND_UBI_LAYOUT = {
    "boot": (0x000000, 0x0C0000),
    "env": (0x0C0000, 0x040000),
}
NAND_UBI_OFFSET = 0x100000


def ubi_nand_plan_problem(
    size: int,
    erase_size: int,
    bad_blocks: tuple[int, ...] | list[int],
    *,
    writes_boot: bool,
    ubi_len: int | None,
    ubifs: bytes | None = None,
    page_size: int | None = None,
) -> str | None:
    """Why the UBI NAND layout cannot take this install, or None.

    Checked before anything is erased. ``nand write`` skips a bad block and
    writes on into the next one, so a bad block in the boot area would carry
    the boot image past 0xc0000 into the environment; the boot ROM reads the
    boot area in order anyway. And a UBI image that does not fit the good
    blocks from 0x100000 to the end would be refused only after the ubi
    partition was erased, leaving the board with no firmware. ``ubi_len`` is
    a whole UBI image written raw; ``ubifs`` a UBIFS image that goes into
    a ``rootfs`` volume beside an empty ``rootfs_data`` (see
    ubifs_volume_pebs), which must also suit the chip's pages.
    """
    boot_end = NAND_UBI_LAYOUT["boot"][0] + NAND_UBI_LAYOUT["boot"][1]
    if writes_boot:
        in_boot = [b for b in bad_blocks if b < boot_end]
        if in_boot:
            where = ", ".join(f"0x{b:x}" for b in in_boot)
            return (
                f"bad block at {where} in the boot area (0x0-0x{boot_end:x}): the boot "
                "image would be written past it into the environment, and the boot ROM "
                "would not find it. Nothing was erased."
            )
    bad_in_ubi = [b for b in bad_blocks if NAND_UBI_OFFSET <= b < size]
    if ubifs is not None:
        try:
            geometry = ubifs_geometry_problem(ubifs, erase_size, page_size)
        except ValueError as exc:
            return f"{exc}. Nothing was erased."
        if geometry:
            return geometry
        ubifs_len = len(ubifs)
        good = (size - NAND_UBI_OFFSET) // erase_size - len(bad_in_ubi)
        need = ubifs_volume_pebs(
            ubifs_len, size, erase_size, len(bad_in_ubi), ubifs_geometry(ubifs)[1]
        )
        if need > good:
            return (
                f"rootfs.ubifs is {ubifs_len} bytes; with UBI's own blocks and a "
                f"rootfs_data volume it needs {need} good {erase_size // 1024} KiB "
                f"blocks, but the ubi partition (0x{NAND_UBI_OFFSET:x} to 0x{size:x}) "
                f"has {good}. Nothing was erased."
            )
    if ubi_len is not None:
        room = size - NAND_UBI_OFFSET - erase_size * len(bad_in_ubi)
        if ubi_len > room:
            return (
                f"the UBI image is {ubi_len} bytes, but the ubi partition has {room} "
                f"bytes of good blocks (0x{NAND_UBI_OFFSET:x} to 0x{size:x}, "
                f"{len(bad_in_ubi)} bad). Nothing was erased."
            )
    return None

# What UBI keeps for itself on attach: two blocks of volume table, one for
# wear-levelling and one for atomic LEB changes (drivers/mtd/ubi/ubi.h), and
# CONFIG_MTD_UBI_BEB_LIMIT (20) per 1024 blocks of the whole chip for blocks
# that go bad later, less those already bad.
UBI_RESERVED_PEBS = 4
UBI_BEB_LIMIT_PER_1024 = 20
# Room U-Boot's urwrite leaves in rootfs for a later update, when it fits.
UBIFS_ROOTFS_HEADROOM = 0x400000
UBIFS_SB_NODE = 6


def ubifs_geometry(image: bytes) -> tuple[int, int]:
    """(min. I/O unit, LEB size) the UBIFS image was made for.

    From its superblock node at offset 0: a 24-byte common header (node
    type at byte 20), then 2 + 1 + 1 + 4 bytes and the two sizes, little
    endian. A volume of another LEB size cannot mount it.
    """
    if len(image) < 40 or image[20] != UBIFS_SB_NODE:
        raise ValueError("the UBIFS image does not start with its superblock")
    return int.from_bytes(image[32:36], "little"), int.from_bytes(image[36:40], "little")


def ubifs_geometry_problem(
    image: bytes, erase_size: int, page_size: int | None
) -> str | None:
    """Why the UBIFS image cannot mount on this chip's UBI, or None.

    UBI's LEB is the erase block less its EC and VID headers: two pages, or
    one with sub-pages. An image made for other pages or blocks would be
    written but never mount.
    """
    min_io, leb = ubifs_geometry(image)
    if page_size is not None and min_io != page_size:
        return (
            f"the UBIFS image is made for {min_io}-byte pages, and this NAND has "
            f"{page_size}-byte pages. Nothing was erased."
        )
    unit = page_size or min_io
    if leb not in (erase_size - 2 * unit, erase_size - unit):
        return (
            f"the UBIFS image is made for {leb}-byte LEBs, which a "
            f"{erase_size // 1024} KiB erase block with {unit}-byte pages does not "
            "give. Nothing was erased."
        )
    return None


def ubifs_volume_pebs(
    ubifs_len: int, chip_size: int, erase_size: int, bad_in_ubi: int, leb: int
) -> int:
    """Good blocks a ``rootfs`` volume holding ``ubifs_len`` bytes needs.

    That is the volume itself in LEBs of ``leb`` bytes (the image's own, see
    ubifs_geometry), one block for ``rootfs_data`` (U-Boot refuses a volume
    of no blocks) and what UBI reserves on attach. The install adds the
    4 MiB headroom only when the device has room for it, so only the exact
    size must fit.
    """
    volume = -(-ubifs_len // leb)
    chip_pebs = chip_size // erase_size
    beb = max(0, -(-chip_pebs * UBI_BEB_LIMIT_PER_1024 // 1024) - bad_in_ubi)
    return volume + 1 + UBI_RESERVED_PEBS + beb


# The build a SoC's NAND package is published under, where it is not the SoC
# itself: the GK7205V500 family shares one NAND build.
_UBI_NAND_BOARD = {"gk7205v510": "gk7205v500", "gk7205v530": "gk7205v500"}


def ubi_nand_boards(chip: str) -> set[str]:
    """The ``rootfs.ubi(fs).<board>`` suffixes a NAND package for ``chip`` may carry.

    An aliased chip (gk7205v210, hi3518ev201, ...) installs the U-Boot of the SoC
    it is published under, and that SoC's package with it.
    """
    from defib.firmware import CHIP_TO_FIRMWARE

    base = chip.partition(":")[0].lower()
    published = CHIP_TO_FIRMWARE.get(base, base)
    return {base, published, _UBI_NAND_BOARD.get(base, base), _UBI_NAND_BOARD.get(published, published)}

def split_boards(chip: str) -> set[str]:
    """The ``firmware.bin.<board>`` suffixes a split NOR package for ``chip`` may carry.

    Aliased chips (gk7205v210, hi3518ev201, ...) install the image of the SoC
    they are published under, and a family built once (hi3516cv610 ->
    hi3516cv6xx) the family's.
    """
    from defib.firmware import CHIP_TO_FIRMWARE, package_board

    base = chip.partition(":")[0].lower()
    return {base, CHIP_TO_FIRMWARE.get(base, base), package_board(base)}


_MTDPART_RE = re.compile(
    r"^(?P<size>-|(?:0x[0-9a-f]+|\d+)[kmg]?)"
    r"(?:@(?P<offset>(?:0x[0-9a-f]+|\d+)[kmg]?))?"
    r"\((?P<name>[^)]*)\)",
    re.IGNORECASE,
)


def _mtd_size(text: str) -> int:
    multiplier = {"k": 1024, "m": 1024**2, "g": 1024**3}.get(text[-1].lower(), 1)
    digits = text[:-1] if multiplier != 1 else text
    return int(digits, 0) * multiplier


def mtdparts_partition_offset(
    mtdparts: str, name: str, *, nand_only: bool = False
) -> int | None:
    """Offset of partition ``name`` in a U-Boot/Linux mtdparts string.

    Accepts the value with or without the ``mtdparts=`` prefix and with several
    ``;``-separated devices. Returns None if the partition is not listed or the
    string cannot be parsed up to it. ``nand_only`` looks only at NAND devices
    (an mtd-id with ``nand`` in it: ``hinand``, ``nand``), so a partition of the
    same name on a SPI NOR device cannot stand in for the NAND one.
    """
    value = mtdparts.strip().removeprefix("mtdparts=")
    for device in value.split(";"):
        mtd_id, sep, parts = device.partition(":")
        if not sep:
            continue
        if nand_only and "nand" not in mtd_id.strip():
            continue
        offset = 0
        for part in parts.split(","):
            match = _MTDPART_RE.match(part.strip())
            if match is None:
                break
            if match.group("offset"):
                offset = _mtd_size(match.group("offset"))
            if match.group("name") == name:
                return offset
            size = match.group("size")
            if size == "-":
                break
            offset += _mtd_size(size)
    return None


def parse_nand_erase_range(response: str) -> tuple[int, int] | None:
    """Return ``(offset, size)`` from U-Boot's ``nand erase`` banner."""
    match = re.search(
        r"offset\s+0x([0-9a-f]+),\s*size\s+0x([0-9a-f]+)",
        response,
        re.IGNORECASE,
    )
    if match is None:
        return None
    return int(match.group(1), 16), int(match.group(2), 16)


def uboot_reports_ok(response: str) -> bool:
    """True when a U-Boot nand erase/write printed its final ``OK``."""
    return re.search(r"(?:^|[\s:])OK\s*$", response, re.MULTILINE) is not None


def align_up(value: int, alignment: int) -> int:
    if value < 0:
        raise ValueError("value must be non-negative")
    if alignment <= 0:
        raise ValueError("alignment must be positive")
    return ((value + alignment - 1) // alignment) * alignment


def erased_region_crc(size: int) -> int:
    if size < 0:
        raise ValueError("size must be non-negative")
    crc = 0
    chunk = b"\xff" * min(size, 0x10000)
    remaining = size
    while remaining:
        piece = chunk if remaining >= len(chunk) else chunk[:remaining]
        crc = zlib.crc32(piece, crc)
        remaining -= len(piece)
    return crc & 0xFFFFFFFF


def uboot_ubi_error(response: str) -> str | None:
    """The line of a ``ubi`` command's output that says it failed, or None.

    U-Boot's ``ubi`` commands print no OK, and their return code never reaches
    the console. Failures are UBI's own ``ubiN error:`` lines and the
    command's messages (cmd/ubi.c): an unknown partition, an attach that
    failed, no room for a volume, a write or read that stopped short.
    """
    # Not bare "corrupted": a healthy attach prints "good PEBs: N, bad PEBs:
    # 0, corrupted PEBs: 0". UBI's own failures all say "error" (``ubiN
    # error:``, ``UBI error:``, ``UBI init error``); the rest are cmd/ubi.c's.
    markers = (
        "error",
        "not found",
        "no space left",
        "aborting",
        "couldnt or partially",
        "cannot start volume update",
        "read from corrupted volume",
        "damaged volume",
        "no mem",
        "usage:",
        "unknown command",
    )
    for raw_line in response.splitlines():
        line = raw_line.strip()
        text = line.lower()
        if any(m in text for m in markers):
            return line
    return None


def ubi_attach_info(response: str) -> tuple[int, int] | None:
    """(available PEBs, LEB size) from the banner of a fresh ``ubi part``.

    ``ubiN: available PEBs: N, total reserved PEBs: ...`` and ``ubiN: PEB
    size: ... LEB size: N bytes`` (drivers/mtd/ubi/build.c); None when
    either is missing, as when U-Boot had the device attached already.
    """
    avail = re.search(r"available PEBs:\s*(\d+)", response)
    leb = re.search(r"LEB size:\s*(\d+)\s*bytes", response)
    if not avail or not leb:
        return None
    return int(avail.group(1)), int(leb.group(1))


def uboot_flash_command_error(response: str) -> str | None:
    """Return a flash-command failure marker from command result lines.

    U-Boot responses can include command echo and unrelated banner text.  Do
    not treat an arbitrary ``failed`` substring anywhere in that buffer as the
    result of the destructive command that just ran.
    """
    result_prefixes = (
        "sf:",
        "spi flash",
        "spi nor",
        "nand",
        "erase",
        "erasing",
        "write",
        "writing",
        "read",
        "reading",
    )
    for raw_line in response.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        text = line.lower()
        if text.startswith(("error:", "unknown command", "usage:")):
            return line
        if re.match(r"failed\b", text):
            return line
        if re.match(r"saving environment to .+\.\.\.\s*(?:not possible|not initialized|failed)\b", text):
            return line
        if "no spi flash selected" in text:
            return line
        if "out of range" in text or "not block aligned" in text:
            return line
        if text in {"failed", "failure"}:
            return line
        if text.startswith(result_prefixes) and re.search(r"\b(?:failed|failure)\b", text):
            return line
    return None


def uboot_sf_lock_unsupported(response: str) -> bool:
    """Return True only when the U-Boot build lacks a usable sf lock command."""

    lines = [line.strip().lower() for line in response.splitlines() if line.strip()]
    for line in lines:
        mentions_sf_lock = "sf" in line or "lock" in line
        if mentions_sf_lock and "unknown command" in line:
            return True
        if mentions_sf_lock and ("not supported" in line or "unsupported" in line):
            return True

    # Older U-Boot variants often print the whole sf usage table for an unknown
    # subcommand. That is compatibility information only when the table itself
    # contains no sf lock entry. If sf lock is listed, a Usage response means our
    # invocation was rejected and must remain a hard failure.
    #
    # Only the table counts. A console that echoes the command puts "sf lock 0"
    # above "Usage:", and that echo is not an entry: OpenIPC/u-boot's sf has no
    # lock subcommand at all and answers exactly this way.
    usage_at = next((i for i, line in enumerate(lines) if line.startswith("usage:")), None)
    usage_seen = usage_at is not None
    sf_usage: list[str] = []
    for line in lines[usage_at or 0:] if usage_seen else []:
        candidate = line.removeprefix("usage:").strip() if line.startswith("usage:") else line
        if re.match(r"^sf(?:\s|$)", candidate):
            sf_usage.append(candidate)
    if usage_seen and sf_usage:
        return not any(re.match(r"^sf\s+lock(?:\s|$)", line) for line in sf_usage)

    return False


async def set_uboot_env_verified(
    cmd: Command,
    key: str,
    value: str,
    *,
    attempts: int = 3,
) -> None:
    """Set a transient U-Boot value and verify it from the live shell."""
    last_actual: str | None = None
    last_response = ""
    for attempt in range(max(1, attempts)):
        set_response = await cmd(f"setenv {key} {value}", timeout=3.0)
        last_response = set_response
        if uboot_flash_command_error(set_response) is None:
            verify_response = await cmd(f"printenv {key}", timeout=3.0)
            last_response = verify_response
            last_actual = parse_printenv_value(verify_response, key)
            if last_actual == value:
                return
        if attempt + 1 < max(1, attempts):
            await asyncio.sleep(0.05)

    raise RuntimeError(
        f"U-Boot runtime environment verify failed for {key}: "
        f"expected={value!r} got={last_actual!r}; "
        f"response={last_response.strip()[-160:]!r}"
    )


def nor_mtdparts(nor_size: int) -> str:
    if nor_size >= 32:
        return (
            "hi_sfc:256k(boot),64k(env),3072k(kernel),"
            "24576k(rootfs),-(rootfs_data)"
        )
    if nor_size >= 16:
        return (
            "hi_sfc:256k(boot),64k(env),3072k(kernel),"
            "10240k(rootfs),-(rootfs_data)"
        )
    return (
        "hi_sfc:256k(boot),64k(env),2048k(kernel),"
        "5120k(rootfs),-(rootfs_data)"
    )


def nand_bootargs(rootfs_is_ubi: bool) -> str:
    base = (
        "mem=256M console=ttyAMA0,115200 panic=20 ubi.mtd=3,2048 "
        "mtdparts=hinand:1024k(boot),1024k(env),8192k(kernel),-(ubi)"
    )
    if rootfs_is_ubi:
        return f"root=ubi0:rootfs rootfstype=ubifs {base}"
    return (
        "root=/dev/ubiblock0_0 rootfstype=squashfs ubi.block=0,0 "
        f"init=/init {base}"
    )


def parse_uboot_crc32(response: str) -> int | None:
    """Return the CRC printed by U-Boot, or ``None`` if it is missing."""
    match = re.search(r"==>\s*([0-9a-fA-F]{8})", response)
    return int(match.group(1), 16) if match else None


async def verify_spi_environment_crc(
    cmd: Command,
    *,
    env_off: int,
    env_size: int,
    ram_addr: int,
) -> int:
    """Read the saved SPI environment back and validate its on-flash CRC.

    OpenIPC's non-redundant SPI environment is ``uint32_t crc`` followed by
    ``CONFIG_ENV_SIZE - 4`` data bytes.  U-Boot stores both the header CRC and
    the value produced by the ``crc32 ... <storeaddr>`` command in native word
    order, so ``cmp.l`` validates them without host-endianness assumptions.
    """
    if env_size <= 4:
        raise ValueError("environment partition is too small for a CRC header")

    # ``reset`` clears U-Boot's in-memory SPI selection state.  Environment
    # installation deliberately performs an internal reset after erasing the
    # old environment, so always re-probe immediately before physical
    # readback instead of relying on an earlier installer-stage probe.
    probe_response = await cmd("sf probe 0", timeout=10.0)
    logger.debug("SPI env probe response: %r", probe_response)
    probe_error = uboot_flash_command_error(probe_response)
    if probe_error:
        raise RuntimeError(f"environment SPI probe failed: {probe_error}")

    read_response = await cmd(
        f"sf read 0x{ram_addr:x} 0x{env_off:x} 0x{env_size:x}",
        timeout=30.0,
    )
    logger.debug("SPI env readback response: %r", read_response)
    read_error = uboot_flash_command_error(read_response)
    if read_error:
        raise RuntimeError(f"environment readback failed: {read_error}")

    crc_store_addr = ram_addr + env_size
    crc_response = await cmd(
        f"crc32 0x{ram_addr + 4:x} 0x{env_size - 4:x} 0x{crc_store_addr:x}",
        timeout=10.0,
    )
    logger.debug("SPI env data CRC response: %r", crc_response)
    data_crc = parse_uboot_crc32(crc_response)
    if data_crc is None:
        raise RuntimeError("could not parse persisted environment data CRC")

    compare_response = await cmd(
        f"cmp.l 0x{ram_addr:x} 0x{crc_store_addr:x} 1",
        timeout=5.0,
    )
    logger.debug("SPI env CRC compare response: %r", compare_response)
    compare_error = uboot_flash_command_error(compare_response)
    if compare_error:
        raise RuntimeError(f"environment CRC compare failed: {compare_error}")
    if not re.search(
        r"\bTotal of\s+1\s+word(?:\(s\)|s)?\s+were the same\b",
        compare_response,
        re.IGNORECASE,
    ):
        raise RuntimeError(
            "persisted U-Boot environment failed its on-flash CRC check; "
            f"cmp response={compare_response.strip()[-240:]!r}"
        )
    return data_crc


def detect_nor_size_mb(response: str) -> int | None:
    """Parse SPI NOR capacity from common HiSilicon U-Boot ``sf probe`` output."""
    patterns = (
        (r"\bChip:\s*(\d+)\s*MB\b", 1),
        (r"\bspi\s+size:\s*(\d+)\s*MB\b", 1),
        (r"\b(?:spi\s+nor\s+)?total\s+size:\s*(\d+)\s*MB\b", 1),
        (r"\bSF:[^\n]*\btotal\s+(\d+)\s*MB\b", 1),
        (r"\b(\d+)\s+MiB\b[^\n]*(?:hi_sfc|spi)", 1),
        (r"\b(\d+)\s+KiB\b[^\n]*(?:hi_sfc|spi)", 1024),
    )
    for pattern, divisor in patterns:
        match = re.search(pattern, response, re.IGNORECASE)
        if match:
            value = int(match.group(1))
            if divisor == 1:
                return value
            if value % divisor == 0:
                return value // divisor
    return None


NOR_SIZE_CANDIDATES_MB = (32, 16, 8)


def nor_size_probe_read(ram_addr: int, size_mb: int) -> str:
    """A 16-byte ``sf read`` that only a chip of at least ``size_mb`` accepts.

    OpenIPC/u-boot (openipc-hisilicon) probes the flash at boot and its
    ``sf probe`` prints nothing at the prompt, so the size it found is not on
    offer; but ``sf read`` refuses an offset past the chip ("Offset exceeds
    device limit"). The largest candidate whose last 16 bytes read is the size.
    """
    return f"sf read 0x{ram_addr:x} 0x{size_mb * 1024 * 1024 - 16:x} 0x10"


def sf_read_succeeded(response: str) -> bool:
    """True when ``sf read`` reported the read done and nothing refused it."""
    text = response.lower()
    if "exceeds" in text or "past flash size" in text or "error" in text:
        return False
    return "read: ok" in text


def select_nor_size_mb(
    override: int,
    detected: int | None,
    *,
    require_detection: bool,
) -> tuple[int, str]:
    """Choose NOR capacity while preserving ``--nor-size`` as an override."""
    if override:
        return override, "override"
    if detected is not None:
        return detected, "detected"
    if require_detection:
        raise ValueError(
            "could not detect NOR capacity from U-Boot; specify --nor-size explicitly"
        )
    return 8, "fallback"


# (boot size, env size) of every layout above
STANDARD_NOR_BOOT_AREA = (NOR8M_LAYOUT["boot"][1], NOR8M_LAYOUT["env"][1])


def nor_layout(
    nor_size_mb: int, boot_area: tuple[int, int] = STANDARD_NOR_BOOT_AREA
) -> dict[str, tuple[int, int]]:
    """Return the OpenIPC NOR partition layout for a flash size.

    ``boot_area`` is the board's (boot size, env size); see
    defib.firmware.nor_boot_area. The fixed kernel/rootfs slots exist only
    behind the usual 256k(boot),64k(env). Behind any other boot area only the
    split layout is published: "kernel" is then an empty slot where the
    firmware starts, and "rootfs" the rest of the chip.
    """
    if boot_area != STANDARD_NOR_BOOT_AREA:
        boot, env = boot_area
        firmware = boot + env
        return {
            "boot": (0, boot),
            "env": (boot, env),
            "kernel": (firmware, 0),
            "rootfs": (firmware, nor_size_mb * 1024 * 1024 - firmware),
        }
    if nor_size_mb >= 32:
        return NOR32M_LAYOUT
    if nor_size_mb >= 16:
        return NOR16M_LAYOUT
    return NOR8M_LAYOUT
