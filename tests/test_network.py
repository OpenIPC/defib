"""Tests for network recovery components."""

import struct


from defib.network.tftp_server import (
    TFTPServerProtocol,
    OPCODE_RRQ,
    OPCODE_ACK,
    OPCODE_DATA,
    OPCODE_ERROR,
    DEFAULT_BLOCKSIZE,
)
from defib.network.ip_manager import _netmask_to_prefix, list_interfaces
from defib.network.discovery import DiscoveredDevice


class TestTFTPServerProtocol:
    def test_create_protocol(self):
        protocol = TFTPServerProtocol(b"\x00" * 1024)
        assert protocol.stats.requests == 0

    def test_handle_rrq(self):
        """RRQ should start a transfer."""
        protocol = TFTPServerProtocol(b"hello world")
        transport = MockDatagramTransport()
        protocol.connection_made(transport)

        # Build an RRQ packet: opcode(2) + filename + \0 + mode + \0
        rrq = struct.pack("!H", OPCODE_RRQ) + b"firmware.bin\x00octet\x00"
        addr = ("192.168.1.100", 12345)
        protocol.datagram_received(rrq, addr)

        assert protocol.stats.requests == 1
        assert len(transport.sent) == 1
        # First response should be DATA block 1
        data = transport.sent[0][0]
        opcode = struct.unpack("!H", data[:2])[0]
        assert opcode == OPCODE_DATA

    def test_rrq_limited_to_board(self):
        protocol = TFTPServerProtocol(files={"ram.itb": b"private"}, download_to="192.0.2.2")
        transport = MockDatagramTransport()
        protocol.connection_made(transport)
        rrq = struct.pack("!H", OPCODE_RRQ) + b"ram.itb\x00octet\x00"
        protocol.datagram_received(rrq, ("192.0.2.3", 12345))
        assert not transport.sent and not protocol.stats.requests
        protocol.datagram_received(rrq, ("192.0.2.2", 12345))
        assert len(transport.sent) == 1 and transport.sent[0][0][4:] == b"private"

    def test_full_transfer_small_file(self):
        """Complete transfer of a small file (< 512 bytes)."""
        file_data = b"Hello, TFTP!" * 10  # 120 bytes
        protocol = TFTPServerProtocol(file_data)
        transport = MockDatagramTransport()
        protocol.connection_made(transport)
        addr = ("192.168.1.100", 54321)

        # RRQ
        rrq = struct.pack("!H", OPCODE_RRQ) + b"test.bin\x00octet\x00"
        protocol.datagram_received(rrq, addr)

        # Should get DATA block 1 with all file data (< 512 bytes = last block)
        assert len(transport.sent) == 1
        data_pkt = transport.sent[0][0]
        opcode = struct.unpack("!H", data_pkt[:2])[0]
        block = struct.unpack("!H", data_pkt[2:4])[0]
        payload = data_pkt[4:]

        assert opcode == OPCODE_DATA
        assert block == 1
        assert payload == file_data

        # ACK block 1
        ack = struct.pack("!HH", OPCODE_ACK, 1)
        protocol.datagram_received(ack, addr)

        assert protocol.stats.transfers_complete == 1
        assert protocol.stats.bytes_sent == len(file_data)

    def test_multi_block_transfer(self):
        """Transfer of a file that spans multiple blocks."""
        file_data = bytes(range(256)) * 5  # 1280 bytes = 3 blocks at 512
        protocol = TFTPServerProtocol(file_data)
        transport = MockDatagramTransport()
        protocol.connection_made(transport)
        addr = ("10.0.0.1", 9999)

        # RRQ
        rrq = struct.pack("!H", OPCODE_RRQ) + b"fw.bin\x00octet\x00"
        protocol.datagram_received(rrq, addr)

        # Block 1 (512 bytes)
        assert len(transport.sent) == 1
        pkt = transport.sent[0][0]
        assert struct.unpack("!H", pkt[2:4])[0] == 1
        assert len(pkt[4:]) == DEFAULT_BLOCKSIZE

        # ACK 1 → get block 2
        protocol.datagram_received(struct.pack("!HH", OPCODE_ACK, 1), addr)
        assert len(transport.sent) == 2
        pkt2 = transport.sent[1][0]
        assert struct.unpack("!H", pkt2[2:4])[0] == 2
        assert len(pkt2[4:]) == DEFAULT_BLOCKSIZE

        # ACK 2 → get block 3 (256 bytes, last block)
        protocol.datagram_received(struct.pack("!HH", OPCODE_ACK, 2), addr)
        assert len(transport.sent) == 3
        pkt3 = transport.sent[2][0]
        assert struct.unpack("!H", pkt3[2:4])[0] == 3
        assert len(pkt3[4:]) == 256  # < 512, last block

        # ACK 3 → transfer complete
        protocol.datagram_received(struct.pack("!HH", OPCODE_ACK, 3), addr)
        assert protocol.stats.transfers_complete == 1

    def test_blocksize_option(self):
        """RRQ with blksize option should negotiate larger blocks."""
        file_data = b"\x00" * 2048
        protocol = TFTPServerProtocol(file_data)
        transport = MockDatagramTransport()
        protocol.connection_made(transport)
        addr = ("10.0.0.1", 1234)

        # RRQ with blksize option
        rrq = struct.pack("!H", OPCODE_RRQ)
        rrq += b"fw.bin\x00octet\x00blksize\x001024\x00"
        protocol.datagram_received(rrq, addr)

        # Should get OACK first
        assert len(transport.sent) == 1
        oack = transport.sent[0][0]
        assert struct.unpack("!H", oack[:2])[0] == 6  # OACK opcode
        assert b"blksize" in oack
        assert b"1024" in oack

        # ACK 0 (OACK acknowledgment) → get DATA block 1
        protocol.datagram_received(struct.pack("!HH", OPCODE_ACK, 0), addr)
        assert len(transport.sent) == 2
        pkt = transport.sent[1][0]
        assert len(pkt[4:]) == 1024  # Negotiated blocksize

    def test_blocksize_cap_is_explicitly_negotiated(self):
        """A runtime cap should OACK the smaller block size requested by policy."""
        file_data = b"\x00" * 2048
        protocol = TFTPServerProtocol(file_data)
        protocol.set_max_blocksize(DEFAULT_BLOCKSIZE)
        transport = MockDatagramTransport()
        protocol.connection_made(transport)
        addr = ("10.0.0.1", 1234)

        rrq = struct.pack("!H", OPCODE_RRQ)
        rrq += b"fw.bin\x00octet\x00blksize\x001468\x00"
        protocol.datagram_received(rrq, addr)

        oack = transport.sent[0][0]
        assert struct.unpack("!H", oack[:2])[0] == 6
        assert b"blksize\x00512\x00" in oack

        protocol.datagram_received(struct.pack("!HH", OPCODE_ACK, 0), addr)
        data = transport.sent[1][0]
        assert len(data[4:]) == DEFAULT_BLOCKSIZE

    def test_error_response(self):
        """Client error should be handled gracefully."""
        protocol = TFTPServerProtocol(b"data")
        transport = MockDatagramTransport()
        protocol.connection_made(transport)
        addr = ("10.0.0.1", 5555)

        # Start a transfer
        rrq = struct.pack("!H", OPCODE_RRQ) + b"fw.bin\x00octet\x00"
        protocol.datagram_received(rrq, addr)

        # Client sends error
        err = struct.pack("!HH", OPCODE_ERROR, 0) + b"abort\x00"
        protocol.datagram_received(err, addr)
        assert protocol.stats.errors == 1

    def test_multi_file_by_name(self):
        """Multi-file mode serves different data based on requested filename."""
        files = {
            "uImage": b"KERNEL" * 100,
            "rootfs.squashfs": b"ROOTFS" * 200,
        }
        protocol = TFTPServerProtocol(files=files)
        transport = MockDatagramTransport()
        protocol.connection_made(transport)

        # Request uImage
        addr1 = ("10.0.0.1", 1111)
        rrq1 = struct.pack("!H", OPCODE_RRQ) + b"uImage\x00octet\x00"
        protocol.datagram_received(rrq1, addr1)
        pkt1 = transport.sent[0][0]
        assert pkt1[4:4+6] == b"KERNEL"

        # Request rootfs from different client
        addr2 = ("10.0.0.1", 2222)
        rrq2 = struct.pack("!H", OPCODE_RRQ) + b"rootfs.squashfs\x00octet\x00"
        protocol.datagram_received(rrq2, addr2)
        pkt2 = transport.sent[1][0]
        assert pkt2[4:4+6] == b"ROOTFS"

    def test_multi_file_not_found(self):
        """Multi-file mode with no default returns FILE_NOT_FOUND for unknown names."""
        files = {"kernel.bin": b"data"}
        protocol = TFTPServerProtocol(files=files)
        transport = MockDatagramTransport()
        protocol.connection_made(transport)

        addr = ("10.0.0.1", 3333)
        rrq = struct.pack("!H", OPCODE_RRQ) + b"unknown.bin\x00octet\x00"
        protocol.datagram_received(rrq, addr)
        pkt = transport.sent[0][0]
        opcode = struct.unpack("!H", pkt[:2])[0]
        assert opcode == OPCODE_ERROR

    def test_multi_file_with_default_fallback(self):
        """Multi-file mode with default data falls back for unknown filenames."""
        files = {"kernel.bin": b"KERNEL"}
        protocol = TFTPServerProtocol(file_data=b"DEFAULT", files=files)
        transport = MockDatagramTransport()
        protocol.connection_made(transport)

        addr = ("10.0.0.1", 4444)
        rrq = struct.pack("!H", OPCODE_RRQ) + b"anything.bin\x00octet\x00"
        protocol.datagram_received(rrq, addr)
        pkt = transport.sent[0][0]
        assert pkt[4:4+7] == b"DEFAULT"

    def test_done_count(self):
        """done_event fires only after done_count transfers complete."""
        files = {"a.bin": b"A" * 100, "b.bin": b"B" * 100}
        protocol = TFTPServerProtocol(files=files, done_count=2)
        transport = MockDatagramTransport()
        protocol.connection_made(transport)

        # Complete first transfer
        addr1 = ("10.0.0.1", 1111)
        rrq1 = struct.pack("!H", OPCODE_RRQ) + b"a.bin\x00octet\x00"
        protocol.datagram_received(rrq1, addr1)
        protocol.datagram_received(struct.pack("!HH", OPCODE_ACK, 1), addr1)
        assert protocol.stats.transfers_complete == 1
        assert not protocol._done_event.is_set()

        # Complete second transfer
        addr2 = ("10.0.0.1", 2222)
        rrq2 = struct.pack("!H", OPCODE_RRQ) + b"b.bin\x00octet\x00"
        protocol.datagram_received(rrq2, addr2)
        protocol.datagram_received(struct.pack("!HH", OPCODE_ACK, 1), addr2)
        assert protocol.stats.transfers_complete == 2
        assert protocol._done_event.is_set()

    def test_progress_callback(self):
        """Progress callback should be called during transfer."""
        progress_calls: list[tuple[int, int]] = []
        file_data = b"\x00" * 1024  # 2 blocks

        protocol = TFTPServerProtocol(
            file_data,
            on_progress=lambda sent, total: progress_calls.append((sent, total)),
        )
        transport = MockDatagramTransport()
        protocol.connection_made(transport)
        addr = ("10.0.0.1", 8888)

        rrq = struct.pack("!H", OPCODE_RRQ) + b"fw.bin\x00octet\x00"
        protocol.datagram_received(rrq, addr)

        # ACK block 1
        protocol.datagram_received(struct.pack("!HH", OPCODE_ACK, 1), addr)
        assert len(progress_calls) >= 1


class TestIPManager:
    def test_netmask_to_prefix_24(self):
        assert _netmask_to_prefix("255.255.255.0") == 24

    def test_netmask_to_prefix_16(self):
        assert _netmask_to_prefix("255.255.0.0") == 16

    def test_netmask_to_prefix_32(self):
        assert _netmask_to_prefix("255.255.255.255") == 32

    def test_netmask_to_prefix_invalid(self):
        assert _netmask_to_prefix("invalid") == 24

    def test_list_interfaces(self):
        interfaces = list_interfaces()
        assert isinstance(interfaces, list)
        # Should return at least one interface on any system
        assert len(interfaces) >= 1


class TestDiscovery:
    def test_discovered_device(self):
        device = DiscoveredDevice(ip="192.168.1.100", mac="aa:bb:cc:dd:ee:ff")
        assert device.ip == "192.168.1.100"
        assert device.mac == "aa:bb:cc:dd:ee:ff"


class TestNetworkCLI:
    @staticmethod
    def _strip_ansi(text: str) -> str:
        import re
        return re.sub(r"\x1b\[[0-9;]*m", "", text)

    def test_network_help(self):
        from typer.testing import CliRunner
        from defib.cli.app import app as cli_app
        runner = CliRunner()
        result = runner.invoke(cli_app, ["network", "--help"])
        assert result.exit_code == 0
        output = self._strip_ansi(result.stdout)
        assert "--file" in output
        assert "--nic" in output
        assert "--tftp-port" in output

    def test_list_interfaces_cmd(self):
        import json
        from typer.testing import CliRunner
        from defib.cli.app import app as cli_app
        runner = CliRunner()
        result = runner.invoke(cli_app, ["list-interfaces", "--output", "json"])
        assert result.exit_code == 0
        data = json.loads(result.stdout)
        assert "interfaces" in data

    def test_network_missing_file(self):
        from typer.testing import CliRunner
        from defib.cli.app import app as cli_app
        runner = CliRunner()
        result = runner.invoke(cli_app, [
            "network", "-f", "/tmp/nonexistent_defib_file.bin", "--skip-ip"
        ])
        assert result.exit_code != 0


# --- Test helpers ---

class MockDatagramTransport:
    """Mock asyncio.DatagramTransport for TFTP protocol testing."""

    def __init__(self) -> None:
        self.sent: list[tuple[bytes, tuple[str, int]]] = []
        self.closed = False

    def sendto(self, data: bytes, addr: tuple[str, int] | None = None) -> None:
        if addr:
            self.sent.append((data, addr))

    def close(self) -> None:
        self.closed = True

    def get_extra_info(self, name: str, default: object = None) -> object:
        return default
