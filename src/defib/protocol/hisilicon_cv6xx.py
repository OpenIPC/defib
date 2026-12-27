"""HiSilicon CV6xx boot recovery protocol for HI3516CV6xx series.

Protocol flow:
1. Handshake: Send DEADBEEF magic with baud rate, loop until "uart ddr"/"uart flash"
2. Board ID query: Send CE frame with timestamps, get CPU/Board ID
3. Parse composite boot file: GSL + DDR params (multiple tables) + U-Boot
4. Transfer: GSL → 0x04021A00, DDR table → 0x41000000, wait DDR training, U-Boot → 0x41000000
"""

from __future__ import annotations

import asyncio
import logging
import re
import struct
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Callable

from defib.protocol.base import BootProtocol, ProtocolError
from defib.protocol.crc import ACK_BYTE, append_crc, append_crc_le, verify_crc
from defib.protocol.frames import (
    CV6XX_BOARDID_MAGIC,
    CV6XX_DDR_PARAMS_MAGIC,
    CV6XX_GSL_MAGIC,
    CV6XX_HANDSHAKE_MAGIC,
    CV6XX_UBOOT_MAGIC,
)
from defib.protocol.registry import register
from defib.recovery.events import (
    HandshakeResult,
    ProgressEvent,
    RecoveryResult,
    Stage,
)
from defib.transport.base import Transport, TransportTimeout

logger = logging.getLogger(__name__)

CV6XX_SOCS = frozenset([
    "hi3516cv608", "hi3516cv610", "hi3516cv613",
    "hi3516dv500", "hi3519dv500",
])

# The CV6xx GSL protocol downloads the composite image at CP_STEP1_ADDR,
# after the BootROM/GSL stack and BSS reserved at the start of SRAM.
GSL_LOAD_ADDR = 0x04021A00
DDR_LOAD_ADDR = 0x41000000
UBOOT_LOAD_ADDR = 0x41000000
DDR_TRAINING_WAIT = 1.5  # seconds
# The bootrom and SPL answer a frame with ACK_BYTE, or with NAK_BYTE ("U")
# to ask for it again. A frame NAKed this many times in a row is refused.
NAK_BYTE = b"U"
FRAME_RETRIES = 10
# How long past DDR_TRAINING_WAIT to keep waiting once the SPL has printed the
# table header but not yet "DDR size". A board that trains does it within tens
# of milliseconds of the header (a stock CV610 boot: ~35 ms), so this is slack
# for a slow link, not for slow training.
DDR_TRAINING_TIMEOUT = 10.0  # seconds

# What the SPL prints over UART while it brings up DDR from the uploaded table
# (#148). It names the table first, and once the controller has trained it
# prints the size. A table built for another chip SKU it calls incorrect (see
# SVB_TYPE_SKUS), and it then trains from the boot table in flash and starts
# the U-Boot there, so nothing will take the upload that follows.
SPL_TABLE_HEADER = "boot table file name"
SPL_DDR_TRAINED = "DDR size"
SPL_TABLE_REJECTED = "The table is incorrect"

# A running system can log "flash" before manual power cycling. Match the
# DV500 ROM line or the GSL's boot table banner, including fragmented reads.
DV500_FLASH = re.compile(rb"(?:^|[\r\n])(?:flash(?:[\r\n]|$)|boot table (?:board switch|version|file name))")

# "The table is incorrect" is the GSL's SVB check, not a DDR check (Hi3516CV610
# SDK V1.0.2.0, gsl/boot/svb.c check_svb_version_id(), constants in
# gsl/include/svb.h). The DDR table writes a product type into bits [5:2] of
# SYSCTRL 0x11020134; the GSL compares it with the chip's OTP version ID
# (0x101E010C) and refuses any pair not listed here. The K662C6S factory GSL in
# the 20s/20g images makes the same check. Every published table carries the
# write as one register entry, (0x11020134, type, ...), at table offset 760.
# Entries are four words each and start at offset 8 mod 16, so only those
# offsets are read: an address in another entry's value or delay word is not
# a write to it.
# The map is the cv608/cv610 GSL's: Hi3519DV500 tables write that register
# too, with another meaning, so only a table whose header names one of these
# chips (the .xlsm file name, at table offset 56) is read this way.
SVB_TYPE_REG = 0x11020134
SVB_ENTRY_SIZE = 16
SVB_ENTRY_PHASE = 8
SVB_TABLE_NAME_OFFSET = 56
SVB_TABLE_CHIPS = (b"Hi3516CV608-", b"Hi3516CV610-")
SVB_TYPE_SKUS = {
    1: "Hi3516CV610 10B (OTP ID 0x240101)",
    2: "Hi3516CV610 20B/20S/20G (OTP ID 0x240103-0x240105)",
    3: "Hi3516CV610 00B/00S/00G (OTP ID 0x240106-0x240108)",
    4: "Hi3516CV608 (OTP ID 0x240180)",
}

# Bounds for parse_cv6xx_boot(), from the composite images OpenIPC publishes.
# Two image-tool layouts are known: hi3516cv608/cv610 put the GSL header at
# 0x800 with 0x400 between the GSL and the DDR header; hi3519dv500 puts it at
# 0x1200 with 0x100 between them (#130). The bounds sit well past both so the
# next generation's layout still parses, while a scan of a wrong or corrupt
# file stays short and cannot wander into the U-Boot payload.
#
# Every header in either layout starts on a 0x100 boundary, and every GSL and
# U-Boot payload length is a multiple of 0x200.
IMAGE_ALIGNMENT = 0x100
CODE_ALIGNMENT = 0x200
# The header fields the parser reads: magic, version, structure and signature
# lengths and the payload length at +36 for a code image; up to the 8-byte
# board map at +300 for the DDR header.
IMAGE_HEADER_FIELDS_SIZE = 40
DDR_PARAMS_FIELDS_SIZE = 308
# Where the GSL header may start: 0x800 and 0x1200 seen, 64 KiB allowed.
MAX_GSL_HEADER_OFFSET = 0x10000
# GSL end to DDR header: 0x400 and 0x100 seen, 4 KiB allowed.
MAX_SECTION_GAP = 0x1000
# The board map at +300 is 8 bytes, one table index per board ID, so a ninth
# table could never be selected; every published image carries one.
MAX_DDR_TABLES = 8


def _emit(callback: Callable[[ProgressEvent], None] | None, event: ProgressEvent) -> None:
    if callback is not None:
        callback(event)


@dataclass
class CV6xxBootParts:
    """Parsed sections of a CV6xx composite boot file."""
    gsl_data: bytes
    gsl_size: int
    params_start: int
    # Where DDR table 0 starts in file_data: past the DDR header's structure
    # and its params-area offset, both validated by the parser. Kept rather
    # than recomputed, so build_ddr_table() cannot read the header any
    # differently from how it was checked.
    first_table_offset: int
    table_count: int
    table_size: int
    board_mapping: bytes
    uboot_data: bytes
    file_data: bytes


@dataclass(frozen=True)
class _CodeImage:
    """Validated code-image header and payload bounds."""

    offset: int
    structure_length: int
    payload_length: int

    @property
    def end(self) -> int:
        return self.offset + self.structure_length + self.payload_length


@dataclass(frozen=True)
class _DdrParamsImage:
    """Validated DDR parameter-image header and table bounds."""

    offset: int
    structure_length: int
    table_offset: int
    table_size: int
    table_count: int
    board_mapping: bytes

    @property
    def tables_end(self) -> int:
        return self.table_offset + self.table_size * self.table_count


def _magic_offsets(
    file_data: bytes,
    magic: int,
    start: int = 0,
    end: int | None = None,
) -> Iterator[int]:
    """Yield aligned occurrences of an image magic within the requested range."""
    magic_bytes = struct.pack("<I", magic)
    limit = len(file_data) if end is None else min(end, len(file_data))
    offset = file_data.find(magic_bytes, start, limit)
    while offset >= 0:
        if offset % IMAGE_ALIGNMENT == 0:
            yield offset
        offset = file_data.find(magic_bytes, offset + 1, limit)


def _parse_code_image(file_data: bytes, offset: int, magic: int, name: str) -> _CodeImage:
    """Validate a GSL/U-Boot image header and return its payload bounds."""
    if offset + IMAGE_HEADER_FIELDS_SIZE > len(file_data):
        raise ProtocolError(f"Truncated {name} header at 0x{offset:X}")

    image_magic, version, structure_length, signature_length = struct.unpack_from(
        "<4I", file_data, offset,
    )
    payload_length = struct.unpack_from("<I", file_data, offset + 36)[0]

    if image_magic != magic:
        raise ProtocolError(f"Invalid {name} magic at 0x{offset:X}")
    if version == 0:
        raise ProtocolError(f"Invalid {name} structure version at 0x{offset:X}")
    if (
        structure_length < IMAGE_HEADER_FIELDS_SIZE
        or structure_length % IMAGE_ALIGNMENT != 0
        or signature_length == 0
        or signature_length > structure_length
    ):
        raise ProtocolError(f"Invalid {name} structure bounds at 0x{offset:X}")
    if payload_length == 0 or payload_length % CODE_ALIGNMENT != 0:
        raise ProtocolError(f"Invalid {name} payload length at 0x{offset:X}")

    image = _CodeImage(offset, structure_length, payload_length)
    if image.end > len(file_data):
        raise ProtocolError(f"Truncated {name} payload at 0x{offset:X}")
    return image


def _parse_ddr_params(file_data: bytes, offset: int) -> _DdrParamsImage:
    """Validate a DDR parameter header, board map, and all declared tables."""
    if offset + DDR_PARAMS_FIELDS_SIZE > len(file_data):
        raise ProtocolError(f"Truncated DDR params header at 0x{offset:X}")

    magic, version, structure_length, signature_length = struct.unpack_from(
        "<4I", file_data, offset,
    )
    params_area_offset, table_size, table_count = struct.unpack_from(
        "<3I", file_data, offset + 32,
    )
    board_mapping = file_data[offset + 300:offset + 308]

    if magic != CV6XX_DDR_PARAMS_MAGIC:
        raise ProtocolError(f"Invalid DDR params magic at 0x{offset:X}")
    if version == 0:
        raise ProtocolError(f"Invalid DDR params structure version at 0x{offset:X}")
    if (
        structure_length < DDR_PARAMS_FIELDS_SIZE
        or structure_length % IMAGE_ALIGNMENT != 0
        or signature_length == 0
        or signature_length > structure_length
        or params_area_offset % IMAGE_ALIGNMENT != 0
    ):
        raise ProtocolError(f"Invalid DDR params structure bounds at 0x{offset:X}")
    if (
        table_size == 0
        or table_size % IMAGE_ALIGNMENT != 0
        or not 1 <= table_count <= MAX_DDR_TABLES
    ):
        raise ProtocolError(f"Invalid DDR table dimensions at 0x{offset:X}")
    if not any(index < table_count for index in board_mapping):
        raise ProtocolError(f"DDR board mapping has no valid table at 0x{offset:X}")
    if any(index != 0xFF and index >= table_count for index in board_mapping):
        raise ProtocolError(f"DDR board mapping is out of range at 0x{offset:X}")

    table_offset = offset + structure_length + params_area_offset
    params = _DdrParamsImage(
        offset,
        structure_length,
        table_offset,
        table_size,
        table_count,
        board_mapping,
    )
    if params.tables_end > len(file_data):
        raise ProtocolError(f"Truncated DDR tables at 0x{offset:X}")
    return params


def parse_cv6xx_boot(file_data: bytes) -> CV6xxBootParts:
    """Parse a CV6xx composite boot file into its constituent parts.

    Image-tool generations use different key and image-header sizes, placing
    the GSL header at offsets including 0x800 and 0x1200. Locate a candidate
    header, then accept it only when its declared payload is followed by a
    structurally valid DDR parameter image and U-Boot image.
    """
    layouts: list[CV6xxBootParts] = []
    gsl_scan_end = min(len(file_data), MAX_GSL_HEADER_OFFSET + 4)

    for gsl_offset in _magic_offsets(file_data, CV6XX_GSL_MAGIC, end=gsl_scan_end):
        try:
            gsl = _parse_code_image(file_data, gsl_offset, CV6XX_GSL_MAGIC, "GSL")
        except ProtocolError:
            continue

        params_scan_end = min(len(file_data), gsl.end + MAX_SECTION_GAP + 4)
        for params_offset in _magic_offsets(
            file_data,
            CV6XX_DDR_PARAMS_MAGIC,
            start=gsl.end,
            end=params_scan_end,
        ):
            try:
                params = _parse_ddr_params(file_data, params_offset)
                uboot = _parse_code_image(
                    file_data,
                    params.tables_end,
                    CV6XX_UBOOT_MAGIC,
                    "U-Boot",
                )
            except ProtocolError:
                continue

            layouts.append(CV6xxBootParts(
                gsl_data=file_data[:gsl.end],
                gsl_size=gsl.end,
                params_start=params.offset,
                first_table_offset=params.table_offset,
                table_count=params.table_count,
                table_size=params.table_size,
                board_mapping=params.board_mapping,
                uboot_data=file_data[uboot.offset:uboot.end],
                file_data=file_data,
            ))

    if not layouts:
        raise ProtocolError("No structurally valid CV6xx GSL/DDR/U-Boot layout found")
    if len(layouts) > 1:
        raise ProtocolError("Ambiguous CV6xx boot image: multiple valid GSL layouts found")
    return layouts[0]


def wrap_cv6xx_payload(header_source: bytes, payload: bytes) -> bytes:
    """Wrap an arbitrary blob in the CV6xx U-Boot header.

    The CV6xx bootrom validates the U-Boot magic at byte 0 and reads
    the code-offset field at byte 8 (= 0x400) to decide where to jump
    inside the loaded blob. ``header_source`` is the uboot_data section
    of a valid composite boot file (e.g. ``parse_cv6xx_boot(blob).uboot_data``);
    we reuse its 1024-byte header verbatim and patch only the payload
    length field at byte 36. Callers must link the payload at
    ``UBOOT_LOAD_ADDR + 0x400`` so its first instruction lands where
    the bootrom jumps.
    """
    if len(header_source) < 1024:
        raise ValueError("header_source must be at least 1024 bytes")
    header = bytearray(header_source[:1024])
    struct.pack_into("<I", header, 36, len(payload))
    return bytes(header) + payload


def _selected_table(parts: CV6xxBootParts, board_id: int) -> bytes:
    """The DDR table the board map selects for a board ID."""
    mapping = parts.board_mapping
    mapped_index = board_id if board_id < len(mapping) else 0
    mapped_index = mapping[mapped_index]

    if mapped_index >= parts.table_count:
        mapped_index = 0

    table_offset = parts.first_table_offset + (mapped_index * parts.table_size)
    return parts.file_data[table_offset:table_offset + parts.table_size]


def build_ddr_table(parts: CV6xxBootParts, board_id: int = 0) -> bytes:
    """Build the DDR initialization table for a specific board ID."""
    # Preserve the REE key and DDR image headers, then append the selected table.
    return (
        parts.file_data[parts.gsl_size:parts.first_table_offset]
        + _selected_table(parts, board_id)
    )


def table_svb_type(parts: CV6xxBootParts, board_id: int = 0) -> int | None:
    """The SVB product type the selected DDR table writes, if it carries one.

    The value is a key of SVB_TYPE_SKUS: the chip SKUs the GSL will accept the
    table on."""
    table = _selected_table(parts, board_id)
    if not table[SVB_TABLE_NAME_OFFSET:].startswith(SVB_TABLE_CHIPS):
        return None
    for offset in range(SVB_ENTRY_PHASE, len(table) - 7, SVB_ENTRY_SIZE):
        address, value = struct.unpack_from("<2I", table, offset)
        if address == SVB_TYPE_REG and value in SVB_TYPE_SKUS:
            return int(value)
    return None


@register
class HiSiliconCV6xx(BootProtocol):
    """HI3516CV6xx series boot protocol."""

    def __init__(
        self,
        ddr_training_wait: float = DDR_TRAINING_WAIT,
        ddr_training_timeout: float = DDR_TRAINING_TIMEOUT,
        *,
        require_uart_ddr: bool = False,
        expected_board_id: int | None = None,
        expected_ddr_mib: int | None = None,
    ) -> None:
        self._dv500 = False
        self._require_uart_ddr = require_uart_ddr
        self._expected_board_id = expected_board_id
        self._expected_ddr_mib = expected_ddr_mib
        self._board_id: int = 0
        self._cpu_id: int | None = None
        # Set by _send_frame_wait_ack: True when the frame failed because the
        # device NAKed every retransmission, False when it went quiet.
        self._last_frame_refused = False
        # Set by _send_data_to_bootrom on failure: which frame it was ("head",
        # "data" or "tail") and, for data frames, its 1-based index.
        self._last_failed_frame: tuple[str, int] | None = None
        self._ddr_training_wait = ddr_training_wait
        self._ddr_training_timeout = ddr_training_timeout

    @classmethod
    def name(cls) -> str:
        return "HiSilicon CV6xx"

    @classmethod
    def matches(cls, chip_name: str) -> bool:
        return chip_name.lower() in CV6XX_SOCS

    @classmethod
    def family(cls) -> frozenset[str]:
        return CV6XX_SOCS

    def set_target(self, chip: str) -> None:
        """Select ROM timing independently of the board's DDR table."""
        self._dv500 = chip.partition(":")[0].lower() in ("hi3516dv500", "hi3519dv500")

    async def handshake(
        self,
        transport: Transport,
        on_progress: Callable[[ProgressEvent], None] | None = None,
    ) -> HandshakeResult:
        """Send DEADBEEF handshake until 'uart ddr' or 'uart flash' response."""
        _emit(on_progress, ProgressEvent(
            stage=Stage.HANDSHAKE, bytes_sent=0, bytes_total=1,
            message="Waiting for bootrom... power-cycle the device now!",
        ))

        # Build handshake frame: magic + baudrate(LE) + serial params + CRC(LE)
        frame = bytearray(CV6XX_HANDSHAKE_MAGIC)
        frame += struct.pack("<I", 115200)  # baudrate
        frame += bytearray([8, 1, 0, 9])   # serial format params
        frame_bytes = append_crc_le(frame)

        # On DV500 a 10 ms gap can miss the ROM, and waiting another
        # 500 ms after "uart ddr" can lose the first GSL frame to flash boot.
        interval, settle = (0.004, 0.030) if self._dv500 else (0.010, 0.500)
        buffer = bytearray()
        while True:
            await transport.write(frame_bytes)
            await asyncio.sleep(interval)

            try:
                waiting = await transport.bytes_waiting()
                if not waiting:
                    continue
                buffer += await transport.read(waiting, timeout=0.01)
            except TransportTimeout:
                continue
            if b"uart flash" in buffer:
                if self._require_uart_ddr:
                    return HandshakeResult(success=False, message="Expected uart ddr, got uart flash")
                break
            if b"uart ddr" in buffer:
                break
            if self._dv500 and DV500_FLASH.search(buffer):
                return HandshakeResult(success=False, message="BootROM selected flash")
            # Keep enough of a fragmented reply, even on a noisy UART.
            del buffer[:-32]

        await asyncio.sleep(settle)
        if self._dv500 and b"uart ddr" in buffer:
            # A second banner can arrive while the UART settles. Check it
            # before flushing input or sending GSL to a running bootloader.
            pending = await transport.bytes_waiting()
            if pending:
                buffer += await transport.read(pending, timeout=0.1)
            if DV500_FLASH.search(buffer) or b"uart flash" in buffer:
                return HandshakeResult(success=False, message="BootROM selected flash")
        await transport.flush_input()
        _emit(on_progress, ProgressEvent(
            stage=Stage.HANDSHAKE, bytes_sent=1, bytes_total=1,
            message="BootROM handshake complete",
        ))
        return HandshakeResult(success=True, message="BootROM handshake complete")

    async def _get_board_id(self, transport: Transport) -> int:
        """Query the device for board ID."""
        t_bytes = struct.pack(">I", int(time.time()))
        frame = bytearray(CV6XX_BOARDID_MAGIC) + t_bytes + t_bytes
        frame_bytes = append_crc(frame)

        await transport.flush_input()
        await transport.write(frame_bytes)

        strict = self._require_uart_ddr or self._expected_board_id is not None
        invalid = False
        buf = bytearray()
        start = time.monotonic()
        while time.monotonic() - start < 2.0:
            try:
                waiting = await transport.bytes_waiting()
                if waiting > 0:
                    chunk = await transport.read(waiting, timeout=0.1)
                    buf += chunk
                    # A false start can overlap the next valid frame. Keep
                    # incomplete candidates across reads and skip one byte
                    # on a bad type, CRC or trailer.
                    idx = buf.find(b"\xce")
                    while idx >= 0 and len(buf) >= idx + 11:
                        resp = buf[idx:idx + 11]
                        if resp[10] == 0xAA and (not strict or (
                            resp[1:4] == b"\x01\x00\x04" and verify_crc(resp[:10])
                        )):
                            self._cpu_id = resp[1]
                            board_id = struct.unpack(">I", resp[4:8])[0]
                            self._board_id = board_id
                            # Push back any unconsumed bytes after the response
                            remaining = buf[idx + 11:]
                            if remaining:
                                try:
                                    await transport.unread(bytes(remaining))
                                except NotImplementedError:
                                    pass
                            return int(board_id)
                        invalid = True
                        idx = buf.find(b"\xce", idx + 1)
                    del buf[:idx if idx >= 0 else len(buf)]
            except TransportTimeout:
                pass
            await asyncio.sleep(0.01)

        if strict:
            if invalid:
                raise ProtocolError("Invalid GSL board ID reply or CRC")
            raise ProtocolError("No GSL board ID reply")
        return 0

    async def _send_frame_wait_ack(
        self,
        transport: Transport,
        data: bytes,
        timeout: float = 4.0,
    ) -> bool:
        """Send frame and wait for ACK with NAK retransmission.

        On failure, ``self._last_frame_refused`` says whether the device
        NAKed every retransmission (it read the frame and does not want it)
        rather than going quiet.
        """
        self._last_frame_refused = False
        await transport.write(data)
        retries = 0
        start = time.monotonic()

        while time.monotonic() - start < timeout:
            try:
                response = await transport.read(1, timeout=timeout)
            except TransportTimeout:
                return False

            if response == ACK_BYTE:
                return True
            if response == NAK_BYTE:
                # Every copy sent gets its answer read, the last one too: a
                # frame is only refused once all 1 + FRAME_RETRIES copies
                # have been NAKed.
                if retries >= FRAME_RETRIES:
                    self._last_frame_refused = True
                    return False
                await transport.write(data)
                retries += 1
                continue

        return False

    async def _send_data_to_bootrom(
        self,
        transport: Transport,
        data: bytes,
        address: int,
        stage: Stage,
        on_progress: Callable[[ProgressEvent], None] | None = None,
    ) -> bool:
        """Send data using V500-style HEAD/DATA/TAIL with per-chunk ACK.

        On failure, ``self._last_failed_frame`` names the frame that failed.
        """
        self._last_failed_frame = None
        total = len(data)

        # HEAD frame
        head = b"\xfe\x00\xff\x01"
        head += struct.pack(">I", total)
        head += struct.pack(">I", address)
        head = append_crc(head)

        if not await self._send_frame_wait_ack(transport, head):
            self._last_failed_frame = ("head", 0)
            return False

        # DATA frames
        idx = 0
        pos = 0
        remaining = total
        while remaining > 0:
            idx += 1
            chunk_size = min(1024, remaining)
            chunk = data[pos:pos + chunk_size]
            pos += chunk_size
            remaining -= chunk_size

            frame = b"\xda"
            frame += struct.pack("B", idx & 0xFF)
            frame += struct.pack("B", (~idx) & 0xFF)
            frame += chunk
            frame = append_crc(frame)

            _emit(on_progress, ProgressEvent(
                stage=stage, bytes_sent=pos, bytes_total=total,
            ))

            if not await self._send_frame_wait_ack(transport, frame):
                self._last_failed_frame = ("data", idx)
                return False

        # TAIL frame
        count = ((total + 1023) // 1024) + 1
        tail = b"\xed"
        tail += struct.pack("B", count & 0xFF)
        tail += struct.pack("B", (~count) & 0xFF)
        tail = append_crc(tail)

        if not await self._send_frame_wait_ack(transport, tail):
            self._last_failed_frame = ("tail", 0)
            return False

        _emit(on_progress, ProgressEvent(
            stage=stage, bytes_sent=total, bytes_total=total,
        ))
        return True

    async def send_firmware(
        self,
        transport: Transport,
        firmware: bytes,
        on_progress: Callable[[ProgressEvent], None] | None = None,
        uboot_override: bytes | None = None,
    ) -> RecoveryResult:
        stages: list[Stage] = []

        # Parse the composite boot file
        try:
            parts = parse_cv6xx_boot(firmware)
        except ProtocolError as e:
            return RecoveryResult(success=False, error=str(e))

        uboot_payload = uboot_override if uboot_override is not None else parts.uboot_data

        logger.info(
            "CV6xx boot file: GSL=%d bytes, DDR tables=%d (size=%d), U-Boot=%d bytes",
            len(parts.gsl_data), parts.table_count, parts.table_size, len(uboot_payload),
        )

        # 1. Send GSL
        if not await self._send_data_to_bootrom(
            transport, parts.gsl_data, GSL_LOAD_ADDR,
            Stage.GSL, on_progress,
        ):
            return RecoveryResult(
                success=False, stages_completed=stages,
                error="Failed to send GSL",
            )
        stages.append(Stage.GSL)

        # 2. Get board ID and build DDR table
        _emit(on_progress, ProgressEvent(
            stage=Stage.BOARD_ID, bytes_sent=0, bytes_total=1,
            message="Querying board ID...",
        ))
        board_id = await self._get_board_id(transport)
        if self._expected_board_id is not None and board_id != self._expected_board_id:
            raise ProtocolError(
                f"Expected board ID {self._expected_board_id}, got {board_id}. DDR not sent"
            )
        logger.info("Board ID: %d, CPU ID: %s", board_id, hex(self._cpu_id or 0))
        _emit(on_progress, ProgressEvent(
            stage=Stage.BOARD_ID, bytes_sent=1, bytes_total=1,
            message=f"Board ID: {board_id}",
        ))

        ddr_table = build_ddr_table(parts, board_id)

        # 3. Send DDR table
        if not await self._send_data_to_bootrom(
            transport, ddr_table, DDR_LOAD_ADDR,
            Stage.DDR_TABLE, on_progress,
        ):
            return RecoveryResult(
                success=False, stages_completed=stages,
                error="Failed to send DDR table",
            )
        stages.append(Stage.DDR_TABLE)

        # 4. Wait for DDR training
        _emit(on_progress, ProgressEvent(
            stage=Stage.DDR_TRAINING, bytes_sent=0, bytes_total=1,
            message="Waiting for DDR training...",
        ))
        # The SPL's own account of the training, kept whole: a marker can be
        # split across two reads.
        spl_text = ""
        start = time.monotonic()
        while True:
            elapsed = time.monotonic() - start
            if elapsed >= self._ddr_training_wait:
                # The usual window is enough unless the SPL has named its table
                # and has neither trained nor refused it yet -- then give it
                # the slack, and stop the moment it answers.
                if self._expected_ddr_mib is not None:
                    pending = not re.search(r"DDR size:\s*0x[\da-fA-F]+MB", spl_text)
                else:
                    pending = SPL_TABLE_HEADER in spl_text and SPL_DDR_TRAINED not in spl_text
                pending = pending and SPL_TABLE_REJECTED not in spl_text
                if not pending or elapsed >= (
                    self._ddr_training_wait + self._ddr_training_timeout
                ):
                    break
            try:
                waiting = await transport.bytes_waiting()
                if waiting > 0:
                    # Read in small chunks to avoid consuming data meant for
                    # the next transfer stage (max 256 bytes per iteration)
                    chunk = await transport.read(min(waiting, 256), timeout=0.05)
                    # Log ASCII output from device during DDR training
                    ascii_str = "".join(
                        chr(b) for b in chunk if 32 <= b <= 126 or b in (10, 13)
                    )
                    spl_text += ascii_str
                    if ascii_str.strip():
                        logger.info("DDR training: %s", ascii_str.strip())
            except TransportTimeout:
                pass
            await asyncio.sleep(0.05)

        # Only on the SPL's word. Silence proves nothing -- not every SPL is
        # known to narrate -- so a training that printed nothing goes on to
        # the U-Boot upload exactly as before.
        if SPL_TABLE_REJECTED in spl_text:
            # Not retryable: the SPL checks the table against the chip's
            # OTP, so the same image is refused the same way after any power
            # cycle.
            svb_type = table_svb_type(parts, board_id)
            if svb_type is None:
                verdict = "this boot image is for another chip or variant."
            else:
                verdict = (
                    f"its chip-SKU check found that the table is for "
                    f"{SVB_TYPE_SKUS[svb_type]}, and this chip's OTP ID is "
                    f"not one of those. The board needs a boot image whose "
                    f"table is for its own SKU and its own memory: the SKU "
                    f"alone does not fix the memory (an 00S has been seen "
                    f"with 128 MB DDR3, not the 00s image's 512 MB), and "
                    f"with -f the file decides, not -c. If no "
                    f"published image fits, a backup of the board's factory "
                    f"boot area (the first 256 KB of a stock flash dump) "
                    f"carries one that does."
                )
            return RecoveryResult(
                success=False, stages_completed=stages, retryable=False,
                error=(
                    "The SPL rejected the DDR table (\"The table is "
                    f"incorrect\"): {verdict} The SPL fell back to the boot "
                    "table in flash and starts the U-Boot there, so it will "
                    "not take an upload."
                ),
            )
        if SPL_TABLE_HEADER in spl_text and SPL_DDR_TRAINED not in spl_text:
            return RecoveryResult(
                success=False, stages_completed=stages,
                error=(
                    "DDR training did not finish: the SPL accepted the DDR "
                    "table and went silent without printing \"DDR size\". "
                    "This table does not train this board's memory; try "
                    "another variant, or the boot table from the board's own "
                    "flash."
                ),
            )

        if self._expected_ddr_mib is not None:
            sizes = re.findall(r"DDR size:\s*0x([\da-fA-F]+)MB", spl_text)
            if len(sizes) != 1 or int(sizes[0], 16) != self._expected_ddr_mib:
                raise ProtocolError(
                    f"GSL did not confirm {self._expected_ddr_mib} MiB. U-Boot not sent"
                )

        _emit(on_progress, ProgressEvent(
            stage=Stage.DDR_TRAINING, bytes_sent=1, bytes_total=1,
            message="DDR training complete",
        ))
        stages.append(Stage.DDR_TRAINING)

        # 5. Send U-Boot (or the override payload, e.g. a flash agent
        #    wrapped via wrap_cv6xx_payload using the composite's header).
        if not await self._send_data_to_bootrom(
            transport, uboot_payload, UBOOT_LOAD_ADDR,
            Stage.UBOOT, on_progress,
        ):
            if self._last_failed_frame == ("data", 1) and self._last_frame_refused:
                # Seen on a Hi3519DV500 kit (DMEBPRO DDR table in flash) given
                # OpenIPC's u-boot-hi3519dv500-dmeb image: GSL, board ID and DDR
                # training all pass, the SPL ACKs the U-Boot HEAD and NAKs data
                # frame 1 -- the image header -- every time; the dmebpro image
                # boots. A NAK only asks for the frame again, so this stays a
                # diagnosis, not proof: the result keeps the session's one
                # retry, and a wrong image is refused the same way again.
                if uboot_override is not None:
                    # Flash-agent upload: the header was copied from the
                    # composite given with -f, so -c cannot change it.
                    advice = (
                        "the header it carries comes from the boot image "
                        "given with -f, which is most likely for another "
                        "board variant of the chip; pass that variant's "
                        "boot image instead"
                    )
                else:
                    advice = (
                        "this boot image is most likely for another board "
                        "variant of the chip; try another one "
                        "(-c <chip>:<variant>)"
                    )
                return RecoveryResult(
                    success=False, stages_completed=stages,
                    error=(
                        "The SPL refused the U-Boot image: it took the "
                        "upload's HEAD frame, then NAKed the first data frame "
                        "(the image header) on every retry. " + advice[0].upper()
                        + advice[1:] + ". The SPL boots from flash instead."
                    ),
                )
            return RecoveryResult(
                success=False, stages_completed=stages,
                error="Failed to send U-Boot",
            )
        stages.append(Stage.UBOOT)

        _emit(on_progress, ProgressEvent(
            stage=Stage.COMPLETE, bytes_sent=1, bytes_total=1,
            message="Recovery complete",
        ))
        stages.append(Stage.COMPLETE)
        return RecoveryResult(success=True, stages_completed=stages)
