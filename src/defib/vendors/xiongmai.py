"""Xiongmai stock U-Boot bootstrap: reach an OpenIPC U-Boot shell in RAM.

Xiongmai cameras (XM530V200, whose U-Boot calls itself ``XM550V200WX2``)
ship U-Boot 2014.04 with a password gate: Ctrl+C at "Press Ctrl+C to stop
autoboot" prints ``Password:``, and the console (``U-Boot>``) opens only for
the right one. Wrong attempts just ask again. That U-Boot has neither
``tftpput`` nor a way to write memory to the network, so a flash backup
through it alone is ``md.b`` over 115200 baud, about an hour for 8 MiB.

Instead this loads OpenIPC's RAM build of U-Boot (``xm_ram_config`` on the
openipc-xm branch of OpenIPC/u-boot: linked at 0x81000000, no DDR training,
no saved environment, no autoboot) with ``loady`` and starts it with
``bootm``, which flushes and disables the caches and MMU before it jumps --
``go`` would not. The image is a legacy uImage (``-T kernel -C none``) whose
load address is that link address. Nothing is written to flash.

Read on the lab XM550V200WX2 (U-Boot 2014.04, Aug 29 2022) and on the
2023 X2-WQ2 image under qemu-bench's ``-M xm530v200``.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, replace

from defib.recovery.events import ProgressEvent, RecoveryResult, Stage
from defib.recovery.ymodem import YModemError, YModemSender
from defib.transport.base import Transport, TransportTimeout
from defib.uboot_env import is_unset_or_default_ethaddr, parse_printenv_value
from defib.vendors.base import LogCallback, ProgressCallback, UBootBootstrapResult

# Known passwords of Xiongmai's U-Boot gate, tried in order. The first opens
# the XM U-Boots of 2016-2024 seen so far (XM550V200WX2 2014.04, Goke
# xm720x0200 2016.11 and 2020.01); the second is older.
XM_UBOOT_PASSWORDS: tuple[str, ...] = ("#Ux6@9V&4_Rz", "ubootpwd")

# SoCs whose stock U-Boot this chainloads from, with where the uImage is
# staged for bootm: clear of the RAM build's link address (0x81000000), which
# bootm copies the payload to, and of the vendor U-Boot at the top of DDR.
XM_CHAINLOAD_ADDR: dict[str, int] = {
    "xm530v200": 0x82000000,
}


@dataclass(frozen=True)
class XiongmaiUBootTiming:
    """Timing policy; tests pass a scaled copy."""

    warm_probe_timeout: float = 1.5
    boot_timeout: float = 60.0
    prompt_timeout: float = 8.0
    break_interval: float = 0.05
    read_timeout: float = 0.1
    password_settle: float = 0.3
    ymodem_control_timeout: float = 5.0
    ymodem_start_timeout: float = 15.0
    ymodem_retries: int = 32
    openipc_timeout: float = 20.0

    def scaled(self, factor: float) -> XiongmaiUBootTiming:
        if factor <= 0:
            raise ValueError("timing scale must be greater than zero")
        return replace(
            self,
            warm_probe_timeout=self.warm_probe_timeout * factor,
            boot_timeout=self.boot_timeout * factor,
            prompt_timeout=self.prompt_timeout * factor,
            break_interval=self.break_interval * factor,
            read_timeout=self.read_timeout * factor,
            password_settle=self.password_settle * factor,
            ymodem_control_timeout=self.ymodem_control_timeout * factor,
            ymodem_start_timeout=self.ymodem_start_timeout * factor,
            openipc_timeout=self.openipc_timeout * factor,
        )


XIONGMAI_DEFAULT_TIMING = XiongmaiUBootTiming()


class XiongmaiUBootBootstrap:
    """Reach OpenIPC U-Boot in RAM through Xiongmai's ``U-Boot>`` console."""

    requires_echo_verification = False

    STOCK_PROMPT = b"U-Boot> "
    PASSWORD_PROMPT = b"Password: "
    AUTOBOOT_PROMPT = b"Press Ctrl+C to stop autoboot"
    OPENIPC_PROMPTS = (b"OpenIPC # ",)

    def __init__(
        self,
        load_address: int,
        *,
        on_log: LogCallback | None = None,
        on_progress: ProgressCallback | None = None,
        timing: XiongmaiUBootTiming | None = None,
        passwords: tuple[str, ...] = XM_UBOOT_PASSWORDS,
    ) -> None:
        self.load_address = load_address
        self.on_log = on_log
        self.on_progress = on_progress
        self.timing = timing or XIONGMAI_DEFAULT_TIMING
        self.passwords = passwords

    def _log(self, message: str) -> None:
        if self.on_log is not None:
            self.on_log(message)

    async def _read_until(
        self,
        transport: Transport,
        needles: tuple[bytes, ...],
        timeout: float,
        *,
        capture: bytearray | None = None,
    ) -> bytes:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        buf = bytearray()
        while loop.time() < deadline:
            try:
                chunk = await transport.read(
                    4096, timeout=min(self.timing.read_timeout, max(0.0, deadline - loop.time())),
                )
            except TransportTimeout:
                continue
            if not chunk:
                continue
            buf.extend(chunk)
            if capture is not None:
                capture.extend(chunk)
            if any(needle in buf[-4096:] for needle in needles):
                return bytes(buf)
        names = " / ".join(n.decode("ascii", "replace").strip() for n in needles)
        raise TimeoutError(f"timed out waiting for {names}")

    async def _drain(self, transport: Transport) -> None:
        try:
            while await transport.read(4096, timeout=self.timing.read_timeout):
                pass
        except TransportTimeout:
            pass

    async def _enter_password(self, transport: Transport) -> None:
        """At ``Password:``, try each known password until the console opens."""
        for password in self.passwords:
            # The Ctrl+C sent to reach the gate may still be arriving and
            # would count as an attempt; let it land before typing.
            await asyncio.sleep(self.timing.password_settle)
            await self._drain(transport)
            await transport.write(password.encode("ascii") + b"\r")
            await transport.flush_output()
            reply = await self._read_until(
                transport,
                (self.STOCK_PROMPT, self.PASSWORD_PROMPT),
                self.timing.prompt_timeout,
            )
            if self.STOCK_PROMPT in reply:
                self._log("Xiongmai U-Boot password accepted")
                return
        raise TimeoutError(
            "Xiongmai U-Boot refused every known password "
            f"({len(self.passwords)} tried)"
        )

    async def detect_console(self, transport: Transport) -> str:
        """Return ``"openipc"`` or ``"stock"`` once a usable prompt is up.

        One loop serves a warm attach (a prompt answers the first CR) and a
        cold boot. Autoboot waits one second (bootdelay=1), so any output that
        is not a prompt starts a stream of Ctrl+C at once: a probe that first
        waited for a prompt would read the banner past that window. Ctrl+C is
        harmless at every prompt this can meet.
        """
        await transport.write(b"\r")
        await transport.flush_output()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timing.boot_timeout
        quiet_until = loop.time() + self.timing.warm_probe_timeout
        told = False
        window = bytearray()
        breaking = False
        last_break = 0.0
        while loop.time() < deadline:
            if not told and not breaking and loop.time() > quiet_until:
                self._log("Waiting for the camera to boot (power it on now)...")
                told = True
            now = loop.time()
            if breaking and now - last_break >= self.timing.break_interval:
                await transport.write(b"\x03")
                await transport.flush_output()
                last_break = now
            try:
                chunk = await transport.read(256, timeout=self.timing.read_timeout)
            except TransportTimeout:
                continue
            if not chunk:
                continue
            breaking = True
            window.extend(chunk)
            del window[:-4096]
            if any(p in window for p in self.OPENIPC_PROMPTS):
                self._log("OpenIPC U-Boot prompt already up; no chainload needed")
                return "openipc"
            if self.PASSWORD_PROMPT in window:
                self._log("Xiongmai U-Boot password gate reached")
                await self._enter_password(transport)
                return "stock"
            if self.STOCK_PROMPT in window:
                return "stock"
        raise TimeoutError(
            "no Xiongmai U-Boot banner: start with the camera off, then power it on"
        )

    async def _stock_command(self, transport: Transport, command: str, timeout: float) -> str:
        await self._drain(transport)
        await transport.write(command.encode("ascii") + b"\r")
        await transport.flush_output()
        reply = await self._read_until(transport, (self.STOCK_PROMPT,), timeout)
        return reply.decode("ascii", errors="replace")

    _LOADY_BANNER = b"Ready for binary"

    async def _skip_loady_banner(self, transport: Transport) -> None:
        """Consume loady's echo and banner, up to the banner's line end.

        Read a byte at a time and stop right there: loady's first 'C'
        follows at once, and it may send no other before the sender's
        start timeout, so nothing after the banner may be dropped (a flush
        could). Uppercase text in the banner is not taken for that 'C'.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timing.prompt_timeout
        seen = bytearray()
        while loop.time() < deadline:
            try:
                b = await transport.read(1, timeout=self.timing.read_timeout)
            except TransportTimeout:
                continue
            if not b:
                continue
            seen += b
            if b == b"\n" and self._LOADY_BANNER in seen:
                return
        self._log("loady banner not seen; starting YMODEM anyway")

    async def _chainload(self, transport: Transport, image: bytes, filename: str) -> RecoveryResult:
        start = time.monotonic()
        address = f"0x{self.load_address:08x}"
        self._log(f"Xiongmai U-Boot: loady {address}")
        await self._drain(transport)
        await transport.write(f"loady {address}\r".encode("ascii"))
        await transport.flush_output()
        await self._skip_loady_banner(transport)

        sender = YModemSender(
            transport,
            control_timeout=self.timing.ymodem_control_timeout,
            start_timeout=self.timing.ymodem_start_timeout,
            packet_retries=self.timing.ymodem_retries,
            on_log=self._log,
        )

        def progress(sent: int, total: int) -> None:
            if self.on_progress is not None:
                self.on_progress(ProgressEvent(
                    stage=Stage.UBOOT, bytes_sent=sent, bytes_total=total,
                    message=f"YMODEM {sent}/{total}",
                ))

        try:
            stats = await sender.send(image, filename=filename, on_progress=progress)
        except YModemError as exc:
            return RecoveryResult(
                success=False, error=f"Xiongmai U-Boot YMODEM failed: {exc}",
                elapsed_ms=(time.monotonic() - start) * 1000,
            )
        self._log(f"YMODEM complete: {stats.bytes_sent} bytes, {stats.retries} retries")
        await self._read_until(transport, (self.STOCK_PROMPT,), self.timing.prompt_timeout)

        self._log(f"Xiongmai U-Boot: bootm {address}")
        await transport.write(f"bootm {address}\r".encode("ascii"))
        await transport.flush_output()
        capture = bytearray()
        try:
            await self._read_until(
                transport,
                (*self.OPENIPC_PROMPTS, b"Wrong Image", b"Bad Data CRC", b"Bad Magic"),
                self.timing.openipc_timeout,
                capture=capture,
            )
        except TimeoutError:
            pass
        ok = any(p in capture for p in self.OPENIPC_PROMPTS)
        return RecoveryResult(
            success=ok,
            stages_completed=[Stage.UBOOT, Stage.COMPLETE] if ok else [],
            error=None if ok else "OpenIPC U-Boot prompt not seen after bootm",
            elapsed_ms=(time.monotonic() - start) * 1000,
            post_burn_buffer=bytes(capture),
        )

    async def bootstrap(
        self,
        transport: Transport,
        firmware: bytes,
        *,
        filename: str,
    ) -> UBootBootstrapResult:
        """Attach to OpenIPC U-Boot, or chainload it from the Xiongmai one."""
        mode = await self.detect_console(transport)
        if mode == "openipc":
            return UBootBootstrapResult(
                recovery=RecoveryResult(success=True, elapsed_ms=0.0),
                chainloaded=False,
            )

        preserved_env: dict[str, str] = {}
        reply = await self._stock_command(
            transport, "printenv ethaddr", self.timing.prompt_timeout,
        )
        ethaddr = parse_printenv_value(reply, "ethaddr")
        if ethaddr and not is_unset_or_default_ethaddr(ethaddr):
            preserved_env["ethaddr"] = ethaddr.lower()
            self._log(f"Stock ethaddr={ethaddr.lower()}")

        recovery = await self._chainload(transport, firmware, filename)
        return UBootBootstrapResult(
            recovery=recovery, preserved_env=preserved_env, chainloaded=True,
        )
