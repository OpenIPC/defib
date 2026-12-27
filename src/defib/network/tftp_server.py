"""Async TFTP server for network-based firmware recovery.

Implements RFC 1350 (TFTP) with RFC 2348 (blocksize option) using
asyncio.DatagramProtocol. Serves files for device download and, when the
caller names them, takes uploads.

Typical U-Boot TFTP flow:
1. Device sends RRQ (read request) for a filename
2. Server responds with DATA blocks (512 bytes default, or negotiated)
3. Device ACKs each block
4. Transfer ends when a DATA block < blocksize is sent

An upload (U-Boot ``tftpput``) runs the other way: the device sends a WRQ,
the server answers OACK or ACK 0, then ACKs each DATA block it receives.
Only filenames given in ``uploads`` are accepted, each up to its size cap,
and the data is kept in memory (``TFTPServerProtocol.received``) for the
caller to check and write; nothing is written to disk here.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import struct
import sys
from dataclasses import dataclass, field
from typing import Callable

logger = logging.getLogger(__name__)


class TFTPBindError(Exception):
    """The TFTP server could not take the address it was asked to serve on.

    Raised instead of the bare OSError so the caller can tell the operator
    what to do about it: the kernel's own text ("Address already in use")
    names neither the address nor the fix, and this failure lands in the
    middle of a flash recovery where guessing is expensive.
    """


# TFTP opcodes
OPCODE_RRQ = 1
OPCODE_WRQ = 2
OPCODE_DATA = 3
OPCODE_ACK = 4
OPCODE_ERROR = 5
OPCODE_OACK = 6  # Option Acknowledgment (RFC 2347)

# TFTP error codes
ERR_NOT_DEFINED = 0
ERR_FILE_NOT_FOUND = 1
ERR_ACCESS_VIOLATION = 2
ERR_DISK_FULL = 3
ERR_ILLEGAL_OP = 4
ERR_UNKNOWN_TID = 5
ERR_FILE_EXISTS = 6
ERR_NO_SUCH_USER = 7

DEFAULT_BLOCKSIZE = 512
MAX_BLOCKSIZE = 65464
DEFAULT_PORT = 69
# The server resends its last packet (DATA or OACK) when no ACK comes back
# in time: RFC 1350 leaves that to both ends, and some clients never do
# it. Novatek's mask ROM and Eth loader send each ACK once and then wait
# for good, so one block lost or held on the way (a switch port bridged in
# software was seen holding frames for up to 2 s) hangs the recovery
# unless the server resends it.
RETRANSMIT_TIMEOUT = 1.0
MAX_RETRIES = 10
# Transfers served at once. A recovery runs one or two; RRQs are not
# authenticated, so past this a request (possibly forged) is not answered
MAX_TRANSFERS = 8
# An upload that sends nothing for this long is dropped, so a WRQ that never
# goes on (lost, or sent to hold a slot) does not keep its slot. U-Boot
# resends an unACKed block after 5 s at most, so a live one is never idle
# this long.
UPLOAD_IDLE_TIMEOUT = 15.0


@dataclass
class TFTPTransfer:
    """State for an active TFTP transfer."""
    addr: tuple[str, int]
    data: bytes
    filename: str = ""
    blocksize: int = DEFAULT_BLOCKSIZE
    block_num: int = 0
    complete: bool = False
    retries: int = 0
    last_packet: bytes = b""
    timer: asyncio.TimerHandle | None = None


@dataclass
class TFTPUpload:
    """State for an active upload (WRQ)."""
    addr: tuple[str, int]
    filename: str
    limit: int
    blocksize: int = DEFAULT_BLOCKSIZE
    block_num: int = 0          # last DATA block received and ACKed
    data: bytearray = field(default_factory=bytearray)
    last_ack: bytes = b""
    complete: bool = False
    timer: asyncio.TimerHandle | None = None


@dataclass
class TFTPServerStats:
    """Statistics for a TFTP server session."""
    requests: int = 0
    bytes_sent: int = 0
    transfers_complete: int = 0
    errors: int = 0
    files_complete: list[str] = field(default_factory=list)


class TFTPServerProtocol(asyncio.DatagramProtocol):
    """Async TFTP server protocol.

    Serves files to clients via RRQ. Supports multi-file mode (route by
    requested filename) and single-file mode (serve same data regardless
    of requested filename).
    """

    def __init__(
        self,
        file_data: bytes | None = None,
        filename: str = "firmware.bin",
        on_progress: Callable[[int, int], None] | None = None,
        *,
        files: dict[str, bytes] | None = None,
        done_count: int = 1,
        done_file: str | None = None,
        retransmit_timeout: float = RETRANSMIT_TIMEOUT,
        max_retries: int = MAX_RETRIES,
        uploads: dict[str, int] | None = None,
        on_upload_progress: Callable[[str, int], None] | None = None,
        upload_from: str | None = None,
        download_to: str | None = None,
        upload_idle_timeout: float = UPLOAD_IDLE_TIMEOUT,
    ) -> None:
        self._uploads_allowed = dict(uploads or {})
        self._upload_from = upload_from
        self._download_to = download_to
        self._upload_idle_timeout = upload_idle_timeout
        self._on_upload_progress = on_upload_progress
        self._uploads: dict[tuple[str, int], TFTPUpload] = {}
        self.received: dict[str, bytes] = {}
        self._received_event = asyncio.Event()
        self._retransmit_timeout = retransmit_timeout
        self._max_retries = max_retries
        self._files = files or {}
        self._done_file = done_file
        self._default_data = file_data
        self._filename = filename
        self._on_progress = on_progress
        self._transfers: dict[tuple[str, int], TFTPTransfer] = {}
        self._transport: asyncio.DatagramTransport | None = None
        self.stats = TFTPServerStats()
        self._done_count = done_count
        self._done_event = asyncio.Event()
        self._max_blocksize = MAX_BLOCKSIZE

    def set_max_blocksize(self, blocksize: int) -> None:
        """Cap future RFC2348 negotiations without disturbing active transfers."""
        self._max_blocksize = max(8, min(blocksize, MAX_BLOCKSIZE))

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._transport = transport  # type: ignore[assignment]

    def connection_lost(self, exc: Exception | None) -> None:
        for transfer in self._transfers.values():
            self._cancel_timer(transfer)
        self._transfers.clear()
        for upload in self._uploads.values():
            if upload.timer is not None:
                upload.timer.cancel()
        self._uploads.clear()

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if len(data) < 2:
            return

        opcode = struct.unpack("!H", data[:2])[0]

        if opcode == OPCODE_RRQ:
            self._handle_rrq(data, addr)
        elif opcode == OPCODE_WRQ:
            self._handle_wrq(data, addr)
        elif opcode == OPCODE_DATA:
            self._handle_data(data, addr)
        elif opcode == OPCODE_ACK:
            self._handle_ack(data, addr)
        elif opcode == OPCODE_ERROR:
            self._handle_error(data, addr)
        else:
            self._send_error(addr, ERR_ILLEGAL_OP, "Unsupported operation")

    def _handle_rrq(self, data: bytes, addr: tuple[str, int]) -> None:
        """Handle Read Request."""
        if self._download_to is not None and addr[0] != self._download_to:
            return
        self.stats.requests += 1

        # Parse RRQ: opcode(2) + filename + \0 + mode + \0 [+ options]
        try:
            parts = data[2:].split(b"\x00")
            filename = parts[0].decode("ascii")
            mode = parts[1].decode("ascii").lower() if len(parts) > 1 else "octet"
        except (IndexError, UnicodeDecodeError):
            self._send_error(addr, ERR_NOT_DEFINED, "Malformed RRQ")
            return

        logger.info("TFTP RRQ from %s:%d for '%s' (mode=%s)", addr[0], addr[1], filename, mode)

        if addr not in self._transfers and len(self._transfers) >= MAX_TRANSFERS:
            logger.warning(
                "TFTP RRQ from %s:%d ignored: %d transfers already running",
                addr[0], addr[1], len(self._transfers),
            )
            return

        # Resolve file data: try exact match, then basename, then default
        serve_data = self._resolve_file(filename)
        if serve_data is None:
            self._send_error(addr, ERR_FILE_NOT_FOUND, f"File not found: {filename}")
            return

        # Parse options (RFC 2347)
        blocksize = DEFAULT_BLOCKSIZE
        options = {}
        i = 2
        while i < len(parts) - 1:
            opt_name = parts[i].decode("ascii", errors="replace").lower()
            opt_value = parts[i + 1].decode("ascii", errors="replace")
            options[opt_name] = opt_value
            i += 2

        blksize_negotiated = False
        if "blksize" in options:
            try:
                requested_bs = int(options["blksize"])
                blocksize = max(8, min(requested_bs, self._max_blocksize))
                blksize_negotiated = True
                logger.debug(
                    "TFTP blksize requested=%d negotiated=%d",
                    requested_bs,
                    blocksize,
                )
            except ValueError:
                pass

        transfer = TFTPTransfer(
            addr=addr, data=serve_data, filename=filename, blocksize=blocksize,
        )
        old = self._transfers.get(addr)
        if old is not None:
            self._cancel_timer(old)
        self._transfers[addr] = transfer

        # Send OACK whenever the blksize option was accepted, including an
        # explicit fallback to the RFC1350 default of 512 bytes.
        if blksize_negotiated:
            oack = struct.pack("!H", OPCODE_OACK)
            oack += b"blksize\x00" + str(blocksize).encode() + b"\x00"
            self._send_tracked(transfer, oack)
            logger.debug("Sent OACK with blksize=%d", blocksize)
        else:
            # Send first data block
            self._send_data_block(transfer)

    def _handle_wrq(self, data: bytes, addr: tuple[str, int]) -> None:
        """Handle Write Request: accept it only for a filename we expect."""
        self.stats.requests += 1
        parts = data[2:].split(b"\x00")
        try:
            filename = parts[0].decode("ascii")
        except UnicodeDecodeError:
            self._send_error(addr, ERR_NOT_DEFINED, "Malformed WRQ")
            return

        import posixpath
        name = posixpath.basename(filename)
        limit = self._uploads_allowed.get(name)
        logger.info("TFTP WRQ from %s:%d for '%s'", addr[0], addr[1], filename)
        if self._upload_from is not None and addr[0] != self._upload_from:
            self._send_error(addr, ERR_ACCESS_VIOLATION, "Not accepting uploads from here")
            return
        if limit is None:
            self._send_error(addr, ERR_ACCESS_VIOLATION, f"Not accepting {filename}")
            return
        current = self._uploads.get(addr)
        if current is not None and current.filename == name:
            # A resent or late WRQ of the upload under way: answer as before
            # (only while nothing has arrived), and keep what it has sent.
            if current.block_num == 0:
                self._send(addr, current.last_ack)
            return
        if name in self.received or any(
            u.filename == name and u.addr != addr for u in self._uploads.values()
        ):
            self._send_error(addr, ERR_FILE_EXISTS, f"Already receiving {name}")
            return
        if addr not in self._uploads and len(self._uploads) >= MAX_TRANSFERS:
            return

        options: dict[str, str] = {}
        for i in range(2, len(parts) - 1, 2):
            options[parts[i].decode("ascii", errors="replace").lower()] = (
                parts[i + 1].decode("ascii", errors="replace")
            )

        upload = TFTPUpload(addr=addr, filename=name, limit=limit)
        oack = b""
        if "tsize" in options:
            try:
                tsize = int(options["tsize"])
            except ValueError:
                tsize = -1
            if tsize > limit:
                self._send_error(
                    addr, ERR_DISK_FULL, f"{name}: {tsize} bytes, limit {limit}",
                )
                return
            if tsize >= 0:
                oack += b"tsize\x00" + str(tsize).encode() + b"\x00"
        if "blksize" in options:
            try:
                upload.blocksize = max(8, min(int(options["blksize"]), self._max_blocksize))
                oack += b"blksize\x00" + str(upload.blocksize).encode() + b"\x00"
            except ValueError:
                pass
        if current is not None:
            self._drop_upload(current)
        self._uploads[addr] = upload
        # Block 0 is acknowledged by the OACK, or by a plain ACK 0 when no
        # option was taken.
        if oack:
            upload.last_ack = struct.pack("!H", OPCODE_OACK) + oack
        else:
            upload.last_ack = struct.pack("!HH", OPCODE_ACK, 0)
        self._send(addr, upload.last_ack)
        self._arm_upload_timer(upload)

    def _arm_upload_timer(self, upload: TFTPUpload) -> None:
        if upload.timer is not None:
            upload.timer.cancel()
            upload.timer = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # driven by hand, with no event loop: nothing to time
        upload.timer = loop.call_later(
            self._upload_idle_timeout, self._upload_idle, upload,
        )

    def _upload_idle(self, upload: TFTPUpload) -> None:
        upload.timer = None
        if self._uploads.get(upload.addr) is not upload:
            return
        if not upload.complete:
            logger.warning(
                "TFTP upload of %s from %s:%d idle for %.0f s, dropped",
                upload.filename, upload.addr[0], upload.addr[1],
                self._upload_idle_timeout,
            )
        del self._uploads[upload.addr]

    def _drop_upload(self, upload: TFTPUpload) -> None:
        if upload.timer is not None:
            upload.timer.cancel()
            upload.timer = None
        if self._uploads.get(upload.addr) is upload:
            del self._uploads[upload.addr]

    def _handle_data(self, data: bytes, addr: tuple[str, int]) -> None:
        """Handle a DATA block of an upload."""
        upload = self._uploads.get(addr)
        if upload is None or len(data) < 4:
            if upload is None:
                self._send_error(addr, ERR_UNKNOWN_TID, "No upload in progress")
            return
        block_num = struct.unpack("!H", data[2:4])[0]
        payload = data[4:]
        expected = (upload.block_num + 1) & 0xFFFF
        if upload.complete or block_num != expected:
            # A resend of a block already taken: its ACK was lost, send it
            # again. Anything else is ignored; the client times out and
            # resends what we still need.
            if block_num == upload.block_num & 0xFFFF:
                self._send(addr, upload.last_ack)
            return
        if len(payload) > upload.blocksize:
            self._fail_upload(upload, ERR_ILLEGAL_OP, "Block larger than blksize")
            return
        if len(upload.data) + len(payload) > upload.limit:
            self._fail_upload(
                upload, ERR_DISK_FULL, f"{upload.filename}: over {upload.limit} bytes",
            )
            return
        upload.data += payload
        upload.block_num += 1
        upload.last_ack = struct.pack("!HH", OPCODE_ACK, block_num)
        self._send(addr, upload.last_ack)
        self._arm_upload_timer(upload)
        if self._on_upload_progress:
            self._on_upload_progress(upload.filename, len(upload.data))
        if len(payload) < upload.blocksize:
            # The last block. The upload stays registered, until it goes
            # idle, so that a resend of it (our ACK lost) is ACKed again;
            # nothing more is taken into it.
            upload.complete = True
            self.received[upload.filename] = bytes(upload.data)
            self.stats.transfers_complete += 1
            self.stats.files_complete.append(upload.filename)
            logger.info(
                "Upload of %s from %s:%d complete (%d bytes)",
                upload.filename, addr[0], addr[1], len(upload.data),
            )
            self._received_event.set()

    def _fail_upload(self, upload: TFTPUpload, code: int, msg: str) -> None:
        self._drop_upload(upload)
        logger.warning("TFTP upload of %s refused: %s", upload.filename, msg)
        self._send_error(upload.addr, code, msg)

    def release_upload(self, filename: str) -> None:
        """Let go of a finished upload the caller has stored elsewhere.

        The name stops being accepted too, so it cannot be sent again.
        """
        self.received.pop(filename, None)
        self._uploads_allowed.pop(filename, None)

    async def wait_for_upload(self, filename: str, timeout: float = 300.0) -> bytes | None:
        """Wait until ``filename`` has been uploaded in full; None on timeout."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while filename not in self.received:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return None
            self._received_event.clear()
            try:
                await asyncio.wait_for(self._received_event.wait(), remaining)
            except asyncio.TimeoutError:
                return None
        return self.received[filename]

    def _handle_ack(self, data: bytes, addr: tuple[str, int]) -> None:
        """Handle ACK for a data block."""
        if len(data) < 4:
            return

        block_num = struct.unpack("!H", data[2:4])[0]
        transfer = self._transfers.get(addr)

        if transfer is None:
            return

        if block_num == 0 and transfer.block_num == 0:
            # ACK for OACK — send first data block
            transfer.retries = 0
            self._send_data_block(transfer)
            return

        # Anything else is a duplicate of an ACK already acted on (a held
        # block and its retransmit both arrive): answering it would send
        # every later block twice (RFC 1350's Sorcerer's Apprentice).
        # The wire carries the block number mod 65536; transfer.block_num
        # counts on unwrapped, for the offset and the progress (#203).
        if block_num == transfer.block_num & 0xFFFF:
            transfer.retries = 0
            self._cancel_timer(transfer)

            if self._on_progress:
                sent = min(transfer.block_num * transfer.blocksize, len(transfer.data))
                self._on_progress(sent, len(transfer.data))

            if transfer.complete:
                self.stats.transfers_complete += 1
                self.stats.files_complete.append(transfer.filename)
                self.stats.bytes_sent += len(transfer.data)
                logger.info("Transfer complete to %s:%d (%d bytes)", addr[0], addr[1], len(transfer.data))
                del self._transfers[addr]
                if self._done_file is not None:
                    if transfer.filename == self._done_file:
                        self._done_event.set()
                elif self.stats.transfers_complete >= self._done_count:
                    self._done_event.set()
                return

            # Send next block
            self._send_data_block(transfer)

    def _resolve_file(self, filename: str) -> bytes | None:
        """Look up file data for a requested filename.

        Tries exact match in files dict, then basename-only match,
        then falls back to default data (single-file mode).
        """
        if self._files:
            if filename in self._files:
                return self._files[filename]
            # Try basename (U-Boot may prepend path)
            import posixpath
            basename = posixpath.basename(filename)
            if basename in self._files:
                return self._files[basename]
            # Try case-insensitive
            for key, data in self._files.items():
                if key.lower() == filename.lower() or key.lower() == basename.lower():
                    return data
        # Fallback: default data (single-file / backward-compat mode)
        return self._default_data

    def _handle_error(self, data: bytes, addr: tuple[str, int]) -> None:
        """Handle error from client."""
        self.stats.errors += 1
        if len(data) >= 4:
            error_code = struct.unpack("!H", data[2:4])[0]
            error_msg = data[4:].rstrip(b"\x00").decode("ascii", errors="replace")
            logger.warning("TFTP error from %s:%d: code=%d msg=%s", addr[0], addr[1], error_code, error_msg)

        transfer = self._transfers.pop(addr, None)
        if transfer is not None:
            self._cancel_timer(transfer)
        upload = self._uploads.get(addr)
        if upload is not None:
            self._drop_upload(upload)

    def _send_data_block(self, transfer: TFTPTransfer) -> None:
        """Send the next data block for a transfer."""
        transfer.block_num += 1
        offset = (transfer.block_num - 1) * transfer.blocksize
        block_data = transfer.data[offset:offset + transfer.blocksize]

        packet = struct.pack("!HH", OPCODE_DATA, transfer.block_num & 0xFFFF) + block_data
        self._send_tracked(transfer, packet)

        if len(block_data) < transfer.blocksize:
            transfer.complete = True

    def _send_tracked(self, transfer: TFTPTransfer, packet: bytes) -> None:
        """Send a packet the client must ACK, and resend it until it does."""
        transfer.last_packet = packet
        self._send(transfer.addr, packet)
        self._arm_timer(transfer)

    def _arm_timer(self, transfer: TFTPTransfer) -> None:
        self._cancel_timer(transfer)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # driven by hand, with no event loop: nothing to time
        transfer.timer = loop.call_later(
            self._retransmit_timeout, self._retransmit, transfer,
        )

    @staticmethod
    def _cancel_timer(transfer: TFTPTransfer) -> None:
        if transfer.timer is not None:
            transfer.timer.cancel()
            transfer.timer = None

    def _retransmit(self, transfer: TFTPTransfer) -> None:
        transfer.timer = None
        if self._transfers.get(transfer.addr) is not transfer:
            return
        if transfer.retries >= self._max_retries:
            logger.warning(
                "TFTP %s to %s:%d: no ACK for block %d after %d retransmits, "
                "giving up", transfer.filename, transfer.addr[0],
                transfer.addr[1], transfer.block_num, transfer.retries,
            )
            del self._transfers[transfer.addr]
            self.stats.errors += 1
            return
        transfer.retries += 1
        logger.info(
            "TFTP %s to %s:%d: no ACK for block %d in %.1f s, resending (%d/%d)",
            transfer.filename, transfer.addr[0], transfer.addr[1],
            transfer.block_num, self._retransmit_timeout, transfer.retries,
            self._max_retries,
        )
        self._send(transfer.addr, transfer.last_packet)
        self._arm_timer(transfer)

    def _send_error(self, addr: tuple[str, int], code: int, msg: str) -> None:
        """Send a TFTP error packet."""
        self.stats.errors += 1
        packet = struct.pack("!HH", OPCODE_ERROR, code) + msg.encode("ascii") + b"\x00"
        self._send(addr, packet)

    def _send(self, addr: tuple[str, int], data: bytes) -> None:
        if self._transport:
            self._transport.sendto(data, addr)

    async def wait_for_completion(self, timeout: float = 300.0) -> bool:
        """Wait for at least one transfer to complete."""
        try:
            await asyncio.wait_for(self._done_event.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False


def _find_port_holder_cmd(port: int) -> str:
    """The command that names whatever is holding a UDP port, per platform."""
    if sys.platform == "win32":
        return f"netstat -ano -p UDP | findstr :{port}"
    if sys.platform == "darwin":
        return f"sudo lsof -nP -iUDP:{port}"
    return f"sudo ss -ulpn 'sport = :{port}'"


def _add_address_cmd(bind_addr: str) -> str:
    """The command that puts an address on an interface, per platform."""
    if sys.platform == "win32":
        return (
            f'netsh interface ip add address "<adapter>" {bind_addr} '
            f"255.255.255.0"
        )
    if sys.platform == "darwin":
        return f"sudo ifconfig <nic> alias {bind_addr} 255.255.255.0"
    return f"sudo ip addr add {bind_addr}/24 dev <nic>"


def _list_addresses_cmd() -> str:
    """The command that shows what addresses are actually configured."""
    if sys.platform == "win32":
        return "ipconfig"
    if sys.platform == "darwin":
        return "ifconfig -a"
    return "ip -brief address"


def _privileged_port_advice() -> str:
    """How to get a low port, per platform.

    Windows has no reserved-port rule, so a refusal there is a firewall or
    an ACL rather than a missing privilege, and telling the operator to
    "run as root" would send them the wrong way.
    """
    if sys.platform == "win32":
        return (
            "On Windows this is usually a firewall rule or an address "
            "reservation rather than a privilege -- check Windows Defender "
            "Firewall for a UDP block, and `netsh interface ipv4 show "
            "excludedportrange protocol=udp`."
        )
    if sys.platform == "darwin":
        return "Ports below 1024 need root -- run defib with sudo."
    return (
        "Ports below 1024 need root -- run defib with sudo, or grant the "
        "binary CAP_NET_BIND_SERVICE."
    )


def _bind_error_help(bind_addr: str, port: int, exc: OSError) -> str:
    """Turn a bind failure into something the operator can act on."""
    where = f"{bind_addr}:{port}"
    if exc.errno == errno.EADDRINUSE:
        return (
            f"TFTP server cannot bind {where}: address already in use. "
            f"Something else already holds UDP port {port} -- commonly a "
            f"system tftpd or dnsmasq, or an earlier defib run that has not "
            f"exited. Find it with `{_find_port_holder_cmd(port)}` and stop "
            f"it, or use --tftp-via pod if you have a rack pod."
        )
    if exc.errno == errno.EADDRNOTAVAIL:
        return (
            f"TFTP server cannot bind {where}: no interface has that address. "
            f"The host needs {bind_addr} configured on the NIC the camera is "
            f"plugged into, e.g. `{_add_address_cmd(bind_addr)}` -- check "
            f"`{_list_addresses_cmd()}` to see what is actually set."
        )
    if exc.errno in (errno.EACCES, errno.EPERM):
        return (
            f"TFTP server cannot bind {where}: permission denied. "
            f"{_privileged_port_advice()}"
        )
    return f"TFTP server cannot bind {where}: {exc}"


async def start_tftp_server(
    file_data: bytes | None = None,
    bind_addr: str = "0.0.0.0",
    port: int = DEFAULT_PORT,
    filename: str = "firmware.bin",
    on_progress: Callable[[int, int], None] | None = None,
    *,
    files: dict[str, bytes] | None = None,
    done_count: int = 1,
    done_file: str | None = None,
    uploads: dict[str, int] | None = None,
    on_upload_progress: Callable[[str, int], None] | None = None,
    upload_from: str | None = None,
    download_to: str | None = None,
) -> tuple[asyncio.DatagramTransport, TFTPServerProtocol]:
    """Start an async TFTP server.

    Args:
        file_data: Single firmware data to serve (backward compat).
        bind_addr: Address to bind to.
        port: UDP port (default 69, needs root on Linux).
        filename: Filename to advertise (metadata only).
        on_progress: Callback(bytes_sent, bytes_total) for progress.
        files: Dict mapping filenames to data for multi-file mode.
        done_count: Number of completed transfers before done_event fires.
        done_file: Fire done_event when this file has been sent instead.
        uploads: Filenames accepted by WRQ, each with its size cap in bytes.
        on_upload_progress: Callback(filename, bytes_received) per block.
        upload_from: Take uploads from this IP address only.
        download_to: Serve read requests from this IP address only.

    Returns:
        Tuple of (transport, protocol) for the running server.
    """
    loop = asyncio.get_running_loop()
    protocol = TFTPServerProtocol(
        file_data, filename, on_progress,
        files=files, done_count=done_count, done_file=done_file,
        uploads=uploads, on_upload_progress=on_upload_progress,
        upload_from=upload_from, download_to=download_to,
    )

    try:
        transport, _ = await loop.create_datagram_endpoint(
            lambda: protocol,
            local_addr=(bind_addr, port),
        )
    except OSError as exc:
        raise TFTPBindError(_bind_error_help(bind_addr, port, exc)) from exc

    total = len(file_data) if file_data else sum(len(v) for v in (files or {}).values())
    if files:
        logger.info("TFTP server listening on %s:%d (serving %d files, %d bytes total)",
                     bind_addr, port, len(files), total)
    else:
        logger.info("TFTP server listening on %s:%d (serving %d bytes)", bind_addr, port, total)
    # No isinstance check: before Python 3.12 the selector loop's UDP
    # transport did not derive from asyncio.DatagramTransport (it does now),
    # though it has every method a datagram endpoint needs.
    return transport, protocol
