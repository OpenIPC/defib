"""dump-flash on NAND boards (OpenIPC firmware#3101: hi3519dv500, SPI NAND).

A scripted U-Boot console with ``nand`` and byte-addressed RAM stands in for
the board. Its ``nand read`` skips bad blocks the way U-Boot's does, so a
read that spans one would shift the image and the tests would see it.
"""

from __future__ import annotations

import asyncio
import time
import os
import zlib
from pathlib import Path

import pytest

import defib.flashdump as flashdump
from defib.flashdump import (
    NO_UBOOT_CONSOLE,
    STACK_MARGIN,
    detect_nand,
    detect_ram_staging_addr,
    dump_flash,
    probe_flash,
    dump_flash_tftp,
    get_ram_staging_addr,
    parse_size,
)
from defib.protocol.hisilicon_cv6xx import HiSiliconCV6xx
from defib.network.tftp_server import TFTPServerProtocol
from defib.protocol.hisilicon_standard import HiSiliconStandard
from defib.transport.base import Transport, TransportTimeout
from tests.test_flashdump_tftp import _free_udp_port, _tftp_put

PROMPT = b"OpenIPC # "
RAM = 0x42000000
BLOCK = 0x20000
PAGE, OOB = 2048, 64


class FakeNandUBoot(Transport):
    """OpenIPC U-Boot on a board with SPI NAND and no SPI NOR."""

    def __init__(
        self, chip: bytes, bad: set[int] | None = None, *,
        sp_start: int = 0x5FB00000, ecc_fail: set[int] | None = None,
        raw_ok: bool = True, dead: set[int] | None = None, has_sf: bool = True,
    ) -> None:
        self.has_sf = has_sf  # OpenIPC's NAND builds have no sf command at all
        self.raw_ok = raw_ok
        self.dead = set(dead or ())  # blocks no read gets through
        self.hang_over: int | None = None  # a nand read longer than this never ends
        self.hung = False
        self.typed_while_busy = 0
        # Once the typed line reads this, the next key arrives as a backspace
        # (a byte the UART corrupted), the way the reporter's 'd' did.
        self.backspace_after: str | None = None
        # md.b output trickles out as over a 115200 baud line. While it
        # prints, U-Boot's ctrlc() reads each typed key and drops it unless
        # it is Ctrl-C, which ends the print.
        self.streaming = False
        self.printing = bytearray()
        self.chip = chip
        self.bad = set(bad or ())
        self.ecc_fail = set(ecc_fail or ())  # blocks whose multi-block reads fail
        self.sp_start = sp_start
        self.ram = bytearray(0x10000000)  # 256 MiB from RAM
        self.env: dict[str, str] = {}
        self.rx = bytearray()
        self.line = bytearray()
        self.commands: list[str] = []
        self.tasks: list[asyncio.Task[None]] = []

    def _ram(self, addr: int) -> int:
        assert addr >= RAM, hex(addr)
        return addr - RAM

    async def read(self, size: int, timeout: float | None = None) -> bytes:
        if self.printing:
            self.rx += self.printing[:512]
            del self.printing[:512]
        deadline = asyncio.get_running_loop().time() + (timeout or 0)
        while not self.rx:
            if asyncio.get_running_loop().time() >= deadline:
                raise TransportTimeout("idle")
            await asyncio.sleep(0.002)
        out = bytes(self.rx[:size])
        del self.rx[:size]
        return out

    async def write(self, data: bytes) -> None:
        # U-Boot's line editor echoes each key as it is typed.
        for b in data:
            if self.hung:
                self.typed_while_busy += 1
                continue
            if self.printing:
                self.typed_while_busy += 1
                if b == 0x03:
                    self.printing.clear()
                    self.rx += b"\r\n" + PROMPT
                continue
            if b == 0x0D:
                cmd = self.line.decode()
                self.line.clear()
                self.rx += b"\r\n"
                self._run(cmd)
            elif b == 0x03:
                self.line.clear()
                self.rx += b"<INTERRUPT>\r\n" + PROMPT
            elif self.line.decode() == self.backspace_after or b in (0x08, 0x7F):
                self.backspace_after = None
                if self.line:
                    self.line.pop()
                    self.rx += b"\b \b"
            else:
                self.line.append(b)
                self.rx.append(b)

    def _nand_read(self, addr: int, off: int, n: int) -> str:
        """U-Boot's nand_read_skip_bad: bad blocks are passed over."""
        if off >= len(self.chip) or off + n > len(self.chip):
            return "Offset exceeds device limit\r\n"
        span = range(off - off % BLOCK, off + n, BLOCK)
        if (len(span) > 1 and self.ecc_fail & set(span)) or self.dead & set(span):
            return f"NAND read from offset {off:x} failed -74\r\n 0 bytes read: ERROR\r\n"
        dst = self._ram(addr)
        got = bytearray()
        pos = off
        while len(got) < n:
            if pos >= len(self.chip):
                return "Attempt to read outside the flash area\r\n 0 bytes read: ERROR\r\n"
            if pos - pos % BLOCK in self.bad:
                pos += BLOCK - pos % BLOCK
                continue
            take = min(n - len(got), BLOCK - pos % BLOCK)
            got += self.chip[pos:pos + take]
            pos += take
        self.ram[dst:dst + n] = got
        return f"\r\nNAND read: device 0 offset {off:#x}, size {n:#x}\r\n {n} bytes read: OK\r\n"

    def _run(self, cmd: str) -> None:
        self.commands.append(cmd)
        argv = cmd.split()
        out = ""
        if not argv:
            pass
        elif argv[0] == "sf" and not self.has_sf:
            out = "Unknown command 'sf' - try 'help'\r\n"
        elif argv[:2] == ["sf", "probe"]:
            out = "SPI Nor:  Boot Media isn't SPI Nor\r\nFailed to initialize SPI flash at 0:0\r\n"
        elif argv[:2] == ["nand", "info"]:
            out = (
                "\r\nDevice 0: nand0, sector size 128 KiB\r\n"
                f"  Page size   {PAGE:8d} b\r\n  OOB size    {OOB:8d} b\r\n"
                f"  Erase size  {BLOCK:8d} b\r\n"
            )
        elif argv[:2] == ["nand", "bad"]:
            out = "\r\nDevice 0 bad blocks:\r\n" + "".join(
                f"  {b:08x}\r\n" for b in sorted(self.bad)
            )
        elif argv[:2] == ["nand", "read.raw"]:
            off = int(argv[3], 16)
            if off >= len(self.chip):
                out = "\r\nNAND read: Offset exceeds device limit\r\n"
            else:
                res = "OK" if self.raw_ok else "ERROR"
                out = f"\r\nNAND read:  {PAGE + OOB} bytes read: {res}\r\n"
        elif argv[:2] == ["nand", "read"]:
            addr, off, n = (int(a, 16) for a in argv[2:5])
            if self.hang_over is not None and n > self.hang_over:
                self.hung = True
                return
            out = self._nand_read(addr, off, n)
        elif argv[0] == "mw.b":
            addr, val, n = (int(a, 16) for a in argv[1:4])
            self.ram[self._ram(addr):self._ram(addr) + n] = bytes([val]) * n
        elif argv[0] == "bdinfo":
            out = (
                "DRAM bank   = 0x0000000000000000\r\n"
                "-> start    = 0x0000000040000000\r\n"
                "-> size     = 0x0000000040000000\r\n"
                "relocaddr   = 0x000000005ff23000\r\n"
                f"sp start    = 0x{self.sp_start:016x}\r\n"
            )
        elif argv[0] == "crc32" and int(argv[2], 16) == 0:
            out = f"CRC32 for {argv[1]} ... ==> 00000000\r\n"  # the capability probe
        elif argv[0] == "crc32":
            a, n = self._ram(int(argv[1], 16)), int(argv[2], 16)
            out = f"CRC32 for {argv[1]} ... ==> {zlib.crc32(self.ram[a:a + n]):08x}\r\n"
        elif argv[0] == "md.b":
            # As U-Boot prints it: hex, then the bytes as text, "# " included.
            a, n = self._ram(int(argv[1], 16)), int(argv[2], 16)
            rows = [bytes(self.ram[a + i:a + min(i + 16, n)]) for i in range(0, n, 16)]
            out = "".join(
                f"{RAM + a + 16 * k:08x}: "
                + " ".join(f"{b:02x}" for b in row).ljust(47)
                + "    "
                + "".join(chr(b) if 0x20 <= b < 0x7F else "." for b in row)
                + "\r\n"
                for k, row in enumerate(rows)
            )
            if self.streaming:
                self.printing += out.encode() + PROMPT
                return
        elif argv[0] == "setenv":
            self.env[argv[1]] = " ".join(argv[2:])
        elif argv[0] == "printenv":
            out = f"{argv[1]}={self.env[argv[1]]}\r\n" if argv[1] in self.env else ""
        elif argv[0] == "tftpput":
            try:
                a, n = self._ram(int(argv[1], 16)), int(argv[2], 16)
            except (IndexError, ValueError):
                a = n = -1
            if a < 0 or len(argv) != 4:
                out = (
                    "Invalid address/size\r\ntftpput - TFTP put command\r\n\r\n"
                    "Usage:\r\ntftpput Address Size [[hostIPaddr:]filename]\r\n"
                )
                self.rx += out.encode() + PROMPT
                return
            self.tasks.append(asyncio.ensure_future(self._put(argv[3], bytes(self.ram[a:a + n]))))
            return
        else:
            out = f"Unknown command '{argv[0]}' - try 'help'\r\n"
        self.rx += out.encode() + PROMPT

    async def _put(self, name: str, data: bytes) -> None:
        await _tftp_put(int(self.env["tftpdstp"]), name, data)
        self.rx += f"done\r\nBytes transferred = {len(data)}\r\n".encode() + PROMPT

    async def flush_input(self) -> None:
        self.rx.clear()

    async def flush_output(self) -> None:
        pass

    async def bytes_waiting(self) -> int:
        return len(self.rx)

    async def close(self) -> None:
        pass


def _chip(blocks: int) -> bytes:
    return os.urandom(blocks * BLOCK)


def _expected(chip: bytes, bad: set[int]) -> bytes:
    out = bytearray(chip)
    for b in bad:
        out[b:b + BLOCK] = b"\xff" * BLOCK
    return bytes(out)


def _no_flash_writes(commands: list[str]) -> None:
    assert not any(
        c.startswith(("nand erase", "nand write", "nand scrub", "nand markbad",
                      "sf erase", "sf write", "saveenv", "env save"))
        for c in commands
    ), commands


# --- RAM address ---------------------------------------------------------------


@pytest.mark.parametrize("chip", ["hi3519dv500", "hi3519dv500:dmebpro", "hi3516dv500"])
def test_dv500_stages_in_its_dram(chip: str) -> None:
    # The report: "-c hi3519dv500" was an unknown chip to dump-flash.
    assert get_ram_staging_addr(chip) == RAM


def test_cv6xx_detect_names_the_chips() -> None:
    assert "hi3519dv500" in HiSiliconCV6xx.family()
    assert HiSiliconStandard.family() == frozenset()


# --- no U-Boot on the port ------------------------------------------------------


class Silent(Transport):
    """A board busy booting: nothing comes back."""

    def __init__(self, reply: bytes = b"") -> None:
        self.reply = reply
        self.rx = bytearray()

    async def read(self, size: int, timeout: float | None = None) -> bytes:
        if not self.rx:
            await asyncio.sleep(0.01)
            raise TransportTimeout("idle")
        out = bytes(self.rx[:size])
        del self.rx[:size]
        return out

    async def write(self, data: bytes) -> None:
        if data.endswith(b"\r"):
            self.rx += self.reply.replace(b"{cmd}", data.split()[0])

    async def flush_input(self) -> None:
        self.rx.clear()

    async def flush_output(self) -> None:
        pass

    async def bytes_waiting(self) -> int:
        return len(self.rx)

    async def close(self) -> None:
        pass


@pytest.mark.parametrize("reply", [b"", b"\r\n-sh: {cmd}: not found\r\n# "])
async def test_no_uboot_console_is_named(reply: bytes) -> None:
    # Silence, and a Linux root shell whose "# " looks like a prompt.
    with pytest.raises(RuntimeError) as exc:
        await detect_ram_staging_addr(Silent(reply))
    assert str(exc.value) == NO_UBOOT_CONSOLE


async def test_known_chip_without_console_is_named(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError) as exc:
        await dump_flash(
            Silent(), str(tmp_path / "d.bin"), chip="hi3519dv500", flash_size=0x800000,
        )
    assert str(exc.value) == NO_UBOOT_CONSOLE


# --- NAND geometry --------------------------------------------------------------


@pytest.mark.parametrize("raw_ok", [True, False])
async def test_nand_size_is_probed(raw_ok: bool) -> None:
    # A raw read that fails inside the chip still says the offset is in it.
    fake = FakeNandUBoot(bytes(64 * 1024 * 1024), bad={0x60000}, raw_ok=raw_ok)
    nand = await detect_nand(fake, RAM)
    assert nand is not None
    assert (nand.size, nand.erase_size, nand.bad_blocks) == (64 << 20, BLOCK, (0x60000,))
    probes = [c for c in fake.commands if c.startswith("nand read.raw")]
    # 16, 32, 64 MiB answer; 128 MiB is past the end and ends the probe.
    assert len(probes) == 4


async def test_no_nand_is_none() -> None:
    class NorOnly(FakeNandUBoot):
        def _run(self, cmd: str) -> None:
            if cmd.startswith("nand"):
                self.rx += b"Unknown command 'nand' - try 'help'\r\n" + PROMPT
            else:
                super()._run(cmd)

    assert await detect_nand(NorOnly(b""), RAM) is None


# --- md.b path --------------------------------------------------------------------


async def test_md_dump_keeps_flash_order_across_a_bad_block(tmp_path: Path) -> None:
    bad = {BLOCK}
    fake = FakeNandUBoot(_chip(3), bad)
    out = tmp_path / "nand.bin"
    n = await dump_flash(fake, str(out), chip="hi3519dv500", flash_size=3 * BLOCK)
    assert n == 3 * BLOCK
    assert out.read_bytes() == _expected(fake.chip, bad)
    reads = [c for c in fake.commands if c.startswith(("nand read ", "mw.b"))]
    assert reads == [
        f"nand read 0x{RAM:x} 0x0 0x{BLOCK:x}",
        f"mw.b 0x{RAM + BLOCK:x} 0xff 0x{BLOCK:x}",
        f"nand read 0x{RAM + 2 * BLOCK:x} 0x{2 * BLOCK:x} 0x{BLOCK:x}",
    ]
    _no_flash_writes(fake.commands)


async def test_md_dump_refuses_nand_bigger_than_ram(tmp_path: Path) -> None:
    fake = FakeNandUBoot(_chip(4), sp_start=RAM + STACK_MARGIN + 2 * BLOCK)
    with pytest.raises(RuntimeError, match="--tftp"):
        await dump_flash(fake, str(tmp_path / "d.bin"), chip="hi3519dv500", flash_size=4 * BLOCK)
    assert not any(c.startswith("nand read ") for c in fake.commands)


async def test_ecc_error_in_a_run_rereads_block_by_block(tmp_path: Path) -> None:
    fake = FakeNandUBoot(_chip(3), ecc_fail={BLOCK})
    logs: list[str] = []
    out = tmp_path / "nand.bin"
    await dump_flash(
        fake, str(out), chip="hi3519dv500", flash_size=3 * BLOCK, on_log=logs.append,
    )
    # Single-block reads succeed in the fake, so the image is whole.
    assert out.read_bytes() == fake.chip
    assert f"nand read 0x{RAM + BLOCK:x} 0x{BLOCK:x} 0x{BLOCK:x}" in fake.commands


# --- tftp path --------------------------------------------------------------------


async def test_tftp_dump_of_nand_bigger_than_ram_goes_in_parts(tmp_path: Path) -> None:
    bad = {0x40000, 0x80000}
    # Room for two blocks at a time; five blocks make three uploads.
    fake = FakeNandUBoot(_chip(5), bad, sp_start=RAM + STACK_MARGIN + 2 * BLOCK)
    out = tmp_path / "nand.bin"
    progress: list[int] = []
    n = await dump_flash_tftp(
        fake, str(out), server_ip="127.0.0.1", tftp_port=_free_udp_port(),
        bind_addr="127.0.0.1", chip="hi3519dv500", flash_size=5 * BLOCK,
        on_progress=lambda done, total: progress.append(done),
    )
    assert n == 5 * BLOCK
    assert out.read_bytes() == _expected(fake.chip, bad)
    assert len([c for c in fake.commands if c.startswith("tftpput")]) == 3
    assert progress[-1] == 5 * BLOCK
    assert not (tmp_path / "nand.bin.part").exists()
    _no_flash_writes(fake.commands)


async def test_boot_log_size_guess_does_not_cut_a_nand_short() -> None:
    # A NAND board's console log: "offset 0x100000" reads like a 1 MiB NOR.
    log = "NAND read: device 0 offset 0x100000, size 0x20000\n 131072 bytes read: OK\n"
    fake = FakeNandUBoot(bytes(16 * 1024 * 1024))
    size, nand = await probe_flash(fake, RAM, None, boot_log=log)
    assert nand is not None
    assert size == 16 * 1024 * 1024


async def test_a_block_that_cannot_be_read_fails_the_dump(tmp_path: Path) -> None:
    fake = FakeNandUBoot(_chip(3), dead={BLOCK})
    out = tmp_path / "nand.bin"
    with pytest.raises(RuntimeError, match="0x20000"):
        await dump_flash(fake, str(out), chip="hi3519dv500", flash_size=3 * BLOCK)
    assert not out.exists()


async def test_tftp_dump_with_an_unreadable_block_keeps_nothing(tmp_path: Path) -> None:
    fake = FakeNandUBoot(_chip(3), dead={2 * BLOCK})
    out = tmp_path / "nand.bin"
    with pytest.raises(RuntimeError, match="0x40000"):
        await dump_flash_tftp(
            fake, str(out), server_ip="127.0.0.1", tftp_port=_free_udp_port(),
            bind_addr="127.0.0.1", chip="hi3519dv500", flash_size=3 * BLOCK,
        )
    assert not out.exists()
    assert not (tmp_path / "nand.bin.part").exists()


@pytest.mark.parametrize("bad", [set(), {0}])
async def test_md_dump_of_nand_starting_with_0xff(tmp_path: Path, bad: set[int]) -> None:
    # An erased first block, or a bad one filled with 0xFF, is a real image.
    chip = bytearray(_chip(2))
    chip[:BLOCK] = b"\xff" * BLOCK
    fake = FakeNandUBoot(bytes(chip), bad)
    out = tmp_path / "nand.bin"
    await dump_flash(fake, str(out), chip="hi3519dv500", flash_size=2 * BLOCK)
    assert out.read_bytes() == bytes(chip)


def test_released_upload_is_dropped_and_refused() -> None:
    proto = TFTPServerProtocol(uploads={"part1.bin": 16})
    proto.received["part1.bin"] = b"x" * 16
    proto.release_upload("part1.bin")
    assert "part1.bin" not in proto.received
    assert "part1.bin" not in proto._uploads_allowed


# --- after the first real run (firmware#3101): a 128 MiB GD5F1GM7 -----------------


@pytest.mark.parametrize("text,size", [
    ("128MB", 128 << 20), ("128M", 128 << 20), ("128MiB", 128 << 20),
    ("16mb", 16 << 20), ("1GB", 1 << 30), ("0x8000000", 128 << 20), ("4096", 4096),
])
def test_parse_size(text: str, size: int) -> None:
    assert parse_size(text) == size


async def test_an_unclear_size_probe_answer_is_not_the_end_of_the_chip() -> None:
    # One run reported 32 MiB for a 128 MiB chip: an answer that was not
    # "Offset exceeds device limit" had ended the probe.
    class Garbled(FakeNandUBoot):
        def _run(self, cmd: str) -> None:
            if cmd.startswith("nand read.raw") and int(cmd.split()[3], 16) > 0x2000000:
                self.rx += b"Usage:\r\nnand - NAND sub-system\r\n" + PROMPT
            else:
                super()._run(cmd)

    with pytest.raises(RuntimeError, match="--size"):
        await detect_nand(Garbled(bytes(128 * 1024 * 1024)), RAM)


async def test_long_runs_are_read_in_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(flashdump, "NAND_READ_CHUNK", 2 * BLOCK)
    fake = FakeNandUBoot(_chip(5), {3 * BLOCK})
    out = tmp_path / "nand.bin"
    await dump_flash(fake, str(out), chip="hi3519dv500", flash_size=5 * BLOCK)
    assert out.read_bytes() == _expected(fake.chip, {3 * BLOCK})
    reads = [c for c in fake.commands if c.startswith("nand read ")]
    assert reads == [
        f"nand read 0x{RAM:x} 0x0 0x{2 * BLOCK:x}",
        f"nand read 0x{RAM + 2 * BLOCK:x} 0x{2 * BLOCK:x} 0x{BLOCK:x}",
        f"nand read 0x{RAM + 4 * BLOCK:x} 0x{4 * BLOCK:x} 0x{BLOCK:x}",
    ]


async def test_a_read_that_overruns_is_a_timeout_and_nothing_is_typed_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The second run: no prompt after a long read was taken for a failed
    # read, block-by-block retries were typed into a busy U-Boot, and the
    # next run found it unresponsive.
    monkeypatch.setattr(flashdump, "NAND_READ_TIMEOUT_FLOOR", 0.5)
    fake = FakeNandUBoot(_chip(3))
    fake.hang_over = BLOCK
    with pytest.raises(RuntimeError, match="did not finish 'nand read"):
        await dump_flash(fake, str(tmp_path / "d.bin"), chip="hi3519dv500", flash_size=3 * BLOCK)
    assert fake.commands[-1].startswith("nand read 0x42000000 0x0 ")
    assert fake.typed_while_busy == 0


async def test_tftpput_is_typed_with_its_echo_checked(tmp_path: Path) -> None:
    # Third run: one key of the tftpput line reached U-Boot as a backspace,
    # which ate the space before the file name, and U-Boot ran
    # "tftpput 0x42000000 0x8000000efib-dump-...": Invalid address/size.
    fake = FakeNandUBoot(_chip(3))
    fake.backspace_after = f"tftpput 0x{RAM:x} 0x{3 * BLOCK:x} "
    out = tmp_path / "nand.bin"
    await dump_flash_tftp(
        fake, str(out), server_ip="127.0.0.1", tftp_port=_free_udp_port(),
        bind_addr="127.0.0.1", chip="hi3519dv500", flash_size=3 * BLOCK,
    )
    assert out.read_bytes() == fake.chip
    puts = [c for c in fake.commands if c.startswith("tftpput")]
    assert len(puts) == 1 and len(puts[0].split()) == 4, puts


@pytest.mark.parametrize("tftp", [False, True])
async def test_a_size_on_a_u_boot_without_sf_still_reads_nand(
    tmp_path: Path, tftp: bool,
) -> None:
    # The reporter's "--size 0x120000" on the NAND build: "Unknown command
    # 'sf'" was taken for a working sf probe and the dump sent sf read.
    fake = FakeNandUBoot(_chip(4), {BLOCK}, has_sf=False)
    out = tmp_path / "boot.bin"
    if tftp:
        await dump_flash_tftp(
            fake, str(out), server_ip="127.0.0.1", tftp_port=_free_udp_port(),
            bind_addr="127.0.0.1", chip="hi3519dv500", flash_size=3 * BLOCK,
        )
    else:
        await dump_flash(fake, str(out), chip="hi3519dv500", flash_size=3 * BLOCK)
    assert out.read_bytes() == _expected(fake.chip, {BLOCK})[:3 * BLOCK]
    assert not any(c.startswith("sf read") for c in fake.commands)


async def test_md_dump_is_not_cut_short_by_a_hash_in_the_data(tmp_path: Path) -> None:
    # firmware#3101: md.b prints the bytes as text too, and a "# " there was
    # taken for U-Boot's prompt. The chunk at 0x8000 of the stock boot image
    # ended early, U-Boot was still printing under the next command, and
    # every chunk after it came back empty.
    chip = (b"# " * (2 * BLOCK))[:2 * BLOCK]
    fake = FakeNandUBoot(chip)
    fake.streaming = True
    out = tmp_path / "boot.bin"
    await dump_flash(fake, str(out), chip="hi3519dv500", flash_size=2 * BLOCK)
    assert out.read_bytes() == chip


async def test_md_read_ignores_lines_of_another_window() -> None:
    from defib.flashdump import _md_read

    class Stale(FakeNandUBoot):
        def _run(self, cmd: str) -> None:
            # Output of an earlier md.b at another address, still arriving.
            if cmd.startswith("md.b") and not self.commands:
                self.rx += f"{RAM + 0x2000:08x}: ".encode() + b"00 " * 15 + b"00\r\n"
            super()._run(cmd)

    fake = Stale(os.urandom(BLOCK))
    fake.ram[:0x100] = fake.chip[:0x100]
    assert await _md_read(fake, RAM, 0x100) == fake.chip[:0x100]


async def test_an_unreadable_window_stops_the_dump_and_keeps_what_was_read(
    tmp_path: Path,
) -> None:
    # Qodo on #189: without crc32 nothing checks the image afterwards, so a
    # window md.b never gives whole must stop the dump, not be zero-filled.
    class NoCrcHalfAnswers(FakeNandUBoot):
        broken = True

        def _run(self, cmd: str) -> None:
            if cmd.startswith("crc32"):
                self.commands.append(cmd)
                self.rx += b"Unknown command 'crc32' - try 'help'\r\n" + PROMPT
                return
            if self.broken and cmd.startswith(f"md.b 0x{RAM + 0x1000:x} "):
                cmd = f"md.b 0x{RAM + 0x1000:x} 0x10"  # one row of 256
            super()._run(cmd)

    fake = NoCrcHalfAnswers(_chip(1))
    out = tmp_path / "boot.bin"
    with pytest.raises(RuntimeError, match="never gave a whole copy of 0x1000"):
        await dump_flash(fake, str(out), chip="hi3519dv500", flash_size=BLOCK)
    assert out.read_bytes() == fake.chip[:0x1000]

    # The same command again resumes there once md.b answers in full.
    fake.broken = False
    await dump_flash(fake, str(out), chip="hi3519dv500", flash_size=BLOCK)
    assert out.read_bytes() == fake.chip


async def test_a_short_last_row_keeps_its_own_bytes() -> None:
    # Qodo on #189: U-Boot pads a short row so its text lines up; text that
    # starts with two hex digits ("AB") must not be read as one more byte.
    from defib.flashdump import _md_read, parse_md_line

    line = "82000000: 41 42" + " " * 42 + "    AB"
    assert parse_md_line(line) == (0x82000000, b"AB")
    fake = FakeNandUBoot(_chip(1))
    fake.ram[0x10:0x12] = b"AB"
    assert await _md_read(fake, RAM, 0x12) == bytes(fake.ram[:0x12])


class Console(Transport):
    """A console that prints ``noise`` until ``stop_after`` reads, then ``tail``.

    With ``ctrlc_lost`` set, that many Ctrl-Cs are lost on the line, and
    ``tail`` comes only after the next one arrives.
    """

    def __init__(self, stop_after: int | None, tail: bytes, ctrlc_lost: int | None = None):
        self.reads = 0
        self.stop_after = stop_after
        self.tail = tail
        self.ctrlc_lost = ctrlc_lost
        self.rx = bytearray()
        self.written = bytearray()

    async def read(self, size: int, timeout: float | None = None) -> bytes:
        self.reads += 1
        if self.stop_after is None or self.reads <= self.stop_after:
            return f"{RAM:08x}: 23 20    # \r\n".encode()
        if self.tail and self.ctrlc_lost is None:
            self.rx += self.tail
            self.tail = b""
        if not self.rx:
            await asyncio.sleep(timeout or 0)
            raise TransportTimeout("idle")
        out = bytes(self.rx)
        self.rx.clear()
        return out

    async def write(self, data: bytes) -> None:
        self.written += data
        if self.ctrlc_lost is not None and b"\x03" in data:
            if self.ctrlc_lost == 0:
                self.rx += self.tail
                self.tail = b""
            self.ctrlc_lost -= 1

    async def flush_input(self) -> None:
        self.rx.clear()

    async def flush_output(self) -> None:
        pass

    async def bytes_waiting(self) -> int:
        return len(self.rx)

    async def close(self) -> None:
        pass


async def test_recovery_that_never_reaches_a_prompt_stops_everything() -> None:
    from defib.flashdump import ConsoleLost, _quiet_console

    con = Console(stop_after=None, tail=b"")
    with pytest.raises(ConsoleLost, match="power-cycle"):
        await _quiet_console(con, quiet=0.2, limit=1.0, every=0.3)
    # Only Ctrl-C, repeated: an Enter would rerun the last md.b.
    assert len(con.written) > 1
    assert set(con.written) == {0x03}


async def test_recovery_waits_for_the_prompt(tmp_path: Path) -> None:
    from defib.flashdump import _quiet_console

    # Ctrl-C stops the print and the prompt follows.
    con = Console(stop_after=5, tail=b"<INTERRUPT>\r\n" + PROMPT)
    await _quiet_console(con, quiet=0.2, limit=3.0, every=1.0)
    assert con.written == b"\x03"


async def test_recovery_sends_ctrl_c_again_when_one_is_lost() -> None:
    """firmware#3101: on a marginal line one Ctrl-C (and Enter) was all it got."""
    from defib.flashdump import _quiet_console

    con = Console(stop_after=0, tail=b"<INTERRUPT>\r\n" + PROMPT, ctrlc_lost=2)
    await _quiet_console(con, quiet=0.1, limit=5.0, every=0.3)
    assert con.written == b"\x03\x03\x03"


class SlowPromptConsole(Console):
    """Answers each Ctrl-C with a prompt, ``delay`` seconds later."""

    def __init__(self, delay: float):
        super().__init__(stop_after=0, tail=b"")
        self.delay = delay
        self.due: list[float] = []

    async def read(self, size: int, timeout: float | None = None) -> bytes:
        # Like a real read: back as soon as the answer is there.
        wait = timeout or 0
        if self.due:
            wait = min(wait, max(0.0, self.due[0] - time.monotonic()))
        await asyncio.sleep(wait)
        if self.due and self.due[0] <= time.monotonic():
            self.due.pop(0)
            return b"<INTERRUPT>\r\n" + PROMPT
        raise TransportTimeout("idle")

    async def write(self, data: bytes) -> None:
        self.written += data
        if b"\x03" in data:
            self.due.append(time.monotonic() + self.delay)


async def test_a_slow_prompt_is_waited_out_not_interrupted() -> None:
    """A prompt that comes just before the next Ctrl-C is due still counts:
    another Ctrl-C would restart the quiet spell every time."""
    from defib.flashdump import _quiet_console

    con = SlowPromptConsole(delay=0.25)
    await _quiet_console(con, quiet=0.2, limit=3.0, every=0.3)
    assert con.written == b"\x03"
