"""CH347T as an I2C master over libusb. Needs pyusb (``defib[sigmastar]``)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from defib.recovery.nor_image import NorError

logger = logging.getLogger(__name__)

WCH_VID = 0x1A86
CH347T_PID = 0x55DB
#: The same chip strapped to a mode without I2C, and its bigger sibling.
OTHER_PIDS = {
    0x55DA: "a CH347T in mode 0 (two UARTs)",
    0x55DC: "a CH347T in mode 2 (HID)",
    0x55DD: "a CH347T in mode 3 (UART and JTAG)",
    0x55DE: "a CH347F, which is not supported",
}

INTERFACE = 2
EP_OUT = 0x06
EP_IN = 0x86

#: Data bytes in one I2C transaction, the address not counted.
MAX_TRANSFER = 60

STREAM = 0xAA
START, STOP, END = 0x74, 0x75, 0x00
WRITE, READ, SPEED = 0x80, 0xC0, 0x60

#: kHz to clock code. 750 kHz exists and misread the flash id on the test board.
SPEEDS = {100: 1, 400: 2}
DEFAULT_SPEED = 400

#: Long on purpose: another device resetting on the same hub stalls transfers for
#: seconds, and an unplugged programmer fails at once anyway.
TIMEOUT_MS = 15000


class SigmaStarError(NorError):
    """The programmer, the bridge or the flash behind it failed."""


class Ch347Error(SigmaStarError):
    """USB-level failure: no programmer, cannot claim, transfer error."""


class I2cNack(SigmaStarError):
    """The slave did not acknowledge."""


def _require_usb() -> Any:
    try:
        import usb.core
        import usb.util
    except ImportError as e:  # pragma: no cover - depends on install extras
        raise Ch347Error(
            "pyusb is required for the CH347 programmer — "
            "install it with: pip install 'defib[sigmastar]'"
        ) from e
    return usb


@dataclass
class FoundProgrammer:
    handle: Any  # usb.core.Device
    bus: int
    address: int
    port_numbers: tuple[int, ...] = ()

    @property
    def usb_path(self) -> str:
        """Physical topology path, e.g. ``1-4.2``."""
        return f"{self.bus}-{'.'.join(str(p) for p in self.port_numbers) or '?'}"

    def __str__(self) -> str:
        return f"CH347T at {self.usb_path} (bus {self.bus} addr {self.address})"


def find_programmer(usb_path: str = "") -> FoundProgrammer | None:
    """The one CH347T on the bus, or None. Several without a path is an error."""
    usb = _require_usb()
    try:
        present = list(usb.core.find(idVendor=WCH_VID, find_all=True))
    except Exception as e:
        # NoBackendError (no libusb) is not a USBError.
        raise Ch347Error(f"cannot enumerate USB devices: {e}") from e
    found = [
        (dev.idProduct, FoundProgrammer(
            dev, dev.bus, dev.address, tuple(getattr(dev, "port_numbers", None) or ())
        ))
        for dev in present
    ]
    if usb_path:
        found = [f for f in found if f[1].usb_path == usb_path]
    good = [f for pid, f in found if pid == CH347T_PID]
    if len(good) > 1:
        paths = ", ".join(sorted(f.usb_path for f in good))
        raise Ch347Error(f"{len(good)} CH347T present ({paths}) — narrow it down with --usb-path")
    if not good:
        for pid, other in found:
            if pid in OTHER_PIDS:
                raise Ch347Error(
                    f"found {OTHER_PIDS[pid]} at {other.usb_path}: I2C needs a CH347T "
                    "in mode 1 (UART+I2C+SPI, 1a86:55db)"
                )
    return good[0] if good else None


async def wait_for_programmer(
    timeout: float = 30.0, usb_path: str = "", poll_interval: float = 0.25
) -> FoundProgrammer:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        found = await asyncio.to_thread(find_programmer, usb_path)
        if found is not None:
            return found
        if loop.time() >= deadline:
            where = f" at {usb_path}" if usb_path else ""
            raise Ch347Error(f"no CH347T programmer (1a86:55db){where} after {timeout:.0f}s")
        await asyncio.sleep(poll_interval)


def write_packet(address: int, data: bytes) -> bytes:
    """START, address, ``data``, STOP. Every byte sent is answered by its ACK."""
    if len(data) > MAX_TRANSFER:
        raise ValueError(f"an I2C write takes up to {MAX_TRANSFER} bytes, got {len(data)}")
    return bytes([STREAM, START, WRITE | (len(data) + 1), address << 1, *data, STOP, END])


def read_packet(address: int, length: int) -> bytes:
    """START, address, ``length`` bytes (the last one NACKed), STOP."""
    if not 1 <= length <= MAX_TRANSFER:
        raise ValueError(f"an I2C read takes 1 to {MAX_TRANSFER} bytes, got {length}")
    more = [READ | (length - 1)] if length > 1 else []
    return bytes([STREAM, START, WRITE | 1, address << 1 | 1, *more, READ, STOP, END])


class Ch347I2c:
    """An opened programmer. Blocking; callers run it in a thread."""

    def __init__(
        self, found: FoundProgrammer, speed: int = DEFAULT_SPEED, timeout_ms: int = TIMEOUT_MS
    ) -> None:
        if speed not in SPEEDS:
            raise Ch347Error(f"I2C speed {speed} kHz: choose {' or '.join(map(str, SPEEDS))}")
        self._found = found
        self._dev = found.handle
        self._speed = speed
        self._timeout_ms = timeout_ms
        self._claimed = False
        self._lost = False

    def open(self) -> None:
        usb = _require_usb()
        try:
            usb.util.claim_interface(self._dev, INTERFACE)
            self._claimed = True
            self._drain()
            self._dev.write(EP_OUT, bytes([STREAM, SPEED | SPEEDS[self._speed], END]),
                            self._timeout_ms)
        except (usb.core.USBError, NotImplementedError) as e:
            self.close()
            raise Ch347Error(
                f"cannot open {self._found}: {e} (is another program using it? Linux needs "
                "root or a udev rule for 1a86:55db; Windows needs the WinUSB driver on "
                "interface 2)"
            ) from e

    def _drain(self) -> None:
        """Drop replies an interrupted run left behind."""
        try:
            while self._dev.read(EP_IN, 512, 20):
                pass
        except Exception as e:
            # A timeout means empty. Anything else shows up on the next write.
            logger.debug("drain ended: %s", e)

    def close(self) -> None:
        usb = _require_usb()
        try:
            if self._claimed:
                usb.util.release_interface(self._dev, INTERFACE)
            usb.util.dispose_resources(self._dev)
        except Exception:  # pragma: no cover - teardown is best-effort
            logger.debug("cleanup failed for %s", self._found, exc_info=True)
        self._claimed = False

    def _transfer(self, packet: bytes, expected: int) -> bytes:
        if self._lost:
            raise Ch347Error("an earlier USB transfer was lost: run the command again")
        # A late reply would be taken for the next one's: stay unusable until
        # this one is complete.
        self._lost = True
        reply = b""
        try:
            self._dev.write(EP_OUT, packet, self._timeout_ms)
            while len(reply) < expected:
                part = bytes(self._dev.read(EP_IN, 512, self._timeout_ms))
                if not part:
                    raise Ch347Error("empty USB reply")
                reply += part
        except Ch347Error:
            raise
        except Exception as e:
            raise Ch347Error(f"CH347T transfer failed: {e}") from e
        if len(reply) != expected:
            raise Ch347Error(f"CH347T answered {len(reply)} bytes, expected {expected}")
        self._lost = False
        return reply

    def write(self, address: int, data: bytes) -> None:
        """Raises I2cNack unless the slave took the address and every byte."""
        acks = self._transfer(write_packet(address, data), len(data) + 1)
        for at, ack in enumerate(acks):
            if ack != 1:
                what = "its address" if at == 0 else f"byte {at} of {len(data)}"
                raise I2cNack(f"I2C slave {address:#04x} refused {what}")

    def read(self, address: int, length: int) -> bytes:
        # After a refused address the CH347T stops clocking and fills the rest
        # with FF, which looks like erased flash: only the ACK tells.
        reply = self._transfer(read_packet(address, length), length + 1)
        if reply[0] != 1:
            raise I2cNack(f"I2C slave {address:#04x} refused its address")
        return reply[1:]
