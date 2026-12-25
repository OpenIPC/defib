"""SigmaStar over I2C: the CH347T packets, the bridge, write order, commands.

The fake is the USB device. Behind it sit the two I2C slaves, the reset, and a
NOR chip, with the quirks measured on an Anjoy MC-J10 (SSC335).
"""

from __future__ import annotations

import io
import json
import struct
import tarfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from defib.install.model import InstallRequest
from defib.profiles.loader import load_profile, usb_family
from defib.recovery.nor_image import NorError, Segment
from defib.sigmastar import ch347, cli, images, nor, recovery as recovery_module
from defib.sigmastar.bridge import CONSOLE_RX_ENABLE, SigmaStarBridge
from defib.sigmastar.ch347 import Ch347I2c, FoundProgrammer, I2cNack, SigmaStarError
from defib.sigmastar.recovery import SigmaStarRecovery

MIB = 0x100000
BLOCK = 0x10000


class FakeCamera:
    """A CH347T wired to a SigmaStar SoC with a 1 MiB NOR."""

    def __init__(self, flash: bytes = b"", size: int = MIB) -> None:
        self.size = size
        self.flash = bytearray(flash.ljust(size, b"\xff"))
        self.jedec = bytes([0x20, 0x70, size.bit_length() - 1])
        self.ids = [bytes.fromhex("2076fe")]  # the first answer was wrong
        self.sfdp = self._sfdp(size)
        self.sr = 0x80
        self.sticky_protection = False
        self.wired = True
        self.powered = True
        self.register_slave = True
        self.reset_works = True
        self.hold_works = True
        self.console_rx = 0x08
        self.bridge_on = False
        self.serdb = 0
        self.register = (0, 0)
        self.spi_in = bytearray()
        self.spi_at = -1
        self.cpu = "linux"
        self.boots: list[str] = []
        self.log: list[tuple[str, int]] = []
        self.fail_after: int | None = None
        self.unplugged = False
        self.speed = 0
        self.replies = b""

    @staticmethod
    def _sfdp(size: int) -> bytes:
        header = b"SFDP" + bytes([0, 1, 0, 0xFF]) + bytes([0, 0, 1, 9, 0x30, 0, 0, 0xFF])
        table = b"\xe5\x20\xf1\xff" + struct.pack("<I", size * 8 - 1)
        return (header.ljust(0x30, b"\xff") + table).ljust(256, b"\xff")

    # -- USB ------------------------------------------------------------------

    def write(self, endpoint: int, packet: bytes, _timeout: int) -> int:
        assert endpoint == 0x06 and packet[0] == 0xAA and packet[-1] == 0
        assert len(packet) <= 512
        if self.unplugged:
            raise OSError("no such device")
        if packet[1] & 0xF0 == 0x60 and len(packet) == 3:
            self.speed = packet[1] & 0x0F
            return len(packet)
        assert packet[1] == 0x74 and packet[-2] == 0x75
        count = packet[2] & 0x3F
        assert packet[2] & 0xC0 == 0x80
        address, data = packet[3] >> 1, packet[4:3 + count]
        if packet[3] & 1:
            assert count == 1 and packet[-3] == 0xC0
            length = 1 + (packet[4] & 0x3F if len(packet) == 8 else 0)
            got = self._i2c_read(address, length)
            self.replies += b"\0" + b"\xff" * length if got is None else b"\1" + got
        else:
            assert len(packet) == 5 + count
            self.replies += self._i2c_write(address, data)
        return len(packet)

    def read(self, endpoint: int, length: int, _timeout: int) -> bytes:
        assert endpoint == 0x86
        if not self.replies:
            raise TimeoutError("timed out")
        out, self.replies = self.replies[:length], self.replies[length:]
        return out

    # -- I2C ------------------------------------------------------------------

    def _i2c_write(self, address: int, data: bytes) -> bytes:
        refused = b"\0" * (len(data) + 1)
        accepted = b"\1" * (len(data) + 1)
        if not self.powered:
            return accepted  # SDA held low by the dead chip
        if not self.wired:
            return refused
        if address == 0x59 and self.register_slave:
            return self._registers(data, accepted, refused)
        if address != 0x49:
            return refused
        if data == b"MSTAR":
            if self.bridge_on:
                return refused
            self.bridge_on = True
            return accepted
        if not data:
            return accepted
        if not self.bridge_on:
            return refused
        if data[0] == 0x10:
            self.spi_in += data[1:]
        elif data[0] == 0x11:
            if self.spi_at >= 0:
                self.spi_at += 1  # the lost byte
            else:
                self.spi_at = 0
        elif data[0] == 0x12:
            self._spi_done()
        elif data[0] == 0x24:
            self.bridge_on = False
        else:
            raise AssertionError(f"bridge command {data.hex()}")
        return accepted

    def _i2c_read(self, address: int, length: int) -> bytes | None:
        if self.wired and address == 0x59 and self.serdb:
            assert length == 1
            return bytes([self.console_rx if self.register == CONSOLE_RX_ENABLE else 0])
        if self.wired and address == 0x49 and self.spi_at >= 0:
            out = self._spi_data(self.spi_at, length)
            self.spi_at += length
            return out
        return None

    def _registers(self, data: bytes, accepted: bytes, refused: bytes) -> bytes:
        if data == b"SERDB":
            self.serdb = 1
            return accepted
        if not data:
            return accepted
        if not self.serdb:
            return refused
        if data == b"\x45":
            self.serdb = 0
            return refused
        if data[0] == 0x10:
            self.register = (data[3], data[4])
            if len(data) == 6 and self.register == CONSOLE_RX_ENABLE:
                self.console_rx = data[5]
            if len(data) == 6 and self.register == (0x0E, 0x5C) and data[5] == 0x79:
                if self.reset_works:
                    self._reset()
                return accepted[:-1] + b"\0"
        return accepted

    def _reset(self) -> None:
        self.serdb = 0
        self.console_rx = 0x08
        if not self.hold_works:
            self.bridge_on = False
        # The boot ROM reads the flash, and cannot while the bridge has it.
        ipl = self.flash[4:8] == b"IPL_"
        self.cpu = "linux" if ipl and not self.bridge_on else "idle"
        self.boots.append(self.cpu)

    # -- SPI ------------------------------------------------------------------

    def _spi_data(self, at: int, length: int) -> bytes:
        op = self.spi_in[0]
        if op == 0x9F:
            source = self.ids[0] if self.ids else self.jedec
        elif op == 0x05:
            source = bytes([self.sr])
        elif op == 0x5A:
            assert len(self.spi_in) == 5
            source = self.sfdp
        elif op == 0x03:
            start = int.from_bytes(self.spi_in[1:4], "big") + at
            return bytes(self.flash[start:start + length])
        else:
            raise AssertionError(f"read after {self.spi_in.hex()}")
        return source[at:at + length].ljust(length, b"\xff")

    def _spi_done(self) -> None:
        command, self.spi_in, reading, self.spi_at = (
            bytes(self.spi_in), bytearray(), self.spi_at >= 0, -1
        )
        if not command:
            return
        op = command[0]
        if op == 0x9F and self.ids:
            self.ids.pop(0)
        if reading:
            return
        if op == 0x06:
            self.sr |= 2
            return
        assert self.sr & 2, "write without write enable"
        self.sr &= ~2
        if op == 0x01:
            if not self.sticky_protection:
                self.sr = command[1]
            return
        if self.fail_after is not None:
            self.fail_after -= 1
            if self.fail_after < 0:
                self.unplugged = True
                return
        at = int.from_bytes(command[1:4], "big")
        if op == 0xD8:
            assert len(command) == 4
            self.log.append(("erase", at))
            if not self.sr & 0x3C:
                self.flash[at:at + BLOCK] = b"\xff" * BLOCK
        elif op == 0x02:
            page = command[4:]
            assert len(page) <= 256 and at % 256 == 0
            self.log.append(("program", at))
            if not self.sr & 0x3C:
                self.flash[at:at + len(page)] = bytes(
                    a & b for a, b in zip(self.flash[at:at + len(page)], page)
                )
        else:
            raise AssertionError(f"SPI {command.hex()}")

    @property
    def writes(self) -> list[int]:
        """Blocks in the order they were first programmed."""
        return list(dict.fromkeys(at // BLOCK for op, at in self.log if op == "program"))


def uimage(name: bytes, length: int) -> bytes:
    header = b"\x27\x05\x19\x56" + b"\0" * 8 + struct.pack(">I", length)
    return header.ljust(32, b"\0") + name.ljust(32, b"\0")[:32] + b"k" * length


def uboot(die: bytes = b"I6B0") -> bytes:
    ipl = b"\x02\0\0\xeaIPL_" + b"i" * 5000
    return ipl.ljust(0x20000, b"\xff") + uimage(b"MVX4##" + die + b"openIPC#CM_UBT1501#XVM", 9000)


def firmware_bin(squash_blocks: int = 2) -> bytes:
    kernel = uimage(b"Linux", 70000).ljust(2 * BLOCK, b"\0")
    used = squash_blocks * BLOCK - 100
    squash = b"hsqs".ljust(40, b"\1") + struct.pack("<Q", used)
    return kernel + squash.ljust(used, b"s")


def stock_flash() -> bytes:
    boot = bytearray(uboot(b"I6B0").replace(b"openIPC#", b"g#######").ljust(0x40000, b"\xff"))
    boot[0x3F000:0x3F030] = b"\1\2\3\4bootdelay=0\0ethaddr=00:11:22:33:44:55\0\0\0\0\0"
    rest = uimage(b"MVX4##I6B0g#######KL_LX409", 0x30000)
    return (bytes(boot) + rest).ljust(0xF0000, b"\x5a").ljust(MIB, b"\xaa")


def openipc_flash(squash_blocks: int = 2) -> bytes:
    start = uboot().ljust(0x40000, b"\xff") + b"env!".ljust(BLOCK, b"\0")
    image = firmware_bin(squash_blocks)
    end = -(-len(image) // BLOCK) * BLOCK
    return (start + image.ljust(end, b"\xff")).ljust(MIB, b"\x77")


def package(tmp_path: Path, board: str = "ssc335", squash_blocks: int = 2) -> str:
    path = tmp_path / "fw.tgz"
    data = firmware_bin(squash_blocks)
    with tarfile.open(path, "w:gz") as tar:
        member = tarfile.TarInfo(f"firmware.bin.{board}")
        member.size = len(data)
        tar.addfile(member, io.BytesIO(data))
    return str(path)


@pytest.fixture(autouse=True)
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(recovery_module, "RESET_SECONDS", 0)
    monkeypatch.setattr(recovery_module, "PROBE_SECONDS", 0)


def master(camera: FakeCamera, speed: int = 400) -> Ch347I2c:
    return Ch347I2c(FoundProgrammer(camera, 1, 2, (3,)), speed)


def short_id(value: object) -> str | None:
    """Keep images out of test names: Windows refuses names over 32 KB."""
    return f"{len(value)}-bytes" if isinstance(value, bytes) else None


def attach(camera: FakeCamera) -> SigmaStarRecovery:
    return SigmaStarRecovery(master(camera))


async def ready(camera: FakeCamera) -> SigmaStarRecovery:
    target = attach(camera)
    await target.attach(0)
    await target.park()
    await target.identify()
    return target


class TestCh347:
    def test_packets(self):
        assert ch347.write_packet(0x49, b"\x12").hex() == "aa74829212" + "7500"
        assert ch347.read_packet(0x49, 1).hex() == "aa748193c07500"
        assert ch347.read_packet(0x59, 33).hex() == "aa7481b3e0c07500"

    @pytest.mark.parametrize("call", [
        lambda: ch347.write_packet(0x49, bytes(61)),
        lambda: ch347.read_packet(0x49, 61),
        lambda: ch347.read_packet(0x49, 0),
    ])
    def test_transfer_limits(self, call):
        with pytest.raises(ValueError):
            call()

    def test_ff_after_a_refused_address_is_not_data(self):
        camera = FakeCamera()
        camera.wired = False
        with pytest.raises(I2cNack, match="0x49"):
            master(camera).read(0x49, 8)

    def test_a_refused_byte_is_named(self):
        camera = FakeCamera()
        camera.write = lambda *_: setattr(camera, "replies", b"\1\1\0")  # type: ignore
        with pytest.raises(I2cNack, match="byte 2 of 2"):
            master(camera).write(0x49, b"ab")

    def test_a_lost_reply_ends_the_session(self):
        camera = FakeCamera()
        bus = master(camera)
        camera.write = lambda *_: 0  # type: ignore[method-assign]
        with pytest.raises(ch347.Ch347Error, match="timed out"):
            bus.write(0x49, b"\x12")
        with pytest.raises(ch347.Ch347Error, match="run the command again"):
            bus.write(0x49, b"\x12")

    def test_speeds(self):
        with pytest.raises(SigmaStarError, match="100 or 400"):
            master(FakeCamera(), 750)

    @pytest.fixture
    def usb_bus(self, monkeypatch):
        usb = pytest.importorskip("usb.core")
        devices: list[SimpleNamespace] = []
        monkeypatch.setattr(usb, "find", lambda **_: iter(devices))
        return lambda pid, port: devices.append(
            SimpleNamespace(idProduct=pid, bus=1, address=port, port_numbers=(port,))
        )

    def test_find(self, usb_bus):
        usb_bus(0x5523, 9)
        assert ch347.find_programmer() is None
        usb_bus(0x55DB, 1)
        found = ch347.find_programmer()
        assert found is not None and found.usb_path == "1-1"
        usb_bus(0x55DB, 2)
        with pytest.raises(ch347.Ch347Error, match="--usb-path"):
            ch347.find_programmer()
        second = ch347.find_programmer("1-2")
        assert second is not None and second.address == 2

    @pytest.mark.parametrize("pid,match", [(0x55DD, "mode 3"), (0x55DE, "CH347F")])
    def test_wrong_mode_is_explained(self, usb_bus, pid, match):
        usb_bus(pid, 1)
        with pytest.raises(ch347.Ch347Error, match=match):
            ch347.find_programmer()


class TestBridge:
    def test_one_read_command_per_spi_command(self):
        # A second 0x11 would swallow a byte: 200 bytes take four I2C reads.
        camera = FakeCamera(bytes(range(256)) * 16)
        bridge = SigmaStarBridge(master(camera))
        assert bridge.start() is True
        assert bridge.spi(b"\x03\0\0\x10", 200) == bytes(range(16, 216))
        assert bridge.start() is False

    def test_chip_select_is_released_on_errors(self):
        camera = FakeCamera()
        bridge = SigmaStarBridge(master(camera))
        bridge.start()
        camera._i2c_read = lambda *_: None  # type: ignore[method-assign]
        with pytest.raises(I2cNack):
            bridge.spi(b"\x9f", 3)
        assert not camera.spi_in and camera.spi_at == -1

    def test_console_receiver(self):
        camera = FakeCamera()
        bridge = SigmaStarBridge(master(camera))
        assert bridge.console_rx()
        bridge.disable_console_rx()
        assert camera.console_rx == 0 and not camera.serdb


class TestNor:
    def make(self, camera: FakeCamera) -> nor.SpiNor:
        bridge = SigmaStarBridge(master(camera))
        bridge.start()
        return nor.SpiNor(bridge)

    def test_the_first_id_is_ignored(self):
        assert self.make(FakeCamera()).read_id() == bytes([0x20, 0x70, 20])

    def test_an_unstable_id_is_refused(self):
        camera = FakeCamera()
        camera.ids *= 3
        with pytest.raises(SigmaStarError, match="changes between reads"):
            self.make(camera).read_id()

    def test_no_nor(self):
        camera = FakeCamera()
        camera.jedec = b"\xff\xff\xff"
        with pytest.raises(SigmaStarError, match="no SPI NOR"):
            self.make(camera).read_id()

    @pytest.mark.parametrize("sfdp,code,want", [
        (MIB, 20, MIB), (None, 23, 8 * MIB), (16 * MIB, 0x77, 16 * MIB),
    ])
    def test_size(self, sfdp, code, want):
        camera = FakeCamera()
        camera.sfdp = FakeCamera._sfdp(sfdp) if sfdp else b"\xff" * 256
        assert self.make(camera).size(bytes([0x20, 0x70, code])) == want

    @pytest.mark.parametrize("sfdp,code,match", [
        (MIB, 23, "SFDP table"), (None, 0x77, "does not tell"), (32 * MIB, 25, "up to 16"),
    ])
    def test_size_refusals(self, sfdp, code, match):
        camera = FakeCamera()
        camera.sfdp = FakeCamera._sfdp(sfdp) if sfdp else b"\xff" * 256
        with pytest.raises(SigmaStarError, match=match):
            self.make(camera).size(bytes([0x20, 0x70, code]))

    def test_protection_is_cleared_and_the_rest_kept(self):
        camera = FakeCamera()
        camera.sr = 0x80 | 0x40 | 0x1C
        chip = self.make(camera)
        assert chip.unprotect() is True
        assert camera.sr == 0xC0
        assert chip.unprotect() is False

    def test_protection_that_stays_is_refused(self):
        camera = FakeCamera()
        camera.sr, camera.sticky_protection = 0x9C, True
        with pytest.raises(SigmaStarError, match="WP#"):
            self.make(camera).unprotect()


class TestRecovery:
    async def test_nothing_answers(self):
        camera = FakeCamera()
        camera.wired = False
        with pytest.raises(SigmaStarError, match="swap them"):
            await attach(camera).attach(0)

    async def test_a_dead_camera_is_not_an_answer(self):
        camera = FakeCamera()
        camera.powered = False
        with pytest.raises(SigmaStarError, match="no power"):
            await attach(camera).attach(0)

    async def test_console_output_does_not_hide_the_camera(self):
        camera = FakeCamera(openipc_flash())
        target = attach(camera)
        seen = iter(range(10**9))
        present = target._bridge.present
        target._bridge.present = (  # type: ignore[method-assign]
            lambda: next(seen) % 8 != 3 and present()
        )
        await target.attach(0)
        start = time.monotonic()
        recovery_module.POWER_CUT_SECONDS, kept = 0.2, recovery_module.POWER_CUT_SECONDS
        try:
            await target.wait_power_cut()
        finally:
            recovery_module.POWER_CUT_SECONDS = kept
        assert time.monotonic() - start >= 0.2, "a blip is not a power cut"

    async def test_a_mostly_silent_bus_is_not_a_camera(self):
        target = attach(FakeCamera())
        seen = iter(range(10**9))
        target._bridge.present = lambda: next(seen) % 2 == 0  # type: ignore[method-assign]
        with pytest.raises(SigmaStarError):
            await target.attach(0)

    async def test_park_survives_a_spoiled_message(self):
        camera = FakeCamera(openipc_flash())
        real, seen = camera._i2c_write, iter(range(10**9))

        def write(address: int, data: bytes) -> bytes:
            return b"\0" * (len(data) + 1) if next(seen) == 5 else real(address, data)

        camera._i2c_write = write  # type: ignore[method-assign]
        target = attach(camera)
        await target.park()
        assert target.parked and camera.cpu == "idle"

    async def test_park_stops_the_cpu_and_start_boots_it(self):
        camera = FakeCamera(openipc_flash())
        target = await ready(camera)
        assert camera.cpu == "idle" and camera.bridge_on and camera.console_rx == 0
        await target.start_camera()
        assert camera.cpu == "linux" and not camera.bridge_on

    async def test_park_again_after_a_cut_run(self):
        camera = FakeCamera(openipc_flash())
        await ready(camera)
        await ready(camera)
        assert camera.cpu == "idle"

    @pytest.mark.parametrize("fault,match", [
        ("reset_works", "did not reset"),
        ("hold_works", "did not stay on"),
        ("register_slave", "no register slave"),
    ])
    async def test_park_is_checked(self, fault, match):
        camera = FakeCamera(openipc_flash())
        setattr(camera, fault, False)
        target = attach(camera)
        with pytest.raises(SigmaStarError, match=match):
            await target.park()
        assert not target.parked

    async def test_no_write_with_the_cpu_running(self):
        camera = FakeCamera(openipc_flash())
        target = attach(camera)
        await target.identify()
        with pytest.raises(SigmaStarError, match="not parked"):
            await target.write([Segment("a", 0, b"x")], MIB)
        assert camera.log == []

    async def test_block_0_is_erased_first_and_written_last(self):
        camera = FakeCamera(stock_flash())
        target = await ready(camera)
        new = openipc_flash()
        await target.write([Segment("flash", 0, new)], MIB)
        assert camera.flash == new
        assert camera.log[0] == ("erase", 0)
        assert camera.writes[-1] == 0

    async def test_other_blocks_leave_block_0_alone(self):
        camera = FakeCamera(stock_flash())
        target = await ready(camera)
        await target.write([Segment("x", 0x50000, b"n" * 70000)], MIB)
        assert {at for op, at in camera.log if op == "erase"} == {0x50000, 0x60000}
        assert camera.flash[:0x50000] == stock_flash()[:0x50000]
        assert camera.flash[0x70000:] == stock_flash()[0x70000:]

    async def test_a_cut_anywhere_can_be_repeated(self):
        new = openipc_flash()
        # every erase and program: 0 is the first erase, the last is in block 0
        whole = FakeCamera(stock_flash())
        await (await ready(whole)).write([Segment("flash", 0, new)], MIB)
        total = len(whole.log)
        for cut in (0, 1, 2, total // 2, total - 20, total - 1):
            camera = FakeCamera(stock_flash())
            target = await ready(camera)
            camera.fail_after = cut
            with pytest.raises(SigmaStarError, match="no such device"):
                await target.write([Segment("flash", 0, new)], MIB)
            if 0 < cut < total - 22:
                assert not images.has_ipl(bytes(camera.flash[:16])), cut
            camera.unplugged, camera.fail_after = False, None
            await (await ready(camera)).write([Segment("flash", 0, new)], MIB)
            assert camera.flash == new, cut

    async def test_a_bad_block_is_found(self):
        camera = FakeCamera(stock_flash())
        target = await ready(camera)
        camera.sr |= 0x04
        camera.sticky_protection = True
        target._nor.unprotect = lambda: False  # type: ignore[method-assign]
        with pytest.raises(SigmaStarError, match="flash differs at 0x50000"):
            await target.write([Segment("x", 0x50000, b"n" * 100)], MIB)

    async def test_an_unsteady_link_is_noticed(self):
        camera = FakeCamera(stock_flash())
        target = await ready(camera)
        real, count = camera._spi_data, iter(range(10**9))
        camera._spi_data = lambda at, n: (  # type: ignore[method-assign]
            bytes(n) if next(count) == 1500 else real(at, n)
        )
        with pytest.raises(SigmaStarError, match="differ"):
            await target.probe_read()


class TestImages:
    def test_die(self):
        assert images.die_tag(uboot()) == "I6B0"
        assert images.die_tag(uboot(b"I6E#")) == "I6E"
        assert images.die_tag(stock_flash()) == "I6B0"
        assert images.die_tag(b"\xff" * 0x50000) is None

    @pytest.mark.parametrize("image,match", [
        (b"\xff" * 0x20000, "no SigmaStar IPL"),
        (uboot() + b"x" * 0x20000, "its partition"),
        (uboot()[:0x20000], "name its die"),
    ], ids=short_id)
    def test_uboot(self, image, match):
        with pytest.raises(SigmaStarError, match=match):
            images.check_uboot(image, "ssc335")

    @pytest.mark.parametrize("chip", ["ssc333", "ssc335", "ssc337"])
    def test_profiles(self, chip):
        assert load_profile(chip).recovery == "usb"
        assert usb_family(chip) == "sigmastar"


@pytest.fixture
def camera(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeCamera:
    fake = FakeCamera(stock_flash())

    async def found(*_: object, **__: object) -> FoundProgrammer:
        return FoundProgrammer(fake, 1, 2, (3,))

    monkeypatch.setattr(cli, "wait_for_programmer", found)
    monkeypatch.setattr(Ch347I2c, "open", lambda _: None)
    monkeypatch.setattr(Ch347I2c, "close", lambda _: None)
    monkeypatch.chdir(tmp_path)
    return fake


class TestCommands:
    def request(self, tmp_path: Path, **kw: object) -> InstallRequest:
        (tmp_path / "u-boot.bin").write_bytes(uboot())
        fields = {
            "chip": "ssc335", "firmware_path": package(tmp_path),
            "uboot_path": str(tmp_path / "u-boot.bin"), "output": "json", **kw,
        }
        return InstallRequest(**fields)  # type: ignore[arg-type]

    async def restore(self, path: str) -> None:
        await cli.restore("ssc335", path, wait=0, usb_path="", power_cycle=False,
                          poe_port="", speed=400, output="json")

    async def test_install_over_stock(self, camera, tmp_path, capsys):
        await cli.install(self.request(tmp_path))
        (saved,) = tmp_path.glob("ssc335-backup-*.bin")
        assert saved.read_bytes() == stock_flash()
        assert camera.flash[:len(uboot())] == uboot()
        assert set(camera.flash[0x40000:0x50000]) == {0xFF}, "no vendor kernel in env"
        assert camera.flash[0x50000:0x50000 + len(firmware_bin())] == firmware_bin()
        assert set(camera.flash[0x90000:]) == {0xFF}, "no vendor data in rootfs_data"
        assert camera.cpu == "linux"
        out = capsys.readouterr().out
        assert "00:11:22:33:44:55" in out
        assert json.loads(out.splitlines()[-1])["success"] is True

    async def test_reinstall_keeps_settings(self, camera, tmp_path):
        camera.flash[:] = before = openipc_flash()
        await cli.install(self.request(tmp_path))
        assert camera.flash == before

    async def test_reinstall_wipes_on_request(self, camera, tmp_path):
        camera.flash[:] = openipc_flash()
        await cli.install(self.request(tmp_path, wipe_env=True, wipe_rootfs_data=True))
        assert set(camera.flash[0x40000:0x50000]) == {0xFF}
        assert set(camera.flash[0x90000:]) == {0xFF}

    async def test_an_overlay_that_moves_is_erased(self, camera, tmp_path, capsys):
        camera.flash[:] = before = openipc_flash(3)
        await cli.install(self.request(tmp_path))
        assert camera.flash[0x40000:0x50000] == before[0x40000:0x50000]
        assert set(camera.flash[0x90000:]) == {0xFF}
        assert "contents are erased" in capsys.readouterr().out

    async def test_wipe_overlay_alone(self, camera, tmp_path):
        camera.flash[:] = before = openipc_flash()
        await cli.install(self.request(
            tmp_path, stages=("rootfs-data",), wipe_rootfs_data=True))
        assert camera.flash[:0x90000] == before[:0x90000]
        assert set(camera.flash[0x90000:]) == {0xFF}
        assert camera.cpu == "idle", "no reset stage: left stopped"

    @pytest.mark.parametrize("flash,kw,match", [
        (stock_flash(), {"nand": True}, "NOR only"),
        (stock_flash(), {"stages": ("env",)}, "nothing to write"),
        (stock_flash(), {"stages": ("uboot",)}, "partial install"),
        (stock_flash(), {"skip_stages": ("env",)}, "needs env too"),
        (stock_flash(), {"nor_size": 8}, "bytes, not"),
        (stock_flash(), {"skip_stages": ("env",), "wipe_env": True}, "needs the env"),
        (openipc_flash(3), {"skip_stages": ("rootfs-data",)}, "cannot be kept"),
        (stock_flash().replace(b"I6B0", b"I6E#"), {}, "this camera is I6E"),
    ], ids=short_id)
    async def test_refusals_write_nothing_and_restart(self, camera, tmp_path, flash, kw, match):
        camera.flash[:] = flash
        with pytest.raises(NorError, match=match):
            await cli.install(self.request(tmp_path, **kw))
        assert camera.log == [] and camera.cpu == "linux" and not camera.bridge_on

    async def test_another_boards_firmware(self, camera, tmp_path):
        request = self.request(tmp_path)
        package(tmp_path, "ssc338q")
        with pytest.raises(ValueError, match="ssc338q"):
            await cli.install(request)
        assert camera.boots == [], "the camera was not touched"

    async def test_a_camera_that_cannot_be_stopped(self, camera, tmp_path):
        camera.reset_works = False
        with pytest.raises(SigmaStarError, match="nothing has been written"):
            await cli.install(self.request(tmp_path))
        assert camera.log == []
        await cli.dump_flash("ssc335", "o.bin", size="", partition="", wait=0, usb_path="",
                             power_cycle=False, speed=400, output="json")
        assert (tmp_path / "o.bin").read_bytes() == stock_flash()
        assert not camera.bridge_on

    async def test_failed_write_names_the_backup_and_stays_parked(self, camera, tmp_path):
        camera.fail_after = 300
        with pytest.raises(NorError, match="ssc335-backup-"):
            await cli.install(self.request(tmp_path))
        assert camera.cpu == "idle"

    @pytest.mark.parametrize("cut", [300, 1000])
    async def test_an_interrupted_install_keeps_no_vendor_data(self, camera, tmp_path, cut):
        # Both cuts leave OpenIPC's kernel, and the vendor's data after it.
        camera.fail_after = cut
        with pytest.raises(NorError):
            await cli.install(self.request(tmp_path))
        camera.unplugged, camera.fail_after = False, None
        assert camera.flash[0x50000:0x50004] == b"\x27\x05\x19\x56"
        assert camera.flash[-1] == 0xAA
        await cli.install(self.request(tmp_path))
        assert set(camera.flash[0x40000:0x50000]) == {0xFF}
        assert set(camera.flash[0x90000:]) == {0xFF}
        assert camera.cpu == "linux"

    async def test_a_dead_bootloader_alone(self, camera, tmp_path):
        before = openipc_flash()
        camera.flash[:] = b"\xff" * 0x40000 + before[0x40000:]
        await cli.install(self.request(tmp_path, stages=("uboot", "reset")))
        assert camera.flash == before and camera.cpu == "linux"

    @pytest.mark.parametrize("late", [True, False])
    async def test_power_cycle(self, camera, tmp_path, monkeypatch, late):
        """The cut may come after the controller returns (RouterOS) or before."""
        monkeypatch.setattr(recovery_module, "POWER_CUT_SECONDS", 0.3)
        real, probes = camera._i2c_write, iter(range(10**9))

        def write(address: int, data: bytes) -> bytes:
            step = next(probes)
            camera.powered = not (late and 20 <= step < 90)
            camera.wired = not (late and 90 <= step < 200)
            return real(address, data)

        async def cycle(*_: object) -> None:
            camera._i2c_write = write

        monkeypatch.setattr(cli, "power_cycle_camera", cycle)
        await cli.dump_flash("ssc335", "o.bin", size="", partition="", wait=5, usb_path="",
                             power_cycle=True, speed=400, output="json")
        assert (tmp_path / "o.bin").read_bytes() == stock_flash()
        assert camera.boots == ["idle", "linux"]

    async def test_restore(self, camera, tmp_path):
        (tmp_path / "in.bin").write_bytes(stock_flash())
        camera.flash[:] = b"\xff" * MIB
        await self.restore("in.bin")
        assert camera.flash == stock_flash() and camera.cpu == "linux"

    async def test_a_failed_restart_does_not_fail_the_restore(
        self, camera, tmp_path, monkeypatch, capsys
    ):
        async def lost(_: object) -> None:
            raise I2cNack("gone")

        monkeypatch.setattr(SigmaStarRecovery, "start_camera", lost)
        (tmp_path / "in.bin").write_bytes(stock_flash())
        await self.restore("in.bin")
        assert "power-cycle it" in capsys.readouterr().out

    @pytest.mark.parametrize("image,match", [
        (stock_flash()[:-BLOCK], "whole-chip"),
        (b"\xff" * MIB, "no SigmaStar IPL"),
        (stock_flash().replace(b"I6B0", b"I6E#"), "the dump is built for I6E"),
    ], ids=short_id)
    async def test_restore_refusals(self, camera, tmp_path, image, match):
        (tmp_path / "in.bin").write_bytes(image)
        with pytest.raises(NorError, match=match):
            await self.restore("in.bin")
        assert camera.log == [] and camera.cpu == "linux"

    def test_cli_dispatch(self, camera, tmp_path):
        from typer.testing import CliRunner

        from defib.cli.app import app

        run = CliRunner().invoke
        result = run(app, ["dump-flash", "-c", "ssc335", "-o", "o.bin", "--i2c-speed", "100"])
        assert result.exit_code == 0, result.output
        assert (tmp_path / "o.bin").read_bytes() == stock_flash()
        assert "100 kHz" in result.output
        assert camera.cpu == "linux"
        boot = run(app, ["dump-flash", "-c", "ssc337", "-o", "b.bin", "--partition", "boot"])
        assert boot.exit_code == 0
        assert (tmp_path / "b.bin").read_bytes() == stock_flash()[:0x40000]
        assert run(app, ["restore", "-c", "ssc335", "-i", "o.bin"]).exit_code == 0
        burn = run(app, ["burn", "-c", "ssc335", "--output", "json"])
        assert burn.exit_code == 1 and "no RAM boot" in burn.output
        self.request(tmp_path)
        result = run(app, ["install", "-c", "ssc335", "--firmware", "fw.tgz",
                           "--uboot", "u-boot.bin"])
        assert result.exit_code == 0, result.output
        bad = run(app, ["dump-flash", "-c", "ssc335", "--i2c-speed", "750",
                        "--output-mode", "json"])
        assert bad.exit_code == 1 and "100 or 400" in bad.output
