"""SPI NOR commands, over anything that can run one SPI command."""

from __future__ import annotations

import time
from typing import Protocol

from defib.recovery.nor_image import ERASE_SIZE, MAX_FLASH_SIZE
from defib.sigmastar.ch347 import SigmaStarError

PAGE_SIZE = 0x100

READ_ID = 0x9F
READ_SFDP = 0x5A
READ_STATUS = 0x05
WRITE_STATUS = 0x01
WRITE_ENABLE = 0x06
READ_DATA = 0x03
PAGE_PROGRAM = 0x02
BLOCK_ERASE = 0xD8

BUSY = 0x01
WRITE_ENABLED = 0x02
#: BP0..BP3. Bit 6 is left alone: on Macronix it is quad enable.
PROTECTED = 0x3C

ID_READS = 5


class SpiBus(Protocol):
    def spi(self, out: bytes, read_length: int = 0) -> bytes: ...


def _address(at: int) -> bytes:
    if not 0 <= at < MAX_FLASH_SIZE:
        raise ValueError(f"flash address {at:#x} is outside 24 bits")
    return at.to_bytes(3, "big")


def sfdp_size(read: bytes) -> int | None:
    """Chip size from the first 256 bytes of SFDP, or None without a table."""
    if read[:4] != b"SFDP" or read[8] != 0:
        return None
    table = int.from_bytes(read[12:15], "little")
    if table + 8 > len(read):
        return None
    density = int.from_bytes(read[table + 4:table + 8], "little")
    if density & 0x80000000:
        return None  # 4 Gbit and up: nothing defib writes here
    return (density + 1) // 8


class SpiNor:
    def __init__(self, bus: SpiBus) -> None:
        self._bus = bus

    def read_id(self) -> bytes:
        """The JEDEC id, when it is the same every time.

        The first one after the bridge starts is thrown away: it was wrong once
        on the test board.
        """
        self._bus.spi(bytes([READ_ID]), 3)
        ids = {self._bus.spi(bytes([READ_ID]), 3) for _ in range(ID_READS)}
        if len(ids) > 1:
            seen = ", ".join(sorted(i.hex() for i in ids))
            raise SigmaStarError(
                f"the flash id changes between reads ({seen}): "
                "shorten the wires or use --i2c-speed 100"
            )
        (chip,) = ids
        if len(set(chip)) == 1:
            raise SigmaStarError(
                f"the bridge answers but no SPI NOR does (id {chip.hex()}); "
                "SPI NAND is not supported"
            )
        return chip

    def size(self, chip: bytes) -> int:
        """From SFDP and the id's capacity byte, which must agree."""
        table = sfdp_size(self._bus.spi(bytes([READ_SFDP, 0, 0, 0, 0]), 256))
        coded = 1 << chip[2] if 0x10 <= chip[2] <= 0x1F else None
        if table and coded and table != coded:
            raise SigmaStarError(
                f"flash {chip.hex()}: its id says {coded:#x} bytes and its SFDP table {table:#x}"
            )
        size = table or coded
        if size is None:
            raise SigmaStarError(f"flash {chip.hex()} does not tell its size")
        if size > MAX_FLASH_SIZE:
            raise SigmaStarError(
                f"flash {chip.hex()} has {size // 0x100000} MiB; up to 16 MiB is supported"
            )
        return size

    def status(self) -> int:
        return self._bus.spi(bytes([READ_STATUS]), 1)[0]

    def _wait(self, seconds: float, what: str) -> None:
        deadline = time.monotonic() + seconds
        while self.status() & BUSY:
            if time.monotonic() > deadline:
                raise SigmaStarError(f"{what} did not finish in {seconds:.0f}s")

    def _write_enable(self) -> None:
        self._bus.spi(bytes([WRITE_ENABLE]))
        if not self.status() & WRITE_ENABLED:
            raise SigmaStarError("the flash does not accept write enable")

    def unprotect(self) -> bool:
        """Clear block protection. True when there was any."""
        status = self.status()
        if not status & PROTECTED:
            return False
        self._write_enable()
        self._bus.spi(bytes([WRITE_STATUS, status & ~(PROTECTED | BUSY | WRITE_ENABLED)]))
        self._wait(2, "clearing the write protection")
        if self.status() & PROTECTED:
            raise SigmaStarError(
                f"the flash stays write-protected (status {self.status():#04x}): "
                "its WP# pin may be held low"
            )
        return True

    def read(self, at: int, length: int) -> bytes:
        return self._bus.spi(bytes([READ_DATA]) + _address(at), length)

    def erase(self, at: int) -> None:
        if at % ERASE_SIZE:
            raise ValueError(f"erase address {at:#x} is not 64 KiB aligned")
        self._write_enable()
        self._bus.spi(bytes([BLOCK_ERASE]) + _address(at))
        self._wait(5, f"erasing {at:#x}")

    def program(self, at: int, data: bytes) -> None:
        """Program whole pages; blank ones are skipped."""
        if at % PAGE_SIZE:
            raise ValueError(f"program address {at:#x} is not page aligned")
        for offset in range(0, len(data), PAGE_SIZE):
            page = data[offset:offset + PAGE_SIZE]
            if not page.strip(b"\xff"):
                continue
            self._write_enable()
            self._bus.spi(bytes([PAGE_PROGRAM]) + _address(at + offset) + page)
            self._wait(1, f"programming {at + offset:#x}")
