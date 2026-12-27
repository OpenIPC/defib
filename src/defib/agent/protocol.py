"""Host-side protocol for communicating with the flash agent.

Packet format:
  [COBS-encoded payload] [0x00]

Payload before COBS encoding:
  [cmd: 1 byte] [data: N bytes] [crc32: 4 bytes LE]

Commands (host → device):
  0x01  INFO     — Request device info
  0x02  READ     — Read flash: addr(4B LE) + size(4B LE)
  0x03  WRITE    — Write flash: addr(4B LE) + data
  0x04  ERASE    — Erase sectors: addr(4B LE) + size(4B LE)
  0x05  CRC32    — CRC32 of flash region: addr(4B LE) + size(4B LE)
  0x06  REBOOT   — Reset device
  0x07  SELFUPDATE — Update agent: addr(4B LE) + size(4B LE) + crc32(4B LE)
  0x08  SET_BAUD   — Change baud rate: baud(4B LE)
  0x09  SCAN       — Scan flash health
  0x0D  MEMBW      — DDR bandwidth test (ARMv7 only): size(4B) + iters(4B) + addr(4B)
  0x0E  NAND       — SPI NAND study op: subop(1B) + args (see defib.agent.nand)

Responses (device → host):
  0x81  INFO_RSP — chip_id(4B) + flash_size(4B) + ram_base(4B) + sector_size(4B) + version(4B) + caps(4B)
  0x82  DATA     — seq(2B LE) + data(up to 1024B)
  0x83  ACK      — status(1B): 0=OK, 1=CRC error, 2=flash error
  0x84  CRC32_RSP— crc32(4B LE)
  0x85  READY    — Agent is running and ready
  0x86  SCAN_RSP — scan results
  0x87  MEMBW_RSP— base(4B) + size(4B) + iters(4B) + timer_hz(4B)
                 + memset_ticks(4B) + read_ticks(4B) + memcpy_ticks(4B)
                 + cpu_arch(4B)
  0x88  NAND_RSP — subop(1B) + status(1B) + payload
"""

from __future__ import annotations

import struct
import zlib
from weakref import WeakKeyDictionary

from defib.agent import cobs
from defib.transport.base import Transport, TransportTimeout

# Commands
CMD_INFO = 0x01
CMD_READ = 0x02
CMD_WRITE = 0x03
CMD_ERASE = 0x04
CMD_CRC32 = 0x05
CMD_REBOOT = 0x06
CMD_SELFUPDATE = 0x07
CMD_SET_BAUD = 0x08
CMD_SCAN = 0x09
CMD_FLASH_PROGRAM = 0x0A
CMD_FLASH_STREAM = 0x0B
CMD_MARK_BAD = 0x0C  # NAND only: synthesize a bad-block marker (OOB[0] = 0x00)
CMD_MEMBW = 0x0D  # DDR bandwidth test (ARMv7 only)
CMD_NAND = 0x0E  # SPI NAND study ops (FMC100 only), see defib.agent.nand

# Responses
RSP_INFO = 0x81
RSP_DATA = 0x82
RSP_ACK = 0x83
RSP_CRC32 = 0x84
RSP_READY = 0x85
RSP_SCAN = 0x86
RSP_MEMBW = 0x87
RSP_NAND = 0x88

# ACK status (must match agent/protocol.h)
ACK_OK = 0x00
ACK_CRC_ERROR = 0x01
ACK_FLASH_ERROR = 0x02

FRAME_DELIMITER = 0x00
MAX_PACKET_SIZE = 1100  # Max COBS-encoded packet size


def build_packet(cmd: int, data: bytes = b"") -> bytes:
    """Build a COBS-framed packet with CRC32."""
    raw = bytes([cmd]) + data
    crc = struct.pack("<I", zlib.crc32(raw) & 0xFFFFFFFF)
    encoded = cobs.encode(raw + crc)
    return encoded + b"\x00"


def parse_packet(raw: bytes) -> tuple[int, bytes]:
    """Parse a COBS-encoded packet. Returns (cmd, data)."""
    decoded = cobs.decode(raw)
    if len(decoded) < 5:
        raise ValueError("Packet too short")
    payload = decoded[:-4]
    expected_crc = struct.unpack("<I", decoded[-4:])[0]
    actual_crc = zlib.crc32(payload) & 0xFFFFFFFF
    if actual_crc != expected_crc:
        raise ValueError(f"CRC mismatch: {actual_crc:#x} != {expected_crc:#x}")
    return payload[0], payload[1:]


async def send_packet(transport: Transport, cmd: int, data: bytes = b"") -> None:
    """Send a COBS-framed packet to the device."""
    packet = build_packet(cmd, data)
    port = getattr(transport, '_port', None)
    if port is not None:
        port.write(packet)
    else:
        await transport.write(packet)


# Keyed by the port itself, weakly: an id() is reused once its object is
# freed, and a new port would then start with a closed one's bytes.
_port_buffers: WeakKeyDictionary[object, bytearray] = WeakKeyDictionary()


def _get_port_buf(port: object) -> bytearray:
    return _port_buffers.setdefault(port, bytearray())


def _recv_packet_sync(port: object, timeout: float) -> tuple[int, bytes]:
    """Synchronous recv using pyserial directly.

    Uses a per-port buffer for bytes read past the current packet's
    delimiter. Only stores complete unprocessed bytes — never partial
    COBS frame data (which caused corruption in previous versions).
    """
    import time
    portbuf = _get_port_buf(port)
    frame = bytearray()
    deadline = time.monotonic() + timeout

    # NOTE: do NOT mutate ``port.timeout`` inside this loop.  On
    # pyserial 3.5's RFC 2217 backend, the timeout setter invokes
    # ``_reconfigure_port`` which re-sends every port parameter
    # (baud, parity, stop bits, data bits, control, flow control) as
    # a TELNET sub-negotiation — that's multiple network round-trips
    # per call and dominates throughput on Vectis/ser2net bridges.
    # We rely on the small fixed timeout (e.g. 10 ms) the transport
    # set once at open, and enforce the overall ``timeout`` here
    # against the deadline instead.

    while time.monotonic() < deadline:
        # Get next chunk of data: from portbuf first, then from port
        if portbuf:
            data = bytes(portbuf)
            portbuf.clear()
        else:
            waiting = port.in_waiting  # type: ignore[attr-defined]
            if waiting > 0:
                data = port.read(waiting)  # type: ignore[attr-defined]
            elif getattr(port, "timeout", None) is None:
                # A blocking port (SerialTransport opens with timeout=None):
                # read(1) would wait for a byte forever, so a silent agent
                # — wrong baud, crashed — would hang every caller past its
                # timeout.  Poll instead.
                time.sleep(0.002)
                continue
            else:
                # port.read() blocks up to the port's pre-set timeout
                # (Rfc2217Transport._PYSERIAL_READ_QUANTUM = 10 ms).
                # When no byte arrives within that quantum it returns
                # b"" and we loop to recheck the overall deadline.
                data = port.read(1)  # type: ignore[attr-defined]

        if not data:
            continue

        for i, byte in enumerate(data):
            if byte == 0x00:
                if frame:
                    try:
                        result = parse_packet(bytes(frame))
                        # Stash ONLY bytes after this delimiter
                        # (complete unprocessed data for next call)
                        remaining_bytes = data[i + 1:]
                        if remaining_bytes:
                            portbuf.extend(remaining_bytes)
                        frame.clear()
                        return result
                    except ValueError:
                        pass
                    frame.clear()
            else:
                frame.append(byte)
                if len(frame) > MAX_PACKET_SIZE:
                    frame.clear()

    raise TransportTimeout(f"No packet received within {timeout}s")


# Per-transport leftover buffer for the async recv_packet path.  Holds
# bytes that arrived in the same chunk as a parsed packet's delimiter
# but after the delimiter — they belong to the NEXT packet and must
# survive across calls. Kept here to avoid coupling Transport to the
# parser, and keyed weakly like _port_buffers.
_async_leftover: WeakKeyDictionary[Transport, bytearray] = WeakKeyDictionary()


def _async_leftover_buf(transport: Transport) -> bytearray:
    return _async_leftover.setdefault(transport, bytearray())


async def recv_packet(transport: Transport, timeout: float = 5.0) -> tuple[int, bytes]:
    """Receive and parse a COBS-framed packet from the device."""
    import time

    port = getattr(transport, '_port', None)
    if port is not None:
        return _recv_packet_sync(port, timeout)

    # Async transport: walk the leftover buffer first, then read more from
    # the transport. Without preserving post-delimiter bytes across calls
    # multi-packet responses (e.g. RSP_DATA+RSP_ACK arriving in the same
    # TCP chunk) silently lose every packet after the first.
    leftover = _async_leftover_buf(transport)
    frame = bytearray()
    deadline = time.monotonic() + timeout

    def _consume(data: bytes) -> tuple[int, bytes] | None:
        """Walk bytes accumulating into `frame`; return (cmd, payload) and
        stash anything after the delimiter into `leftover` for next call."""
        for i, byte in enumerate(data):
            if byte == 0x00:
                if frame:
                    try:
                        result = parse_packet(bytes(frame))
                        # Save bytes after the delimiter for the next caller.
                        if i + 1 < len(data):
                            leftover[:0] = data[i + 1:]
                        return result
                    except ValueError:
                        pass
                    frame.clear()
            else:
                frame.append(byte)
                if len(frame) > MAX_PACKET_SIZE:
                    frame.clear()
        return None

    # Drain leftover first.
    if leftover:
        chunk = bytes(leftover)
        leftover.clear()
        got = _consume(chunk)
        if got is not None:
            return got

    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            data = await transport.read(256, timeout=min(remaining, 1.0))
            got = _consume(data)
            if got is not None:
                return got
        except TransportTimeout:
            continue

    raise TransportTimeout(f"No packet received within {timeout}s")


async def recv_response(transport: Transport, timeout: float = 5.0) -> tuple[int, bytes]:
    """Receive a response packet, skipping stale READY packets.

    READY is skipped, but it never extends the wait. The agent sends READY
    only from its idle loop (agent/main.c, every ~2 s with no command in
    hand), so one that arrives after a command was sent means the agent is
    idle: it never got the command. Resetting the deadline on each READY
    turned a lost command into a wait that could not end (an `agent flash`
    sat 12 minutes on hi3536dv100 with nothing written).
    """
    import time
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        cmd, data = await recv_packet(transport, remaining)
        if cmd != RSP_READY:
            return cmd, data
    raise TransportTimeout(f"No response within {timeout}s")


async def wait_for_ready(transport: Transport, timeout: float = 10.0) -> bool:
    """Wait for the agent to send its READY packet after boot."""
    import asyncio
    import time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            cmd, data = await recv_packet(transport, remaining)
            if cmd == RSP_READY:
                await asyncio.sleep(0.1)
                try:
                    w = await transport.bytes_waiting()
                    if w > 0:
                        await transport.read(w, timeout=0.1)
                except Exception:
                    pass
                return True
        except (TransportTimeout, ValueError):
            continue
    return False
