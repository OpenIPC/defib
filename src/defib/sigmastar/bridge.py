"""The two I2C slaves behind a SigmaStar console: flash bridge and registers."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Protocol

from defib.sigmastar.ch347 import MAX_TRANSFER, I2cNack, SigmaStarError

FLASH_SLAVE = 0x49
REGISTER_SLAVE = 0x59
#: Nobody lives here. A camera without power holds SDA low, which reads as an
#: ACK from every address.
UNUSED_ADDRESS = 0x20

FLASH_SYNC = b"MSTAR"
SPI_WRITE = 0x10
SPI_READ = 0x11
SPI_END = 0x12
FLASH_EXIT = 0x24

REGISTER_SYNC = b"SERDB"
#: Select the channel that carries the PM register space, then take the bus.
REGISTER_SETUP = bytes([0x81, 0x83, 0x84, 0x53, 0x7F, 0x35, 0x71])
REGISTER_LEAVE = bytes([0x34, 0x45])

#: PM_SLEEP registers as (bank, byte), and their CPU addresses.
CONSOLE_RX_ENABLE = (0x0E, 0x13)  # 0x1F001C24 bits 15:8
CONSOLE_RX_BIT = 0x08
RESET = (0x0E, 0x5C)  # 0x1F001CB8
RESET_KEY = 0x79

NOT_FOUND = (
    "no SigmaStar I2C slave answers on the console pins. Check, in this order: "
    "the camera has power; TX and RX (swap them: camera TX is SDA, camera RX is SCL); "
    "GND is connected; no UART adapter is still on the same pins"
)

SDA_LOW = (
    "every I2C address answers, so something holds SDA low: "
    "the camera has no power, or its TX is not the wire on SDA"
)


class I2cMaster(Protocol):
    def write(self, address: int, data: bytes) -> None: ...
    def read(self, address: int, length: int) -> bytes: ...
    def close(self) -> None: ...


class SigmaStarBridge:
    def __init__(self, bus: I2cMaster) -> None:
        self._bus = bus

    def close(self) -> None:
        self._bus.close()

    def answers(self, address: int) -> bool:
        try:
            self._bus.write(address, b"")
        except I2cNack:
            return False
        return True

    def present(self) -> bool:
        """The flash slave answers, and the bus is not just held low."""
        return self.answers(FLASH_SLAVE) and not self.answers(UNUSED_ADDRESS)

    # -- registers -----------------------------------------------------------

    @contextmanager
    def _registers(self) -> Iterator[None]:
        try:
            self._bus.write(REGISTER_SLAVE, REGISTER_SYNC)
        except I2cNack:
            pass  # refused when a cut run left it open; the setup decides
        try:
            for value in REGISTER_SETUP:
                self._bus.write(REGISTER_SLAVE, bytes([value]))
            yield
        finally:
            for value in REGISTER_LEAVE:
                try:
                    self._bus.write(REGISTER_SLAVE, bytes([value]))
                except SigmaStarError:
                    pass  # the last one is always refused: the slave has gone

    @staticmethod
    def _register(where: tuple[int, int]) -> bytes:
        return bytes([0x10, 0, 0, *where])

    def read_register(self, where: tuple[int, int]) -> int:
        with self._registers():
            self._bus.write(REGISTER_SLAVE, self._register(where))
            return self._bus.read(REGISTER_SLAVE, 1)[0]

    def write_register(self, where: tuple[int, int], value: int) -> None:
        with self._registers():
            self._bus.write(REGISTER_SLAVE, self._register(where) + bytes([value]))

    def console_rx(self) -> bool:
        return bool(self.read_register(CONSOLE_RX_ENABLE) & CONSOLE_RX_BIT)

    def disable_console_rx(self) -> None:
        """Stop the console from taking I2C traffic for keypresses. Until reset."""
        value = self.read_register(CONSOLE_RX_ENABLE)
        self.write_register(CONSOLE_RX_ENABLE, value & ~CONSOLE_RX_BIT)
        if self.console_rx():
            raise SigmaStarError("the console receiver stays on: register writes do not work")

    def reset(self) -> None:
        """Reset the SoC. It is gone before it can acknowledge the last byte."""
        try:
            self.write_register(RESET, RESET_KEY)
        except I2cNack:
            pass

    # -- flash bridge --------------------------------------------------------

    def start(self) -> bool:
        """Turn the flash bridge on. False when it was on already."""
        try:
            self._bus.write(FLASH_SLAVE, FLASH_SYNC)
            fresh = True
        except I2cNack:
            fresh = False
        self._bus.write(FLASH_SLAVE, bytes([SPI_END]))
        return fresh

    def stop(self) -> None:
        """Give the flash back to the SoC."""
        self._bus.write(FLASH_SLAVE, bytes([SPI_END]))
        self._bus.write(FLASH_SLAVE, bytes([FLASH_EXIT]))

    def spi(self, out: bytes, read_length: int = 0) -> bytes:
        """One SPI command: chip select stays low from the first byte to the last."""
        step = MAX_TRANSFER - 1
        data = bytearray()
        try:
            for at in range(0, len(out), step):
                self._bus.write(FLASH_SLAVE, bytes([SPI_WRITE]) + out[at:at + step])
            if read_length:
                # Once per command: a second one swallows a byte of data.
                self._bus.write(FLASH_SLAVE, bytes([SPI_READ]))
                while len(data) < read_length:
                    data += self._bus.read(
                        FLASH_SLAVE, min(MAX_TRANSFER, read_length - len(data))
                    )
        except SigmaStarError:
            try:
                self._bus.write(FLASH_SLAVE, bytes([SPI_END]))
            except SigmaStarError:
                pass  # the first error is the one to report
            raise
        self._bus.write(FLASH_SLAVE, bytes([SPI_END]))
        return bytes(data)
