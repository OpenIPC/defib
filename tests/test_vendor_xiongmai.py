"""Xiongmai stock U-Boot: password gate, loady + bootm into OpenIPC's RAM U-Boot.

The console below plays the XM550V200WX2 U-Boot 2014.04 as read on the lab
board: autoboot with bootdelay=1, Ctrl+C leads to ``Password:``, wrong
answers ask again, ``U-Boot>`` once right.
"""

from __future__ import annotations

import asyncio

import pytest

from defib.recovery.ymodem import ACK, CRC_REQUEST, EOT, NAK, SOH, STX
from defib.transport.base import Transport, TransportTimeout
from defib.vendors.registry import create_uboot_bootstrap
from defib.vendors.xiongmai import XIONGMAI_DEFAULT_TIMING, XiongmaiUBootBootstrap

PASSWORD = "#Ux6@9V&4_Rz"
TIMING = XIONGMAI_DEFAULT_TIMING.scaled(0.05)
BANNER = (
    b"\r\n\r\nU-Boot 2014.04 (Aug 29 2022 - 13:42:21)\r\n\r\nCPU: XM550V200WX2\r\n"
    b"DRAM:  128 MiB\r\nNet:   PHY id1 0 id2 128 dwmac.10010000\r\n"
    b"Press Ctrl+C to stop autoboot\r\n"
)


class FakeXmConsole(Transport):
    def __init__(self, state: str, *, password: str = PASSWORD,
                 bootm_ok: bool = True, repeat_c: bool = True) -> None:
        self.repeat_c = repeat_c
        self.state = state          # boot / password / stock / openipc / ymodem
        self.password = password
        self.bootm_ok = bootm_ok
        self.rx = bytearray()
        self.line = bytearray()
        self.commands: list[str] = []
        self.attempts: list[str] = []
        self.received = bytearray()
        self.eots = 0
        self.header_seen = False
        self.booted_linux = False
        if state == "boot":
            self.rx += BANNER

    async def read(self, size: int, timeout: float | None = None) -> bytes:
        if (not self.rx and self.state == "ymodem" and not self.header_seen
                and self.repeat_c):
            # loady asks again for CRC mode until the sender answers
            self.rx += bytes((CRC_REQUEST,))
        if not self.rx:
            await asyncio.sleep(min(timeout or 0, 0.002))
            if self.state == "boot" and not self.rx:
                # Nobody pressed Ctrl+C in time: autoboot.
                self.booted_linux = True
                self.state = "linux"
            raise TransportTimeout("idle")
        out = bytes(self.rx[:size])
        del self.rx[:size]
        return out

    async def write(self, data: bytes) -> None:
        if self.state == "ymodem":
            self._ymodem(data)
            return
        for b in data:
            if b == 0x03:
                if self.state == "boot":
                    self.state = "password"
                    self.rx += b"Password: "
                elif self.state == "password":
                    self.attempts.append("^C")
                    self.rx += b"\r\nPassword: "
                elif self.state in ("stock", "openipc"):
                    self.line.clear()
                continue
            if b != 0x0D:
                self.line.append(b)
                continue
            text = self.line.decode()
            self.line.clear()
            self._enter(text)

    def _enter(self, text: str) -> None:
        if self.state == "password":
            self.attempts.append(text)
            if text == self.password:
                self.state = "stock"
                self.rx += b"*" * len(text) + b"\r\nU-Boot> "
            else:
                self.rx += b"*" * len(text) + b"\r\nPassword: "
            return
        if self.state in ("linux", "boot"):
            return
        self.commands.append(text)
        prompt = b"U-Boot> " if self.state == "stock" else b"OpenIPC # "
        if self.state == "stock" and text == "printenv ethaddr":
            self.rx += b"ethaddr=00:12:33:26:8A:B0\r\n" + prompt
        elif self.state == "stock" and text.startswith("loady "):
            self.rx += b"## Ready for binary (ymodem) download to 0x82000000 at 115200 bps...\r\n"
            self.state = "ymodem"
            self.rx += bytes((CRC_REQUEST,))
        elif self.state == "stock" and text.startswith("bootm "):
            if self.bootm_ok:
                self.state = "openipc"
                self.rx += (b"Starting kernel ...\r\n\r\nU-Boot 2022.10\r\n"
                            b"Loading Environment from nowhere... OK\r\n\r\nOpenIPC # ")
            else:
                self.rx += b"Wrong Image Format for bootm command\r\n" + prompt
        else:
            self.rx += prompt

    def _ymodem(self, data: bytes) -> None:
        if data == bytes((EOT,)):
            self.eots += 1
            self.rx += bytes((NAK,)) if self.eots == 1 else bytes((ACK, CRC_REQUEST))
            return
        if not data or data[0] not in (SOH, STX):
            return
        size = 128 if data[0] == SOH else 1024
        seq = data[1]
        if seq == 0:
            if not self.header_seen:
                self.header_seen = True
                self.rx += bytes((ACK, CRC_REQUEST))
            else:
                self.state = "stock"
                self.rx += bytes((ACK,)) + b"\r\n## Total Size = 0x0002f5a0\r\nU-Boot> "
            return
        self.received += data[3:3 + size]
        self.rx += bytes((ACK,))

    async def flush_input(self) -> None:
        self.rx.clear()

    async def flush_output(self) -> None:
        pass

    async def bytes_waiting(self) -> int:
        return len(self.rx)

    async def close(self) -> None:
        pass


IMAGE = bytes(range(256)) * 40


def _bootstrap(**kw: object) -> XiongmaiUBootBootstrap:
    return XiongmaiUBootBootstrap(0x82000000, timing=TIMING, **kw)  # type: ignore[arg-type]


async def test_cold_boot_password_loady_bootm() -> None:
    console = FakeXmConsole("boot")
    result = await _bootstrap().bootstrap(console, IMAGE, filename="ram.img")
    assert result.recovery.success, result.recovery.error
    assert result.chainloaded
    assert not console.booted_linux
    assert console.attempts[-1] == PASSWORD
    assert result.preserved_env == {"ethaddr": "00:12:33:26:8a:b0"}
    assert bytes(console.received[: len(IMAGE)]) == IMAGE
    assert console.commands == ["printenv ethaddr", "loady 0x82000000", "bootm 0x82000000"]
    assert console.state == "openipc"


async def test_second_password_is_tried_when_the_first_is_refused() -> None:
    console = FakeXmConsole("password", password="ubootpwd")
    assert await _bootstrap().detect_console(console) == "stock"
    # The probe's CR is an empty attempt; the board just asks again.
    assert [a for a in console.attempts if a not in ("^C", "")] == [PASSWORD, "ubootpwd"]


async def test_no_known_password_is_an_error() -> None:
    console = FakeXmConsole("password", password="something-else")
    with pytest.raises(TimeoutError, match="refused every known password"):
        await _bootstrap().detect_console(console)


async def test_warm_stock_prompt_needs_no_password() -> None:
    console = FakeXmConsole("stock")
    assert await _bootstrap().detect_console(console) == "stock"
    assert console.attempts == []


async def test_warm_openipc_prompt_is_used_as_is() -> None:
    console = FakeXmConsole("openipc")
    result = await _bootstrap().bootstrap(console, IMAGE, filename="ram.img")
    assert result.recovery.success and not result.chainloaded
    assert console.commands == [""]


async def test_a_refused_image_is_reported() -> None:
    console = FakeXmConsole("stock", bootm_ok=False)
    result = await _bootstrap().bootstrap(console, IMAGE, filename="ram.img")
    assert not result.recovery.success
    assert "not seen after bootm" in (result.recovery.error or "")


def test_registered_as_a_handler() -> None:
    bootstrap = create_uboot_bootstrap("xiongmai", load_address=0x82000000)
    assert isinstance(bootstrap, XiongmaiUBootBootstrap)


async def test_loady_sending_its_only_c_with_the_banner() -> None:
    """The 'C' that comes in the same burst as the banner must not be lost."""
    console = FakeXmConsole("stock", repeat_c=False)
    result = await _bootstrap().bootstrap(console, IMAGE, filename="ram.img")
    assert result.recovery.success, result.recovery.error
    assert bytes(console.received[: len(IMAGE)]) == IMAGE
