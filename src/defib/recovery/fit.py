"""Start a RAM FIT after a regular recovery session uploads OpenIPC U-Boot."""

from __future__ import annotations

import asyncio
import struct
from collections.abc import Callable
from ipaddress import IPv4Address
from pathlib import Path

from defib.network.tftp_server import start_tftp_server
from defib.protocol.base import ProtocolError
from defib.recovery.ymodem import YModemSender
from defib.transport.base import Transport, TransportTimeout

PROMPT = b"OpenIPC # "


def read_fit(path: Path) -> bytes:
    """Check the header of a self-contained FIT before opening a port."""
    fit = path.read_bytes()
    if fit[:8] != struct.pack(">II", 0xD00DFEED, len(fit)):
        raise ProtocolError("Invalid FIT header or size")
    return fit


def tftp_addresses(host: str, device: str) -> tuple[IPv4Address, IPv4Address] | None:
    if not host and not device:
        return None
    if not host or not device:
        raise ValueError("TFTP needs both host and device IPv4 addresses")
    pair = IPv4Address(host), IPv4Address(device)
    if pair[0] == pair[1] or any(ip.is_unspecified or ip.is_multicast or ip.is_reserved for ip in pair):
        raise ValueError("TFTP needs distinct unicast IPv4 addresses")
    return pair


async def _until(
    link: Transport, marker: bytes, timeout: float, *, bytewise: bool = False,
    stop_on: tuple[bytes, ...] = (), after: bytes = b"",
) -> bytes:
    data = bytearray()
    try:
        async with asyncio.timeout(timeout):
            while True:
                try:
                    chunk = await link.read(1 if bytewise else 1024, timeout=1.0)
                except TransportTimeout:
                    continue
                if not chunk:
                    raise ProtocolError("UART closed")
                data.extend(chunk)
                if after:
                    pos = data.find(after)
                    if pos < 0:
                        del data[:-len(after)]
                        continue
                    del data[:pos + len(after)]
                    after = b""
                if any(text in data for text in stop_on):
                    raise ProtocolError(f"Boot stopped. Last output: {data[-400:]!r}")
                if marker in data:
                    return bytes(data)
                if len(data) > 262144:
                    raise ProtocolError(f"Unexpected UART output waiting for {marker!r}")
    except TimeoutError as exc:
        raise ProtocolError(f"No {marker!r} in {timeout}s. Last output: {data[-240:]!r}") from exc


async def _command(link: Transport, text: str, timeout: float = 10) -> bytes:
    line = text.encode("ascii") + b"\r"
    await link.write(line)
    return await _until(link, PROMPT, timeout, after=line)


async def _prepare_dv500_fit(link: Transport) -> None:
    """Keep the one-shot initramfs settings out of install and plain burn."""
    settings = {
        "autostart": "no",
        "verify": "yes",
        "bootm_size": "0x08000000",
    }
    # Earlier RAM loaders already supply rdinit and their board's memory
    # split. Never interpolate a command line read from flash into a command.
    current = await _command(link, "printenv bootargs")
    args = next((line.removeprefix(b"bootargs=").split() for line in current.splitlines()
                 if line.startswith(b"bootargs=")), [])
    if b"rdinit=/init" not in args or any(arg.startswith((b"root=", b"ubi.mtd=")) for arg in args):
        settings["bootargs"] = "console=ttyAMA0,115200 clk_ignore_unused rdinit=/init panic=0"

    for key, value in settings.items():
        await _command(link, f"setenv {key} {value}")
    reply = await _command(link, "printenv " + " ".join(settings))
    for key, value in settings.items():
        if f"{key}={value}".encode() not in reply.splitlines():
            raise ProtocolError(f"U-Boot did not apply {key} for the RAM FIT")


async def boot_fit(
    link: Transport,
    fit: bytes,
    address: int,
    *,
    ready: bytes = b"Booting Linux",
    stop: tuple[bytes, ...] = (),
    network: tuple[IPv4Address, IPv4Address] | None = None,
    log: Callable[[str], None] = print,
    banner: bytes = b"",
    dv500: bool = False,
) -> bytes:
    """Continue an uploaded OpenIPC U-Boot on the same transport."""
    # Use a fixed remote name. Never insert a host path into a U-Boot command.
    filename = "ram.itb"
    if PROMPT not in banner:
        # --break may have read only the beginning of the prompt.
        partial = banner.rsplit(b"\n", 1)[-1]
        await _until(link, PROMPT.removeprefix(partial), 30)
    # Pending Ctrl-C replies can arrive after the first prompt.
    await link.drain_until_silent(quiet_period=0.1, max_wait=1.0)

    if dv500:
        await _prepare_dv500_fit(link)

    def progress(sent: int, total: int) -> None:
        if sent == total or sent % (1024 * 1024) == 0:
            log(f"FIT {sent}/{total} bytes")

    if network is None:
        log("Sending the RAM FIT over YMODEM")
        await link.write(f"loady {address:x}\r".encode("ascii"))
        # Leave the initial YMODEM 'C' for the sender.
        await _until(link, b"Ready for binary (ymodem)", 10, bytewise=True)
        await _until(link, b"\n", 5, bytewise=True)
        await YModemSender(link).send(fit, filename=filename, on_progress=progress)
        reply = await _until(link, PROMPT, 20)
        expected = f"= {len(fit)} Bytes".encode("ascii")
    else:
        host, board = network
        log(f"Serving {filename} on {host}:1069 for {board}")
        server, _ = await start_tftp_server(
            bind_addr=str(host), port=1069, files={filename: fit}, on_progress=progress,
            download_to=str(board),
        )
        try:
            for name, value in (("ipaddr", str(board)), ("serverip", str(host)),
                                ("tftpdstp", "1069"), ("netretry", "no")):
                await _command(link, f"setenv {name} {value}")
            reply = await _command(link, f"tftpboot {address:x} {filename}", timeout=180)
            expected = f"Bytes transferred = {len(fit)} ".encode("ascii")
        finally:
            server.close()
    if expected not in reply:
        raise ProtocolError(f"Unexpected FIT transfer length: {reply[-240:]!r}")
    log("Starting Linux")
    await link.write(f"bootm {address:x}\r".encode("ascii"))
    return await _until(
        link, ready, 90,
        stop_on=(*stop, b"BL31: no answer", b"Kernel panic", PROMPT),
    )
