"""dump-flash --tftp: U-Boot reads the flash to RAM and tftpputs it to defib.

A scripted U-Boot console stands in for the board; its tftpput is a real
TFTP upload over UDP on localhost to the server dump_flash_tftp runs.
"""

from __future__ import annotations

import asyncio
import os
import socket
import struct
import zlib
from pathlib import Path

import pytest

from defib.flashdump import (
    UBOOT_TFTP_TIMER,
    _tftp_timeout_count_max,
    _tftpput_timeout,
    dump_flash_tftp,
)
from defib.transport.base import Transport, TransportTimeout

PROMPT = b"OpenIPC # "
RAM = 0x82000000


def _free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def _tftp_put(port: int, name: str, data: bytes, blksize: int = 512) -> None:
    """A minimal TFTP client sending WRQ + DATA, as U-Boot's tftpput does."""
    loop = asyncio.get_running_loop()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setblocking(False)
    sock.bind(("127.0.0.1", 0))
    server = ("127.0.0.1", port)
    try:
        await loop.sock_sendto(
            sock, struct.pack("!H", 2) + name.encode() + b"\x00octet\x00", server,
        )
        reply, server = await asyncio.wait_for(loop.sock_recvfrom(sock, 600), 2)
        assert reply[:4] == b"\x00\x04\x00\x00", reply
        block = 0
        for off in range(0, len(data) + 1, blksize):
            block += 1
            chunk = data[off:off + blksize]
            await loop.sock_sendto(sock, struct.pack("!HH", 3, block) + chunk, server)
            ack, _ = await asyncio.wait_for(loop.sock_recvfrom(sock, 600), 2)
            assert ack == struct.pack("!HH", 4, block), ack
            if len(chunk) < blksize:
                break
    finally:
        sock.close()


class FakeUBoot(Transport):
    """An OpenIPC U-Boot console with sf, crc32, env and tftpput."""

    def __init__(self, flash: bytes, *, has_tftpput: bool = True,
                 corrupt_upload: bool = False, silent_tftpput: bool = False) -> None:
        self.flash = flash
        self.ram: dict[int, bytes] = {}
        self.env: dict[str, str] = {}
        self.rx = bytearray()
        self.line = bytearray()
        self.has_tftpput = has_tftpput
        self.corrupt_upload = corrupt_upload
        # tftpput sends nothing and runs until Ctrl-C, as a U-Boot retrying
        # an unreachable server does.
        self.silent_tftpput = silent_tftpput
        self.busy = False
        self.commands: list[str] = []
        self.tasks: list[asyncio.Task[None]] = []

    async def read(self, size: int, timeout: float | None = None) -> bytes:
        deadline = asyncio.get_running_loop().time() + (timeout or 0)
        while not self.rx:
            if asyncio.get_running_loop().time() >= deadline:
                raise TransportTimeout("idle")
            await asyncio.sleep(0.005)
        out = bytes(self.rx[:size])
        del self.rx[:size]
        return out

    async def write(self, data: bytes) -> None:
        # U-Boot's line editor echoes each key as it is typed.
        for b in data:
            if b == 0x0D:
                cmd = self.line.decode()
                self.line.clear()
                self.rx += b"\r\n"
                self._run(cmd)
            elif b == 0x03:
                self.line.clear()
                if self.busy:
                    self.busy = False
                    self.rx += b"\r\nAbort\r\n" + PROMPT
                else:
                    self.rx += b"<INTERRUPT>\r\n" + PROMPT
            else:
                self.line.append(b)
                self.rx.append(b)

    def _run(self, cmd: str) -> None:
        self.commands.append(cmd)
        argv = cmd.split()
        out = ""
        if argv[:2] == ["sf", "probe"]:
            out = "SF: Detected W25Q64 (ef4017) with page size 256 Bytes, total 8 MiB\r\n"
        elif argv[:2] == ["sf", "read"]:
            addr, off, n = (int(a, 16) for a in argv[2:5])
            self.ram[addr] = self.flash[off:off + n]
            out = f"SF: {n} bytes @ {off:#x} Read: OK\r\n"
        elif argv[0] == "crc32":
            addr, n = int(argv[1], 16), int(argv[2], 16)
            out = f"CRC32 for {addr:08x} ... ==> {zlib.crc32(self.ram[addr][:n]):08x}\r\n"
        elif argv[0] == "setenv":
            self.env[argv[1]] = " ".join(argv[2:])
        elif argv[0] == "printenv":
            out = f"{argv[1]}={self.env[argv[1]]}\r\n" if argv[1] in self.env else ""
        elif argv[0] == "tftpput" and self.silent_tftpput:
            self.busy = True
            return
        elif argv[0] == "tftpput" and self.has_tftpput:
            data = self.ram[int(argv[1], 16)][: int(argv[2], 16)]
            if self.corrupt_upload:
                data = bytes([data[0] ^ 0xFF]) + data[1:]  # always a change
            self.tasks.append(asyncio.ensure_future(self._put(argv[3], data)))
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


def _flash() -> bytes:
    return os.urandom(0x10000)


async def _dump(fake: FakeUBoot, out: Path, **kw: object) -> int:
    return await dump_flash_tftp(
        fake, str(out), server_ip="127.0.0.1", device_ip="127.0.0.2",
        tftp_port=_free_udp_port(), bind_addr="127.0.0.1",
        flash_size=len(fake.flash), ram_addr=RAM, **kw,  # type: ignore[arg-type]
    )


async def test_dump_arrives_whole_and_checked(tmp_path: Path) -> None:
    fake = FakeUBoot(_flash())
    out = tmp_path / "dump.bin"
    assert await _dump(fake, out, env={"ethaddr": "00:12:33:26:8a:b0"}) == len(fake.flash)
    assert out.read_bytes() == fake.flash
    assert fake.env["ethaddr"] == "00:12:33:26:8a:b0"
    assert fake.env["serverip"] == "127.0.0.1"
    # Only reads: nothing that erases or writes flash, nothing saved.
    assert not any(
        c.startswith(("sf erase", "sf write", "sf update", "saveenv", "env save"))
        for c in fake.commands
    )


async def test_a_corrupted_upload_is_not_kept(tmp_path: Path) -> None:
    fake = FakeUBoot(_flash(), corrupt_upload=True)
    out = tmp_path / "dump.bin"
    with pytest.raises(RuntimeError, match="differs from the device"):
        await _dump(fake, out)
    assert not out.exists()


async def test_no_tftpput_fails_fast(tmp_path: Path) -> None:
    fake = FakeUBoot(_flash(), has_tftpput=False)
    loop = asyncio.get_running_loop()
    start = loop.time()
    with pytest.raises(RuntimeError, match="No upload arrived"):
        await _dump(fake, tmp_path / "dump.bin")
    assert loop.time() - start < 15


async def test_uboot_may_time_out_for_as_long_as_defib_waits(tmp_path: Path) -> None:
    # tftpput's timer goes off every 5 s of even a healthy upload, and U-Boot
    # gives up after tftptimeoutcountmax of them (10 by default: about 55 s).
    fake = FakeUBoot(_flash())
    await _dump(fake, tmp_path / "dump.bin")
    assert int(fake.env["tftptimeoutcountmax"]) * UBOOT_TFTP_TIMER >= _tftpput_timeout(
        len(fake.flash)
    )
    # A 128 MiB NAND at 200 KiB/s takes about 11 minutes.
    assert _tftp_timeout_count_max(128 << 20) * UBOOT_TFTP_TIMER >= 128 * 1024 / 200


async def test_a_tftptimeoutcountmax_given_is_kept(tmp_path: Path) -> None:
    fake = FakeUBoot(_flash())
    await _dump(fake, tmp_path / "dump.bin", env={"tftptimeoutcountmax": "7"})
    assert fake.env["tftptimeoutcountmax"] == "7"


async def test_the_count_follows_a_shorter_tftp_timer(tmp_path: Path) -> None:
    fake = FakeUBoot(_flash())
    await _dump(fake, tmp_path / "dump.bin", env={"tftptimeout": "1000"})
    assert int(fake.env["tftptimeoutcountmax"]) >= _tftpput_timeout(len(fake.flash))


async def test_the_count_follows_the_boards_own_tftp_timer(tmp_path: Path) -> None:
    fake = FakeUBoot(_flash())
    fake.env["tftptimeout"] = "2000"
    await _dump(fake, tmp_path / "dump.bin")
    assert int(fake.env["tftptimeoutcountmax"]) * 2.0 >= _tftpput_timeout(len(fake.flash))
    assert int(fake.env["tftptimeoutcountmax"]) > _tftp_timeout_count_max(len(fake.flash))


async def test_a_tftpput_defib_gave_up_on_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("defib.flashdump.TFTPPUT_MIN_TIMEOUT", 0.5)
    fake = FakeUBoot(_flash(), silent_tftpput=True)
    with pytest.raises(RuntimeError, match="No upload arrived"):
        await _dump(fake, tmp_path / "dump.bin")
    assert not fake.busy  # back at the prompt, ready for a retry


@pytest.mark.parametrize("size", [0, -0x10000])
async def test_a_nonpositive_size_is_refused(tmp_path: Path, size: int) -> None:
    fake = FakeUBoot(_flash())
    with pytest.raises(ValueError, match="must be positive"):
        await dump_flash_tftp(
            fake, str(tmp_path / "dump.bin"), server_ip="127.0.0.1",
            tftp_port=_free_udp_port(), bind_addr="127.0.0.1",
            flash_size=size, ram_addr=RAM,
        )
    assert not fake.commands
