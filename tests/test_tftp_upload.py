"""TFTP uploads (WRQ): what U-Boot's tftpput sends a flash dump through.

Only filenames the caller lists are taken, each up to its size cap, and the
data stays in memory until the caller has checked it.
"""

import struct

from defib.network.tftp_server import (
    ERR_ACCESS_VIOLATION,
    ERR_DISK_FULL,
    ERR_FILE_EXISTS,
    OPCODE_ACK,
    OPCODE_DATA,
    OPCODE_ERROR,
    OPCODE_OACK,
    OPCODE_WRQ,
    TFTPServerProtocol,
)
from tests.test_network import MockDatagramTransport

ADDR = ("10.0.0.2", 4000)
NAME = "dump.bin"


def _server(limit: int = 4096) -> tuple[TFTPServerProtocol, MockDatagramTransport]:
    protocol = TFTPServerProtocol(uploads={NAME: limit})
    transport = MockDatagramTransport()
    protocol.connection_made(transport)  # type: ignore[arg-type]
    return protocol, transport


def _wrq(name: str = NAME, options: bytes = b"") -> bytes:
    return struct.pack("!H", OPCODE_WRQ) + name.encode() + b"\x00octet\x00" + options


def _data(block: int, payload: bytes) -> bytes:
    return struct.pack("!HH", OPCODE_DATA, block) + payload


def _last(transport: MockDatagramTransport) -> tuple[int, bytes]:
    pkt = transport.sent[-1][0]
    return struct.unpack("!H", pkt[:2])[0], pkt[2:]


def test_upload_without_options_is_acked_from_block_zero() -> None:
    protocol, transport = _server()
    protocol.datagram_received(_wrq(), ADDR)
    assert _last(transport) == (OPCODE_ACK, b"\x00\x00")
    protocol.datagram_received(_data(1, b"a" * 512), ADDR)
    assert _last(transport) == (OPCODE_ACK, b"\x00\x01")
    assert NAME not in protocol.received
    protocol.datagram_received(_data(2, b"b" * 10), ADDR)
    assert _last(transport) == (OPCODE_ACK, b"\x00\x02")
    assert protocol.received[NAME] == b"a" * 512 + b"b" * 10


def test_blksize_and_tsize_are_answered_with_an_oack() -> None:
    protocol, transport = _server()
    protocol.datagram_received(_wrq(options=b"blksize\x001468\x00tsize\x002000\x00"), ADDR)
    opcode, body = _last(transport)
    assert opcode == OPCODE_OACK
    assert b"blksize\x001468\x00" in body and b"tsize\x002000\x00" in body
    protocol.datagram_received(_data(1, b"x" * 1468), ADDR)
    protocol.datagram_received(_data(2, b"y" * 532), ADDR)
    assert len(protocol.received[NAME]) == 2000


def test_a_resent_block_is_acked_again_and_stored_once() -> None:
    protocol, transport = _server()
    protocol.datagram_received(_wrq(), ADDR)
    protocol.datagram_received(_data(1, b"a" * 512), ADDR)
    protocol.datagram_received(_data(1, b"a" * 512), ADDR)  # our ACK was lost
    assert _last(transport) == (OPCODE_ACK, b"\x00\x01")
    protocol.datagram_received(_data(2, b""), ADDR)
    assert protocol.received[NAME] == b"a" * 512
    # And a resend of the last block after completion is still answered.
    protocol.datagram_received(_data(2, b""), ADDR)
    assert _last(transport) == (OPCODE_ACK, b"\x00\x02")


def test_a_block_from_the_future_is_ignored() -> None:
    protocol, transport = _server()
    protocol.datagram_received(_wrq(), ADDR)
    sent = len(transport.sent)
    protocol.datagram_received(_data(3, b"z" * 512), ADDR)
    assert len(transport.sent) == sent


def test_unlisted_names_are_refused() -> None:
    protocol, transport = _server()
    protocol.datagram_received(_wrq("../etc/passwd"), ADDR)
    assert _last(transport)[0] == OPCODE_ERROR
    protocol.datagram_received(_wrq("other.bin"), ADDR)
    opcode, body = _last(transport)
    assert opcode == OPCODE_ERROR
    assert struct.unpack("!H", body[:2])[0] == ERR_ACCESS_VIOLATION
    assert protocol.received == {}


def test_size_cap_holds_with_and_without_tsize() -> None:
    protocol, transport = _server(limit=600)
    protocol.datagram_received(_wrq(options=b"tsize\x00700\x00"), ADDR)
    opcode, body = _last(transport)
    assert (opcode, struct.unpack("!H", body[:2])[0]) == (OPCODE_ERROR, ERR_DISK_FULL)

    protocol.datagram_received(_wrq(), ADDR)
    protocol.datagram_received(_data(1, b"a" * 512), ADDR)
    protocol.datagram_received(_data(2, b"b" * 200), ADDR)
    opcode, body = _last(transport)
    assert (opcode, struct.unpack("!H", body[:2])[0]) == (OPCODE_ERROR, ERR_DISK_FULL)
    assert protocol.received == {}


def test_a_second_upload_of_the_same_name_is_refused() -> None:
    protocol, transport = _server()
    protocol.datagram_received(_wrq(), ADDR)
    protocol.datagram_received(_data(1, b"done"), ADDR)
    protocol.datagram_received(_wrq(), ("10.0.0.3", 4001))
    opcode, body = _last(transport)
    assert (opcode, struct.unpack("!H", body[:2])[0]) == (OPCODE_ERROR, ERR_FILE_EXISTS)
    assert protocol.received[NAME] == b"done"


def test_no_uploads_unless_asked() -> None:
    protocol = TFTPServerProtocol(b"served")
    transport = MockDatagramTransport()
    protocol.connection_made(transport)  # type: ignore[arg-type]
    protocol.datagram_received(_wrq(), ADDR)
    assert _last(transport)[0] == OPCODE_ERROR


async def test_wait_for_upload_returns_the_data_or_none() -> None:
    protocol, _ = _server()
    assert await protocol.wait_for_upload(NAME, timeout=0.05) is None
    protocol.datagram_received(_wrq(), ADDR)
    protocol.datagram_received(_data(1, b"payload"), ADDR)
    assert await protocol.wait_for_upload(NAME, timeout=0.05) == b"payload"
