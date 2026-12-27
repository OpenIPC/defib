"""CLI entry point using Typer + Rich."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any, NoReturn

import typer

from defib.install import layout as _install_layout

if TYPE_CHECKING:
    from defib.power.base import PowerController
    from defib.recovery.events import HandshakeResult
    from defib.transport.base import Transport

# Compatibility aliases for existing private imports. Install implementation
# lives in defib.install.layout; CLI code does not own these helpers.
_NAND_LAYOUT = _install_layout.NAND_LAYOUT
_NOR8M_LAYOUT = _install_layout.NOR8M_LAYOUT
_NOR16M_LAYOUT = _install_layout.NOR16M_LAYOUT
_nand_bootargs = _install_layout.nand_bootargs

app = typer.Typer(
    name="defib",
    help="Universal camera recovery tool - shocking dead devices back to life.",
    no_args_is_help=True,
)


@app.command()
def burn(
    chip: str = typer.Option(..., "-c", "--chip", help="Chip model name"),
    file: str = typer.Option("", "-f", "--file", help="Firmware file (auto-downloads from OpenIPC if omitted)"),
    port: str = typer.Option("/dev/ttyUSB0", "-p", "--port", help="Serial device (/dev/ttyUSB0), tcp://host:port, rfc2217://host:port, or socket:///path"),
    nand: bool = typer.Option(False, "--nand", help="Auto-download the NAND U-Boot build (u-boot-<chip>-nand.bin, or u-boot-<chip>-<variant>-nand.bin for hi3519dv500) for SoCs published per flash type; the NOR build is the default"),
    fit: str = typer.Option("", "--fit", help="After U-Boot starts, send a RAM FIT by YMODEM or TFTP and run bootm"),
    fit_addr: str = typer.Option("", "--fit-addr", help="RAM address for the FIT file in hex, e.g. 0x44000000"),
    fit_ready: str = typer.Option("", "--fit-ready", help="Wait for this UART message after bootm (default: Booting Linux)"),
    send_break: bool = typer.Option(False, "-b", "--break", help="Send Ctrl-C after upload"),
    terminal: bool = typer.Option(False, "-t", "--terminal", help="Open serial terminal after upload"),
    power_cycle: bool = typer.Option(False, "--power-cycle", help="Auto power-cycle via the controller selected by DEFIB_POWER_TYPE (default routeros, needs DEFIB_POE_* env vars)"),
    poe_port_override: str = typer.Option("", "--poe-port", help="Explicit MikroTik ether port (e.g. ether3) — overrides comment-based auto-discovery. Requires --power-cycle."),
    output: str = typer.Option("human", "--output", help="Output mode: human, json, quiet"),
    debug: bool = typer.Option(False, "-d", "--debug", help="Enable debug logging"),
    ddr: str = typer.Option("", "--ddr", help="USB-recovery chips: DDR-init blob (rkbin rv1106_ddr_*.bin)"),
    usbplug: str = typer.Option("", "--usbplug", help="USB-recovery chips: usbplug blob (rkbin rv1106_usbplug_*.bin)"),
    loader: str = typer.Option("", "--loader", help="USB-recovery chips: RKBOOT container (MiniLoaderAll.bin), instead of --ddr/--usbplug"),
    wait: float = typer.Option(30.0, "--wait", help="USB-recovery chips: seconds to wait for the board to enumerate"),
    usb_path: str = typer.Option("", "--usb-path", help="USB-recovery chips: pin to one physical port path (e.g. 1-4.2); required when several Rockchip boards are attached"),
    nic: str = typer.Option("", "--nic", help="Novatek: recover over Ethernet on this interface (DHCP + TFTP; needs root)"),
    host_ip: str = typer.Option("", "--host-ip", help="TFTP host IP for --fit. Novatek over Ethernet: this host's IP (default: the NIC's own, else 192.168.1.10)"),
    device_ip: str = typer.Option("", "--device-ip", help="TFTP board IP for --fit. Novatek over Ethernet: the IP the board is given (default: .251 on the host's /24)"),
) -> None:
    """Wake a dead device so its flash can be written.

    For most chips this uploads U-Boot into RAM over UART; if no file is
    given with -f the right one is downloaded from OpenIPC.

    With --fit and --fit-addr, wait for the OpenIPC prompt and boot a local
    RAM image. Add --host-ip and --device-ip to use TFTP instead of YMODEM.

    Chips whose boot ROM only answers on USB (Rockchip) instead take
    --ddr/--usbplug (or --loader) and ignore -p: an erased flash drops them
    into MaskROM on its own at power-up, so --power-cycle is all it takes.
    """
    import asyncio
    asyncio.run(_burn_async(
        chip, file, port, send_break, terminal, power_cycle, poe_port_override,
        output, debug, ddr, usbplug, loader, wait, usb_path,
        flash_type="nand" if nand else "nor", nic=nic, host_ip=host_ip,
        device_ip=device_ip, fit=fit, fit_addr=fit_addr, fit_ready=fit_ready,
    ))


async def _burn_novatek_eth(
    chip: str, firmware_path: str, flash_type: str, port: str, nic: str,
    host_ip: str, device_ip: str, power_controller: object, poe_port: str | None,
    output: str,
) -> None:
    """Novatek over Ethernet: answer the ROM's DHCP and TFTP, as a blank
    flash's auto-boot ends there (defib.recovery.novatek_eth)."""
    import contextlib
    import ipaddress
    import json as json_mod
    from pathlib import Path

    from rich.console import Console

    from defib.network.ip_manager import nic_ipv4, temporary_ip
    from defib.power.base import PowerController
    from defib.recovery.events import LogEvent
    from defib.recovery.novatek_eth import recover_over_ethernet
    from defib.transport.serial_platform import create_transport

    console = Console()

    def on_log(event: LogEvent) -> None:
        if output == "json":
            print(json_mod.dumps({"event": "log", "level": event.level,
                                  "message": event.message}), flush=True)
        elif output == "human":
            color = "red" if event.level == "error" else "dim"
            console.print(f"[{color}]{event.message}[/{color}]")

    own_ip = await nic_ipv4(nic)
    assign = not host_ip and own_ip is None
    host_ip = host_ip or own_ip or "192.168.1.10"
    if not device_ip:
        net = ipaddress.ip_network(f"{host_ip}/24", strict=False)
        device_ip = str(net.network_address + (252 if host_ip.endswith(".251") else 251))
    transport = None
    try:
        transport = await create_transport(port)
    except Exception as e:
        on_log(LogEvent(level="warn", message=f"No console on {port} ({e}): not stopping autoboot"))
    power = power_controller if isinstance(power_controller, PowerController) else None
    # Vectis drives power through the console's own link: closing a
    # connection of its own would cut the board's power
    from defib.power.vectis import VectisController
    if isinstance(power, VectisController):
        if transport is None:
            on_log(LogEvent(level="error", message="Vectis power needs the console on --port"))
            raise typer.Exit(1)
        power.attach_transport(transport)
    try:
        async with contextlib.AsyncExitStack() as stack:
            if assign:
                await stack.enter_async_context(temporary_ip(nic, host_ip))
            result = await recover_over_ethernet(
                chip, Path(firmware_path).read_bytes(), nic, host_ip, device_ip,
                flash_type=flash_type, transport=transport, power=power,
                poe_port=poe_port, on_log=on_log,
            )
    finally:
        if power is not None:
            await power.close()
        if transport is not None:
            await transport.close()
    if output == "json":
        print(json_mod.dumps({"event": "result", "success": result.success,
                              "error": result.error, "elapsed_ms": result.elapsed_ms}))
    elif output == "human":
        if result.success:
            console.print(f"[green]U-Boot is up from RAM[/green] ({result.elapsed_ms / 1000:.1f} s)")
        else:
            console.print(f"[red]Failed:[/red] {result.error}")
    if not result.success:
        raise typer.Exit(1)


async def _burn_async(
    chip: str, file: str, port: str, send_break: bool, terminal: bool,
    power_cycle: bool, poe_port_override: str, output: str, debug: bool,
    ddr: str = "", usbplug: str = "", loader: str = "", wait: float = 30.0,
    usb_path: str = "", flash_type: str = "nor",
    nic: str = "", host_ip: str = "", device_ip: str = "",
    fit: str = "", fit_addr: str = "", fit_ready: str = "",
) -> None:
    import json as json_mod
    import logging

    from rich.console import Console
    from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, TaskProgressColumn

    from defib.protocol.base import ProtocolError
    from defib.recovery.events import LogEvent, ProgressEvent, RecoveryResult, Stage
    from defib.recovery.session import RecoverySession

    console = Console()

    if debug:
        logging.basicConfig(level=logging.DEBUG)
    else:
        logging.basicConfig(level=logging.INFO)

    recovery = _recovery_mode_or_exit(chip, output)
    fit_protocol = None
    if fit or fit_addr or fit_ready:
        from pathlib import Path
        from defib.protocol.hisilicon_cv6xx import HiSiliconCV6xx
        from defib.recovery.fit import boot_fit, read_fit, tftp_addresses

        if not fit or not fit_addr:
            raise typer.BadParameter("--fit and --fit-addr are required together")
        if recovery == "usb" or nic:
            raise typer.BadParameter("--fit requires a UART U-Boot console")
        try:
            address = int(fit_addr, 16)
            image = read_fit(Path(fit))
            if address <= 0 or address + len(image) > 1 << 64:
                raise ValueError("Invalid FIT address")
            network = tftp_addresses(host_ip, device_ip)
            if HiSiliconCV6xx.matches(chip.partition(":")[0]):
                fit_protocol = HiSiliconCV6xx(require_uart_ddr=True)
        except (ValueError, OSError, ProtocolError) as exc:
            raise typer.BadParameter(str(exc)) from exc

    if recovery == "usb":
        if _usb_family(chip) != "rockusb":
            _usb_fail(
                output,
                f"{chip} has no RAM boot over USB: defib only reads and writes its flash. "
                "Use `defib install` or `defib restore`.",
            )
        await _burn_usb_async(
            chip, ddr, usbplug, loader, power_cycle, output, wait,
            poe_port_override, usb_path,
        )
        return

    # Resolve firmware: local file or auto-download from OpenIPC
    firmware_path = file
    if not firmware_path:
        from defib.firmware import has_firmware, download_firmware, get_cached_path

        if not has_firmware(chip, flash_type):
            msg = (
                f"No pre-built firmware for '{chip}' on OpenIPC. "
                f"Specify a local file with -f/--file."
            )
            if output == "json":
                print(json_mod.dumps({"event": "error", "message": msg}))
            else:
                console.print(f"[red]{msg}[/red]")
            raise typer.Exit(1)

        cached = get_cached_path(chip, flash_type)
        if cached:
            firmware_path = str(cached)
            if output == "human":
                console.print(f"Firmware: [cyan]{cached.name}[/cyan] (cached)")
        else:
            if output == "human":
                console.print(f"Downloading U-Boot for [cyan]{chip}[/cyan] from OpenIPC...")
            elif output == "json":
                print(json_mod.dumps({"event": "download_start", "chip": chip}), flush=True)
            try:
                def _dl_progress(done: int, total: int) -> None:
                    if output == "human":
                        pct = done * 100 // total if total else 0
                        console.print(f"\r  Downloading: {pct}%", end="")
                    elif output == "json" and done == total:
                        print(json_mod.dumps({"event": "download_complete", "bytes": total}), flush=True)

                path = download_firmware(
                    chip, on_progress=_dl_progress, flash_type=flash_type,
                )
                firmware_path = str(path)
                if output == "human":
                    console.print(f"\n  Saved: [cyan]{path.name}[/cyan] ({path.stat().st_size} bytes)")
            except (ValueError, ConnectionError) as e:
                if output == "json":
                    print(json_mod.dumps({"event": "error", "message": str(e)}))
                else:
                    console.print(f"\n[red]Download failed:[/red] {e}")
                raise typer.Exit(1)

    # Power controller setup
    power_controller = None
    poe_port = None
    if power_cycle:
        from defib.power.factory import power_controller_from_env
        from defib.power.routeros import RouterOSController

        try:
            power_controller = power_controller_from_env()
        except Exception as e:
            if output == "json":
                print(json_mod.dumps({"event": "error", "message": str(e)}))
            else:
                console.print(f"[red]Power controller error:[/red] {e}")
            raise typer.Exit(1)

        if isinstance(power_controller, RouterOSController):
            if poe_port_override:
                poe_port = poe_port_override
                if output == "human":
                    console.print(f"PoE control: [cyan]{poe_port}[/cyan] (explicit) on [cyan]{power_controller._host}[/cyan]")
            else:
                # Extract device label from serial port name for auto-discovery
                # e.g. /dev/uart-IVGHP203Y-AF -> IVGHP203Y-AF
                from pathlib import Path
                port_basename = Path(port).name
                device_label = port_basename.removeprefix("uart-") if port_basename.startswith("uart-") else port_basename

                try:
                    poe_port = await power_controller.find_port_by_comment(device_label)
                except Exception as e:
                    if output == "json":
                        print(json_mod.dumps({"event": "error", "message": str(e)}))
                    else:
                        console.print(f"[red]PoE port discovery failed:[/red] {e}")
                    await power_controller.close()
                    raise typer.Exit(1)

                if output == "human":
                    console.print(f"PoE control: [cyan]{poe_port}[/cyan] on [cyan]{power_controller._host}[/cyan]")
        else:
            # Vectis (and any future single-port controller) has no port
            # discovery — pass an empty string so the recovery session
            # knows automated cycling is available.
            poe_port = ""
            if output == "human":
                console.print(f"Power: [cyan]{power_controller.name()}[/cyan]")

    from defib.protocol.novatek import Novatek
    if nic and Novatek.matches(chip):
        await _burn_novatek_eth(
            chip, firmware_path, flash_type, port, nic, host_ip, device_ip,
            power_controller, poe_port, output,
        )
        return

    # Detect rack-pod power early: the pod runs the entire HiSilicon SPL
    # upload locally over its UART, so we MUST NOT have a TCP client on
    # tcp://<pod>:9000 during the upload.  Defer transport-open until
    # after fastboot returns.
    from defib.power.rack import RackController
    use_rack_fastboot = isinstance(power_controller, RackController)

    try:
        session = RecoverySession(
            chip=chip, firmware_path=firmware_path,
            power_controller=power_controller, poe_port=poe_port,
            flash_type=flash_type,
        )
    except (ValueError, FileNotFoundError) as e:
        if output == "json":
            print(json_mod.dumps({"event": "error", "message": str(e)}))
        else:
            console.print(f"[red]Error:[/red] {e}")
        if power_controller:
            await power_controller.close()
        raise typer.Exit(1)

    if output == "human":
        console.print(f"Protocol: [cyan]{session.protocol_name}[/cyan]")
        console.print(f"Port: [cyan]{port}[/cyan]")

    # Use platform-aware transport factory.  Skip on rack-fastboot path —
    # the pod needs exclusive UART access during the upload.
    from defib.transport.serial_platform import create_transport, normalize_port_name
    transport = None
    if not use_rack_fastboot:
        try:
            transport = await create_transport(normalize_port_name(port))
        except Exception as e:
            if output == "json":
                print(json_mod.dumps({"event": "error", "message": f"Serial port error: {e}"}))
            else:
                console.print(f"[red]Failed to open serial port:[/red] {e}")
            raise typer.Exit(2)

    # Vectis: hand the live RFC 2217 transport (or legacy raw TCP) to
    # the controller so RTS/DTR toggles ride the same connection that
    # the UART data uses — Vectis only allows one client at a time.
    if power_controller is not None and transport is not None:
        from defib.power.vectis import VectisController
        from defib.transport.rfc2217 import Rfc2217Transport
        from defib.transport.socket import SocketTransport
        if isinstance(power_controller, VectisController) and isinstance(
            transport, (Rfc2217Transport, SocketTransport)
        ):
            power_controller.attach_transport(transport)

    # Rich progress bar for human output
    from rich.progress import TaskID
    progress_ctx = None
    progress_tasks: dict[str, TaskID] = {}

    if output == "human":
        from rich.progress import Progress, SpinnerColumn, BarColumn, TextColumn, TaskProgressColumn, TimeElapsedColumn
        progress_ctx = Progress(
            SpinnerColumn(),
            TextColumn("[bold blue]{task.description}"),
            BarColumn(bar_width=30),
            TaskProgressColumn(),
            TimeElapsedColumn(),
            console=console,
        )
        progress_ctx.start()

    def on_progress(event: ProgressEvent) -> None:
        if fit_protocol and event.stage == Stage.HANDSHAKE and event.bytes_sent == 0:
            on_log(LogEvent(level="info", message="Waiting for BootROM UART DDR mode at 115200 baud"))
        if output == "json":
            print(json_mod.dumps({
                "event": "progress",
                "stage": event.stage.value,
                "bytes_sent": event.bytes_sent,
                "bytes_total": event.bytes_total,
                "message": event.message,
            }), flush=True)
        elif output == "human" and progress_ctx is not None:
            stage_key = event.stage.value
            if event.bytes_total > 1:  # Skip trivial stages
                if stage_key not in progress_tasks:
                    desc = event.message or stage_key
                    progress_tasks[stage_key] = progress_ctx.add_task(
                        desc, total=event.bytes_total,
                    )
                progress_ctx.update(
                    progress_tasks[stage_key], completed=event.bytes_sent,
                )
        elif output == "quiet":
            pass

    def on_log(event: LogEvent) -> None:
        if output == "json":
            print(json_mod.dumps({
                "event": "log",
                "level": event.level,
                "message": event.message,
            }))
        elif output == "human":
            style = {"error": "red", "warn": "yellow", "info": "green"}.get(event.level, "")
            console.print(f"[{style}]{event.message}[/{style}]")

    try:
        if use_rack_fastboot:
            # Pod-side fastboot: pod runs handshake + DDR + SPL + U-Boot
            # locally on its UART (microsecond ACK latency).  No host
            # transport during the upload.
            from pathlib import Path
            from defib.recovery.rack_fastboot import run_rack_fastboot
            assert isinstance(power_controller, RackController)
            on_log(LogEvent(level="info", message="Pod-side fastboot in progress…"))
            firmware_bytes = Path(firmware_path).read_bytes()
            result = await run_rack_fastboot(
                power_controller, chip, firmware_bytes,
            )
            # Now open the transport for the post-burn flow (terminal /
            # download_process detection / etc.).
            if result.success:
                transport = await create_transport(normalize_port_name(port))
                if send_break:
                    # Spam Ctrl-C briefly to break U-Boot autoboot — the
                    # host-side path does this inside send_firmware, but
                    # we skipped that.
                    import asyncio as _aio
                    end = _aio.get_event_loop().time() + 2.0
                    while _aio.get_event_loop().time() < end:
                        try:
                            await transport.write(b"\x03")
                        except Exception:
                            break
                        await _aio.sleep(0.05)
        else:
            assert transport is not None  # opened above when not use_rack_fastboot
            try:
                result = await session.run(
                    transport, on_progress=on_progress, on_log=on_log, send_break=send_break,
                    protocol=fit_protocol, handshake_timeout=60 if fit_protocol else None,
                )
            except (TimeoutError, ProtocolError) as exc:
                result = RecoveryResult(success=False, error=str(exc) or "BootROM timed out")
        if fit and result.success:
            import time
            from defib.network.tftp_server import TFTPBindError
            from defib.recovery.ymodem import YModemError
            from defib.transport.base import TransportError

            assert transport is not None
            started = time.monotonic()
            try:
                reply = await boot_fit(
                    transport, image, address, network=network,
                    ready=fit_ready.encode() or b"Booting Linux",
                    banner=result.post_burn_buffer,
                    dv500=chip.partition(":")[0].lower() == "hi3519dv500",
                    log=lambda msg: on_log(LogEvent(level="info", message=msg)),
                )
                result.post_burn_buffer += reply
                on_log(LogEvent(level="info", message=fit_ready or "Booting Linux"))
            except (OSError, TransportError, ProtocolError, YModemError, TFTPBindError) as exc:
                result.success = False
                result.error = f"RAM boot stopped: {exc or type(exc).__name__}"
            result.elapsed_ms += (time.monotonic() - started) * 1000
    finally:
        if progress_ctx is not None:
            progress_ctx.stop()
        if power_controller:
            await power_controller.close()

    if output == "json":
        print(json_mod.dumps({
            "event": "done",
            "success": result.success,
            "elapsed_ms": result.elapsed_ms,
            "error": result.error,
        }))
    elif output == "human":
        if result.success:
            console.print(f"\n[green bold]Done![/green bold] ({result.elapsed_ms:.0f}ms)")
        else:
            console.print(f"\n[red bold]Failed:[/red bold] {result.error}")

    if not result.success:
        if transport is not None:
            await transport.close()
        raise typer.Exit(1)
    assert transport is not None  # success ⇒ transport opened

    # Terminal mode: stream serial output until Ctrl-C
    # Auto-detects download_process mode and bridges XHEAD/XCMD framing.
    if terminal and result.success:
        import signal
        import sys as _sys

        # Replay any bytes the session consumed during the post-upload break
        # phase (the U-Boot banner that --break would otherwise have eaten).
        boot_buf = bytearray(result.post_burn_buffer)
        if result.post_burn_buffer:
            _sys.stdout.buffer.write(result.post_burn_buffer)
            _sys.stdout.buffer.flush()

        # Read initial output to detect which mode U-Boot entered
        for _ in range(60):  # up to 6 seconds
            try:
                data = await transport.read(256, timeout=0.1)
                boot_buf.extend(data)
                _sys.stdout.buffer.write(data)
                _sys.stdout.buffer.flush()
            except Exception:
                pass
            if b"start download process" in boot_buf or b"hisilicon #" in boot_buf or b"OpenIPC #" in boot_buf:
                break

        download_mode = b"start download process" in boot_buf

        if download_mode:
            if output == "human":
                console.print("\n[dim]--- Download command mode (type U-Boot commands, Ctrl-C to exit) ---[/dim]")

            from defib.protocol.download_cmd import DownloadCommandClient
            client = DownloadCommandClient(transport)

            stop = False

            def on_sigint(*_: object) -> None:
                nonlocal stop
                stop = True

            signal.signal(signal.SIGINT, on_sigint)

            import asyncio as _asyncio
            try:
                while not stop:
                    try:
                        cmd = await _asyncio.get_event_loop().run_in_executor(
                            None, lambda: input("defib> ")
                        )
                    except (EOFError, OSError):
                        break
                    if not cmd.strip():
                        continue
                    ok, out = await client.send_command(cmd.strip(), timeout=120)
                    if out.strip():
                        print(out.strip())
                    if ok:
                        print("[OK]")
                    else:
                        print("[ERROR]")
            except KeyboardInterrupt:
                pass
            finally:
                signal.signal(signal.SIGINT, signal.SIG_DFL)
                if output == "human":
                    console.print("[dim]--- Session closed ---[/dim]")
        else:
            # Normal U-Boot shell — a real terminal, in both directions.
            #
            # It used to be one direction. The loop drained the port onto the
            # screen and nothing read the keyboard, so `-t` handed you a live
            # U-Boot prompt that ignored everything you typed
            # (OpenIPC/firmware#2381). Keys are polled between serial reads
            # rather than awaited on their own task: no thread, no executor,
            # and nothing that can stall the loop holding the serial link.
            from defib.cli.keyboard import raw_terminal, read_available_keys

            if output == "human":
                console.print("[dim]--- Terminal mode (Ctrl-C to exit) ---[/dim]")

            stop = False

            def on_sigint(*_: object) -> None:
                nonlocal stop
                stop = True

            signal.signal(signal.SIGINT, on_sigint)

            try:
                with raw_terminal():
                    while not stop:
                        typed = read_available_keys()
                        if typed:
                            try:
                                await transport.write(typed)
                            except Exception:
                                break
                        try:
                            data = await transport.read(256, timeout=0.1)
                            _sys.stdout.buffer.write(data)
                            _sys.stdout.buffer.flush()
                        except Exception:
                            pass
            finally:
                signal.signal(signal.SIGINT, signal.SIG_DFL)
                if output == "human":
                    console.print("\n[dim]--- Terminal closed ---[/dim]")

    await transport.close()


@app.command("list-chips")
def list_chips_cmd(
    output: str = typer.Option("human", "--output", help="Output mode: human, json"),
) -> None:
    """List all supported chip models."""
    import json as json_mod
    from rich.console import Console
    from rich.columns import Columns

    from defib.profiles.loader import list_all_chips
    from defib.vendors.registry import list_stock_uboot_selectors

    base_chips = list_all_chips()
    chips = sorted({*base_chips, *list_stock_uboot_selectors()})

    if output == "json":
        print(json_mod.dumps({"chips": chips, "count": len(chips)}))
    else:
        console = Console()
        console.print(f"[bold]{len(chips)} supported chips:[/bold]\n")
        console.print(Columns(chips, column_first=True, padding=(0, 2)))


@app.command()
def ports(
    output: str = typer.Option("human", "--output", help="Output mode: human, json"),
) -> None:
    """List available serial ports."""
    import json as json_mod
    from rich.console import Console
    from rich.table import Table
    from defib.serial_ports import list_serial_ports

    port_list = list_serial_ports()

    if output == "json":
        print(json_mod.dumps({
            "ports": [
                {
                    "device": p.device,
                    "description": p.description,
                    "hwid": p.hwid,
                    "alias_device": p.alias_device,
                    "open_path": p.open_path,
                    "display_name": p.display_name,
                    "manufacturer": p.manufacturer,
                    "product": p.product,
                    "serial_number": p.serial_number,
                    "location": p.location,
                    "vid": p.vid,
                    "pid": p.pid,
                }
                for p in port_list
            ]
        }))
    else:
        console = Console()
        if not port_list:
            console.print("[yellow]No serial ports found[/yellow]")
            return

        table = Table(title="Serial Ports")
        table.add_column("Alias", style="green")
        table.add_column("Device", style="cyan")
        table.add_column("Identity")
        table.add_column("Location", style="magenta")
        table.add_column("Serial", style="yellow")
        for p in port_list:
            identity = " ".join(part for part in (p.manufacturer, p.product) if part) or p.description
            table.add_row(
                p.alias_device or "",
                p.device,
                identity,
                p.location or "",
                p.serial_number or "",
            )
        console.print(table)


@app.command()
def detect(
    port: str = typer.Option("/dev/ttyUSB0", "-p", "--port", help="Serial device (/dev/ttyUSB0), tcp://host:port, rfc2217://host:port, or socket:///path"),
    output: str = typer.Option("human", "--output", help="Output mode: human, json"),
    timeout: float = typer.Option(25.0, "--timeout", help="Detection timeout in seconds"),
) -> None:
    """Auto-detect the SoC by trying protocol handshakes."""
    import asyncio
    asyncio.run(_detect_async(port, output, timeout))


async def _detect_async(port: str, output: str, timeout: float) -> None:
    import json as json_mod
    from rich.console import Console

    from defib.protocol.registry import list_protocols
    from defib.transport.serial_platform import create_transport, normalize_port_name

    console = Console()

    if output == "human":
        console.print(f"Detecting SoC on [cyan]{port}[/cyan]...")
        console.print("Power-cycle the device now and wait.\n")

    try:
        transport = await create_transport(normalize_port_name(port))
    except Exception as e:
        if output == "json":
            print(json_mod.dumps({"event": "error", "message": str(e)}))
        else:
            console.print(f"[red]Failed to open serial port:[/red] {e}")
        raise typer.Exit(2)

    try:
        for protocol_cls in list_protocols():
            protocol = protocol_cls()
            if output == "human":
                console.print(f"  Trying {protocol_cls.name()}...")
            try:
                result = await protocol.handshake(transport)
                if result.success:
                    if output == "json":
                        print(json_mod.dumps({
                            "event": "detected",
                            "protocol": protocol_cls.name(),
                            "chip_id": result.chip_id,
                            "board_id": result.board_id,
                            "message": result.message,
                            "chips": sorted(protocol_cls.family()),
                        }))
                    else:
                        console.print(f"\n[green bold]Detected![/green bold] {protocol_cls.name()}")
                        console.print(f"  {result.message}")
                        if result.chip_id:
                            console.print(f"  Chip ID: {hex(result.chip_id)}")
                        family = sorted(protocol_cls.family())
                        if family:
                            console.print(
                                "  That is the boot ROM family; the chip is one of: "
                                + ", ".join(family)
                                + ". Pass the one on the board with -c."
                            )
                    return
            except Exception:
                continue
    finally:
        await transport.close()

    if output == "json":
        print(json_mod.dumps({"event": "error", "message": "No SoC detected"}))
    else:
        console.print("\n[yellow]No SoC detected.[/yellow] Make sure the device is in boot mode.")
    raise typer.Exit(1)


@app.command()
def capture(
    port: str = typer.Option(..., "-p", "--port", help="Serial device (/dev/ttyUSB0), tcp://host:port, rfc2217://host:port, or socket:///path"),
    output_file: str = typer.Option(..., "-o", "--output", help="Output .dcap file"),
    chip: str = typer.Option("", "-c", "--chip", help="Chip name (metadata only)"),
    duration: float = typer.Option(60.0, "--duration", help="Max capture duration in seconds"),
) -> None:
    """Record a raw UART session to a .dcap file."""
    import asyncio
    asyncio.run(_capture_async(port, output_file, chip, duration))


async def _capture_async(
    port: str, output_file: str, chip: str, duration: float
) -> None:
    import asyncio
    import signal

    from rich.console import Console

    from defib.capture.recorder import RecordingTransport
    from defib.transport.serial_platform import create_transport, normalize_port_name

    console = Console()
    console.print(f"Recording UART on [cyan]{port}[/cyan] → [cyan]{output_file}[/cyan]")
    console.print(f"Duration: {duration}s. Press Ctrl-C to stop early.\n")

    transport = await create_transport(normalize_port_name(port))
    recorder = RecordingTransport(transport, chip=chip)

    stop = False

    def on_sigint(*_: object) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, on_sigint)

    try:
        start = asyncio.get_event_loop().time()
        while not stop and (asyncio.get_event_loop().time() - start) < duration:
            try:
                waiting = await recorder.bytes_waiting()
                if waiting > 0:
                    data = await recorder.read(min(waiting, 1024), timeout=0.1)
                    # Display as hex for debugging
                    hex_str = data.hex(" ")
                    console.print(f"[dim]RX ({len(data)}B):[/dim] {hex_str[:80]}")
                else:
                    await asyncio.sleep(0.01)
            except Exception:
                await asyncio.sleep(0.01)
    finally:
        await recorder.close()

    recorder.capture.save(output_file)
    cap = recorder.capture
    console.print(f"\n[green]Saved:[/green] {len(cap.records)} records, "
                  f"TX={cap.tx_bytes}B RX={cap.rx_bytes}B, "
                  f"duration={cap.duration_us / 1_000_000:.1f}s")


@app.command()
def replay(
    capture_file: str = typer.Argument(help="Path to .dcap capture file"),
    output: str = typer.Option("human", "--output", help="Output mode: human, json"),
) -> None:
    """Display the contents of a .dcap capture file."""
    import json as json_mod
    from rich.console import Console
    from rich.table import Table

    from defib.capture.format import CaptureFile, Direction

    console = Console()

    try:
        cap = CaptureFile.load(capture_file)
    except Exception as e:
        console.print(f"[red]Error loading capture:[/red] {e}")
        raise typer.Exit(1)

    if output == "json":
        print(json_mod.dumps({
            "file": capture_file,
            "chip": cap.chip,
            "baudrate": cap.baudrate,
            "records": len(cap.records),
            "tx_bytes": cap.tx_bytes,
            "rx_bytes": cap.rx_bytes,
            "duration_us": cap.duration_us,
        }))
        return

    console.print(f"[bold]Capture:[/bold] {capture_file}")
    console.print(f"  Chip: {cap.chip or '(unknown)'}")
    console.print(f"  Baud: {cap.baudrate}")
    console.print(f"  Records: {len(cap.records)}")
    console.print(f"  TX: {cap.tx_bytes}B  RX: {cap.rx_bytes}B")
    console.print(f"  Duration: {cap.duration_us / 1_000_000:.3f}s\n")

    table = Table(title="Records (first 50)")
    table.add_column("Time (ms)", style="dim", justify="right")
    table.add_column("Dir", style="bold")
    table.add_column("Len", justify="right")
    table.add_column("Data (hex)")

    for record in cap.records[:50]:
        time_ms = f"{record.timestamp_us / 1000:.1f}"
        direction = "[cyan]TX→[/cyan]" if record.direction == Direction.TX else "[yellow]←RX[/yellow]"
        hex_data = record.data.hex(" ")
        if len(hex_data) > 60:
            hex_data = hex_data[:60] + "..."
        table.add_row(time_ms, direction, str(len(record.data)), hex_data)

    console.print(table)

    if len(cap.records) > 50:
        console.print(f"  [dim]... and {len(cap.records) - 50} more records[/dim]")


@app.command("dump-flash")
def dump_flash_cmd(
    port: str = typer.Option("/dev/ttyUSB0", "-p", "--port", help="Serial device (/dev/ttyUSB0), tcp://host:port, rfc2217://host:port, or socket:///path"),
    output_file: str = typer.Option("flash_dump.bin", "-o", "--output", help="Output binary file"),
    size: str = typer.Option("", "--size", help="Flash size (e.g., 8MB, 16MB) — auto-detect if empty"),
    output: str = typer.Option("human", "--output-mode", help="Output mode: human, json"),
    chip: str = typer.Option("", "-c", "--chip", help="Chip model. Picks the RAM staging address (otherwise asked from U-Boot); required for chips that dump over USB."),
    partition: str = typer.Option("", "--partition", help="USB-recovery chips: dump one named partition instead of the whole flash"),
    ddr: str = typer.Option("", "--ddr", help="USB-recovery chips: DDR-init blob (rkbin rv1106_ddr_*.bin)"),
    usbplug: str = typer.Option("", "--usbplug", help="USB-recovery chips: usbplug blob (rkbin rv1106_usbplug_*.bin)"),
    loader: str = typer.Option("", "--loader", help="USB-recovery chips: RKBOOT container (MiniLoaderAll.bin), instead of --ddr/--usbplug"),
    wait: float = typer.Option(30.0, "--wait", help="USB-recovery chips: seconds to wait for the board to enumerate"),
    usb_path: str = typer.Option("", "--usb-path", help="USB-recovery chips: pin to one physical port path (e.g. 1-4.2)"),
    power_cycle: bool = typer.Option(False, "--power-cycle", help="Auto power-cycle via the configured controller"),
    tftp: str = typer.Option("", "--tftp", help="Upload the dump with U-Boot's tftpput to this host address (as the board sees it) instead of md.b over UART. Needs an OpenIPC U-Boot."),
    device_ip: str = typer.Option("", "--device-ip", help="With --tftp: the board's IP (U-Boot ipaddr); kept as set if empty"),
    tftp_port: int = typer.Option(69, "--tftp-port", help="With --tftp: UDP port to receive on; not 69 needs a U-Boot with CONFIG_TFTP_PORT (the Xiongmai RAM build), and then no root"),
    chainload: str = typer.Option("", "--chainload", help="Xiongmai (-c xm530v200): OpenIPC RAM U-Boot uImage to start from the stock U-Boot first"),
    poe_port_override: str = typer.Option("", "--poe-port", help="Explicit PoE port (e.g. ether4) for --power-cycle"),
    i2c_speed: int = typer.Option(400, "--i2c-speed", help="SigmaStar: I2C clock in kHz, 400 or 100 (for long or poor wires)"),
) -> None:
    """Dump flash contents.

    For most chips this drives a U-Boot serial console, so U-Boot must
    already be running (connect first, or use after 'defib burn').
    SPI NOR is read with sf; a board without it is read with nand, in
    flash order, bad blocks as 0xFF.

    With --tftp the image travels over Ethernet (U-Boot tftpput to a TFTP
    server defib runs) and is kept only if its CRC32 matches the device's:
    seconds instead of the best part of an hour.

    Xiongmai cameras: -c xm530v200 --chainload u-boot-xm530v200-ram.img
    gets past the stock U-Boot's password, loads OpenIPC's RAM U-Boot with
    loady and starts it with bootm; nothing is written to flash.

    Chips whose boot ROM only answers on USB (Rockchip, GM8126) are read
    directly over USB instead — pass -c, along with --ddr/--usbplug on
    Rockchip, and -p is not consulted. Use --partition to pull a single named region rather than the
    whole device.

    SigmaStar (-c ssc335) is read through a CH347T programmer wired to the
    console pins as I2C. The camera is reset before and after.
    """
    import asyncio
    asyncio.run(_dump_flash_async(
        port, output_file, size, output, chip, partition,
        ddr, usbplug, loader, wait, usb_path, power_cycle,
        tftp=tftp, device_ip=device_ip, tftp_port=tftp_port,
        chainload=chainload, poe_port_override=poe_port_override,
        i2c_speed=i2c_speed,
    ))


async def _dump_flash_async(
    port: str, output_file: str, size: str, output: str,
    chip: str = "", partition: str = "",
    ddr: str = "", usbplug: str = "", loader: str = "",
    wait: float = 30.0, usb_path: str = "", power_cycle: bool = False,
    *,
    tftp: str = "", device_ip: str = "", tftp_port: int = 69,
    chainload: str = "", poe_port_override: str = "", i2c_speed: int = 400,
) -> None:
    import json as json_mod

    from rich.console import Console
    from rich.markup import escape

    from defib.flashdump import dump_flash, dump_flash_tftp, parse_size, size_text
    from defib.transport.serial_platform import create_transport, normalize_port_name
    from defib.vendors.xiongmai import XM_CHAINLOAD_ADDR

    console = Console()

    def fail(msg: str, code: int = 1) -> NoReturn:
        if output == "json":
            print(json_mod.dumps({"event": "error", "message": msg}))
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(code)

    xm_chip = chip.lower() in XM_CHAINLOAD_ADDR
    if chainload and not xm_chip:
        fail(
            "--chainload starts from a Xiongmai stock U-Boot; pass -c with one of: "
            + ", ".join(sorted(XM_CHAINLOAD_ADDR))
        )
    if (device_ip or tftp_port != 69) and not tftp:
        fail("--device-ip and --tftp-port go with --tftp")
    if poe_port_override and not chainload:
        fail("--poe-port goes with --chainload (with --power-cycle)")

    if chip and not xm_chip and _recovery_mode_or_exit(chip, output) == "usb":
        if tftp:
            fail(f"{chip} is dumped over USB; --tftp needs a U-Boot console")
        family = _usb_family(chip)
        if family == "grainmedia":
            from defib.grainmedia.cli import dump_flash as grainmedia_dump

            await _run_direct(output, grainmedia_dump(
                chip, output_file, size=size, partition=partition, wait=wait,
                usb_path=usb_path, power_cycle=power_cycle, output=output,
            ))
            return
        if family == "sigmastar":
            from defib.sigmastar.cli import dump_flash as sigmastar_dump

            await _run_direct(output, sigmastar_dump(
                chip, output_file, size=size, partition=partition, wait=wait,
                usb_path=usb_path, power_cycle=power_cycle, speed=i2c_speed, output=output,
            ))
            return
        await _dump_flash_usb_async(
            chip, output_file, partition, ddr, usbplug, loader,
            wait, usb_path, power_cycle, output,
        )
        return

    # Parse size
    flash_size = None
    if size:
        try:
            flash_size = parse_size(size)
        except ValueError:
            console.print(f"[red]Invalid size:[/red] {size}. Use e.g. 16MB, 128MB, 1GB, or a hex value.")
            raise typer.Exit(1)

    if output == "human":
        console.print("[bold]Flash Dump[/bold]")
        console.print(f"  Port: [cyan]{port}[/cyan]")
        console.print(f"  Output: [cyan]{output_file}[/cyan]")
        if flash_size:
            console.print(f"  Size: [cyan]{size_text(flash_size)}[/cyan]")
        else:
            console.print("  Size: [cyan]auto-detect[/cyan]")

    try:
        transport = await create_transport(normalize_port_name(port))
    except Exception as e:
        if output == "json":
            print(json_mod.dumps({"event": "error", "message": str(e)}))
        else:
            console.print(f"[red]Failed to open serial port:[/red] {e}")
        raise typer.Exit(2)

    def on_progress(done: int, total: int) -> None:
        if output == "json":
            print(json_mod.dumps({
                "event": "dump_progress", "bytes_done": done, "bytes_total": total,
            }), flush=True)
        elif output == "human":
            pct = done * 100 // total if total else 0
            mb_done = done / (1024 * 1024)
            mb_total = total / (1024 * 1024)
            console.print(f"\r  Progress: {mb_done:.1f}/{mb_total:.0f} MB ({pct}%)", end="")

    def on_log(msg: str) -> None:
        if output == "json":
            print(json_mod.dumps({"event": "log", "message": msg}), flush=True)
        else:
            # Escaped: U-Boot's text, such as "tftpput Address Size
            # [[hostIPaddr:]filename]", would otherwise lose what Rich
            # reads as markup.
            console.print(f"  {escape(msg)}")

    try:
        env: dict[str, str] = {}
        if chainload:
            env = await _xm_chainload(
                transport, chip, chainload, power_cycle, poe_port_override,
                on_log, output,
            )
        if tftp:
            bytes_dumped = await dump_flash_tftp(
                transport, output_file,
                server_ip=tftp, device_ip=device_ip or None, tftp_port=tftp_port,
                flash_size=flash_size, chip=chip, env=env,
                on_progress=on_progress, on_log=on_log,
            )
        else:
            bytes_dumped = await dump_flash(
                transport, output_file,
                flash_size=flash_size, chip=chip,
                on_progress=on_progress, on_log=on_log,
            )
        if output == "human":
            console.print(f"\n\n[green bold]Done![/green bold] {bytes_dumped} bytes saved to {output_file}")
        elif output == "json":
            print(json_mod.dumps({"event": "done", "bytes": bytes_dumped, "file": output_file}))
    except Exception as e:
        if output == "json":
            print(json_mod.dumps({"event": "error", "message": str(e)}))
        else:
            console.print(f"\n[red]Dump failed:[/red] {escape(str(e))}")
        raise typer.Exit(1)
    finally:
        await transport.close()


async def _xm_chainload(
    transport: Transport, chip: str, image_path: str, power_cycle: bool,
    poe_port: str, on_log: Callable[[str], None], output: str,
) -> dict[str, str]:
    """Bring a Xiongmai board from its stock U-Boot to OpenIPC's, in RAM.

    Returns the runtime environment the OpenIPC U-Boot should get (the
    board's own MAC instead of a random one).
    """
    from pathlib import Path

    from defib.vendors.xiongmai import XM_CHAINLOAD_ADDR, XiongmaiUBootBootstrap

    image = Path(image_path).read_bytes()
    if image[:4] != b"\x27\x05\x19\x56":
        raise RuntimeError(
            f"{image_path} is not a legacy uImage: the stock U-Boot starts it with bootm"
        )
    if power_cycle:
        from defib.power.factory import power_controller_from_env

        controller = power_controller_from_env()
        try:
            on_log(f"Power-cycling {poe_port or '(controller default)'}")
            await controller.power_cycle(poe_port)
        finally:
            await controller.close()

    bootstrap = XiongmaiUBootBootstrap(
        XM_CHAINLOAD_ADDR[chip.lower()], on_log=on_log,
    )
    result = await bootstrap.bootstrap(transport, image, filename=Path(image_path).name)
    if not result.recovery.success:
        raise RuntimeError(result.recovery.error or "chainload failed")
    if result.chainloaded:
        on_log("OpenIPC U-Boot running from RAM")
    return dict(result.preserved_env)


@app.command()
def tui() -> None:
    """Launch the interactive TUI for device recovery."""
    try:
        from defib.tui.app import run_tui
    except ImportError:
        import typer
        from rich.console import Console
        Console().print(
            "[red]Textual not installed.[/red] Install with: "
            "[cyan]uv pip install 'defib[tui]'[/cyan]"
        )
        raise typer.Exit(1)
    run_tui()


@app.command()
def network(
    file: str = typer.Option(..., "-f", "--file", help="Firmware file to serve via TFTP"),
    nic: str = typer.Option("", "--nic", help="Network interface (auto-detect if empty)"),
    ip: str = typer.Option("192.168.1.10", "--ip", help="Temporary IP to assign to NIC"),
    netmask: str = typer.Option("255.255.255.0", "--netmask", help="Subnet mask"),
    tftp_port: int = typer.Option(69, "--tftp-port", help="TFTP server port"),
    timeout: float = typer.Option(300.0, "--timeout", help="Max wait time for device (seconds)"),
    output: str = typer.Option("human", "--output", help="Output mode: human, json, quiet"),
    skip_ip: bool = typer.Option(False, "--skip-ip", help="Skip IP assignment (already configured)"),
) -> None:
    """Recover a device via network (TFTP). Requires root/admin for IP assignment."""
    import asyncio
    asyncio.run(_network_async(file, nic, ip, netmask, tftp_port, timeout, output, skip_ip))


async def _network_async(
    file: str,
    nic: str,
    ip: str,
    netmask: str,
    tftp_port: int,
    timeout: float,
    output: str,
    skip_ip: bool,
) -> None:
    import json as json_mod

    from rich.console import Console

    from defib.network.ip_manager import list_interfaces_async, temporary_ip
    from defib.network.tftp_server import start_tftp_server

    console = Console()

    # Load firmware
    try:
        firmware = open(file, "rb").read()
    except FileNotFoundError:
        if output == "json":
            print(json_mod.dumps({"event": "error", "message": f"File not found: {file}"}))
        else:
            console.print(f"[red]File not found:[/red] {file}")
        raise typer.Exit(1)

    if output == "human":
        console.print("[bold]Network Recovery Mode[/bold]")
        console.print(f"  Firmware: [cyan]{file}[/cyan] ({len(firmware)} bytes)")
        console.print(f"  TFTP port: [cyan]{tftp_port}[/cyan]")

    # Determine network interface
    if not nic:
        interfaces = await list_interfaces_async()
        if interfaces:
            nic = interfaces[0]
            if output == "human":
                console.print(f"  Auto-detected NIC: [cyan]{nic}[/cyan]")
        else:
            msg = "No network interfaces found. Specify --nic."
            if output == "json":
                print(json_mod.dumps({"event": "error", "message": msg}))
            else:
                console.print(f"[red]{msg}[/red]")
            raise typer.Exit(1)

    def on_tftp_progress(sent: int, total: int) -> None:
        if output == "json":
            print(json_mod.dumps({
                "event": "tftp_progress",
                "bytes_sent": sent,
                "bytes_total": total,
            }), flush=True)
        elif output == "human":
            pct = (sent / total * 100) if total > 0 else 0
            console.print(f"\r  TFTP: {sent}/{total} bytes ({pct:.0f}%)", end="")

    async def _run_with_ip() -> None:
        # Start TFTP server
        transport, protocol = await start_tftp_server(
            firmware,
            bind_addr=ip if not skip_ip else "0.0.0.0",
            port=tftp_port,
            on_progress=on_tftp_progress,
        )

        if output == "human":
            console.print(f"\n  TFTP server listening on [cyan]{ip}:{tftp_port}[/cyan]")
            console.print("  [yellow]Power-cycle the device now...[/yellow]\n")
        elif output == "json":
            print(json_mod.dumps({"event": "tftp_ready", "ip": ip, "port": tftp_port}))

        try:
            success = await protocol.wait_for_completion(timeout)
            if success:
                if output == "json":
                    print(json_mod.dumps({
                        "event": "done",
                        "success": True,
                        "bytes_sent": protocol.stats.bytes_sent,
                    }))
                elif output == "human":
                    console.print(f"\n\n[green bold]Transfer complete![/green bold] "
                                  f"({protocol.stats.bytes_sent} bytes)")
            else:
                if output == "json":
                    print(json_mod.dumps({"event": "done", "success": False, "error": "Timeout"}))
                elif output == "human":
                    console.print(f"\n\n[yellow]Timeout:[/yellow] No device connected within {timeout}s")
                raise typer.Exit(1)
        finally:
            transport.close()

    if skip_ip:
        await _run_with_ip()
    else:
        if output == "human":
            console.print(f"  Assigning [cyan]{ip}[/cyan] to [cyan]{nic}[/cyan]...")

        try:
            async with temporary_ip(nic, ip, netmask):
                if output == "human":
                    console.print("  [green]IP assigned successfully[/green]")
                await _run_with_ip()
        except Exception as e:
            if "Permission" in str(e) or "Operation not permitted" in str(e):
                msg = f"Permission denied. Run with sudo/admin: {e}"
            else:
                msg = f"Failed to assign IP: {e}"
            if output == "json":
                print(json_mod.dumps({"event": "error", "message": msg}))
            else:
                console.print(f"[red]{msg}[/red]")
            raise typer.Exit(1)


@app.command("list-interfaces")
def list_interfaces_cmd(
    output: str = typer.Option("human", "--output", help="Output mode: human, json"),
) -> None:
    """List available network interfaces."""
    import json as json_mod

    from rich.console import Console

    from defib.network.ip_manager import list_interfaces

    interfaces = list_interfaces()
    if output == "json":
        print(json_mod.dumps({"interfaces": interfaces}))
    else:
        console = Console()
        if interfaces:
            console.print("[bold]Network interfaces:[/bold]")
            for iface in interfaces:
                console.print(f"  [cyan]{iface}[/cyan]")
        else:
            console.print("[yellow]No network interfaces found[/yellow]")


agent_app = typer.Typer(help="Flash agent commands (fast binary protocol)")
app.add_typer(agent_app, name="agent")

from defib.cli.nand import nand_app  # noqa: E402 - sub-app registration

agent_app.add_typer(nand_app, name="nand")


def _agent_not_responding_message(chip: str, uboot_address: int | None = None) -> str:
    """Build the diagnostic shown when boot protocol uploads complete but the
    agent never sends READY.

    The single most common cause we've seen is a board-variant DDR mismatch:
    defib's per-chip DDR init (PRESTEP0/DDRSTEP0) is calibrated for one
    board, the bootrom faithfully jumps to the agent's load address, but
    DDR isn't actually backed there so the CPU fetches garbage and hangs
    silently with no UART output. The diagnostic surfaces the board-variant
    fix path first and falls back to the vendor-U-Boot loadx manual route.
    """
    from defib.profiles.loader import list_variants, parse_chip_variant

    base_chip, current_variant = parse_chip_variant(chip)
    variants = list_variants(base_chip)
    addr = f"0x{uboot_address:08x}" if uboot_address is not None else "<uboot_address>"

    lines = [
        "Boot-protocol upload completed but the agent never sent READY.",
        "",
        "Most common cause: the chip profile's DDR init (PRESTEP0/DDRSTEP0)",
        "doesn't match this board's DDR layout. The bootrom faithfully calls",
        f"the agent at {addr}, but DDR isn't backed there, so the CPU",
        "fetches garbage and hangs silently (no UART output).",
        "",
    ]
    suggested = [v for v in variants if v != current_variant]
    if suggested:
        lines.append(f"Known board variants for {base_chip}: {', '.join(variants)}")
        lines.append(f"  Try: defib agent upload -c {base_chip}:{suggested[0]} ...")
        lines.append("")
    elif variants:
        lines.append(
            f"You already specified variant '{current_variant}' — no other "
            f"variants are declared for {base_chip}."
        )
        lines.append("")
    else:
        lines.append(f"No board variants declared for {base_chip}.")
        lines.append("")

    lines.extend([
        "Manual workaround (vendor U-Boot must be intact in flash):",
        "  1. power-cycle the camera",
        "  2. hold Ctrl-C to break U-Boot autoboot",
        f"  3. at the U-Boot prompt: loady {addr}",
        "  4. YMODEM-send agent-<chip>.bin",
        f"  5. go {addr}",
    ])
    return "\n".join(lines)


@agent_app.command("upload")
def agent_upload(
    chip: str = typer.Option(..., "-c", "--chip", help="Chip model name"),
    port: str = typer.Option("/dev/ttyUSB0", "-p", "--port", help="Serial device (/dev/ttyUSB0), tcp://host:port, rfc2217://host:port, or socket:///path"),
    output: str = typer.Option("human", "--output", help="Output mode: human, json"),
    file: str | None = typer.Option(None, "-f", "--file", help="CV6xx: composite boot file (GSL+DDR+U-Boot), required. V500: U-Boot image whose header and DDR-init code carry the agent (gk7205v5x0 default to the OpenIPC u-boot-<chip>-nor.bin download; gk7206 has no published donor, so -f is required — pass the board's own boot partition). Ignored for other protocols"),
    power_cycle: bool = typer.Option(False, "--power-cycle", help="Auto power-cycle via configured controller (DEFIB_POWER_TYPE)"),
    poe_port_override: str = typer.Option("", "--poe-port", help="Explicit MikroTik ether port (e.g. ether3) — overrides comment-based auto-discovery. Requires --power-cycle."),
) -> None:
    """Upload flash agent to device via boot protocol (requires power-cycle)."""
    import asyncio
    asyncio.run(_agent_upload_async(chip, port, output, file, power_cycle, poe_port_override))


async def _agent_upload_async(
    chip: str, port: str, output: str,
    composite_path: str | None = None,
    power_cycle: bool = False,
    poe_port_override: str = "",
) -> None:
    import json as json_mod

    from rich.console import Console

    from defib.agent.client import (
        FlashAgentClient, agent_binary_help, get_agent_binary,
    )
    from defib.firmware import get_cached_path
    from defib.power.base import PowerControllerError
    from defib.profiles.loader import load_profile
    from defib.protocol.hisilicon_cv6xx import HiSiliconCV6xx
    from defib.protocol.hisilicon_standard import HiSiliconStandard
    from defib.protocol.hisilicon_v500 import HiSiliconV500
    from defib.protocol.registry import find_protocol
    from defib.recovery.events import ProgressEvent, Stage
    from defib.transport.serial_platform import (
        create_transport, normalize_port_name,
    )

    console = Console()

    # Find agent binary
    agent_path = get_agent_binary(chip)
    if not agent_path:
        # A bare "No agent binary for '<chip>'" reads as an unsupported chip,
        # which sent the reporter in OpenIPC/firmware#2381 looking for another
        # tool when the answer was that nothing had compiled it yet.
        msg = agent_binary_help(chip)
        if output == "json":
            print(json_mod.dumps({"event": "error", "message": msg}))
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(1)

    agent_data = agent_path.read_bytes()

    # Dispatch on protocol family. CV6xx fastboot expects a single
    # composite (GSL + DDR + U-Boot-shaped) blob — the agent ships in
    # place of the U-Boot section, wrapped in a 1024-byte header so the
    # bootrom jumps to LOAD_ADDR + 0x400 where the agent's first
    # instruction is linked.
    protocol_cls = find_protocol(chip)
    if protocol_cls is HiSiliconCV6xx:
        await _agent_upload_cv6xx(
            chip=chip,
            port=port,
            output=output,
            console=console,
            agent_path=agent_path,
            agent_data=agent_data,
            composite_path=composite_path,
            power_cycle=power_cycle,
        )
        return

    # V500 has no SPL stage and no profile: the agent replaces the boot code
    # of a V500 boot image, and the bootrom runs it after the image's own
    # DDR-init (aux) code.
    if protocol_cls is HiSiliconV500:
        await _agent_upload_v500(
            chip=chip,
            port=port,
            output=output,
            console=console,
            agent_path=agent_path,
            agent_data=agent_data,
            donor_path=composite_path,
            power_cycle=power_cycle,
            poe_port_override=poe_port_override,
        )
        return

    # HiSiliconStandard path — needs SoC profile for the SPL+agent
    # two-stage upload.
    profile = load_profile(chip)
    cached_fw = get_cached_path(chip)
    if not cached_fw:
        from defib.firmware import download_firmware
        if output == "human":
            console.print("Downloading U-Boot for SPL...")
        cached_fw = download_firmware(chip)
    # Pass the full U-Boot binary as spl_override; _send_spl detects the
    # actual SPL/u-boot boundary via LZMA/gzip signature scan and slices
    # accordingly. Pre-truncating to profile.spl_max_size hides the real
    # boundary on chips where the OpenIPC SPL is larger than the HiTool
    # reference (e.g. hi3516av200's SVB-enabled SPL is 0x6800, not 0x4F00).
    # If the profile (or board variant) ships a pre-built SPL blob, use
    # that instead — needed on boards where the OpenIPC SPL doesn't bring
    # DDR up (e.g. eMMC-equipped hi3516av300 cameras).
    if profile.spl_data is not None:
        spl_data = profile.spl_data
        spl_source = f"profile SPL_BLOB ({len(spl_data)} bytes)"
    else:
        spl_data = cached_fw.read_bytes()
        spl_source = f"full U-Boot ({len(spl_data)} bytes — boundary auto-detected)"

    power = None
    power_port = ""
    if power_cycle:
        from defib.power.factory import power_controller_from_env
        try:
            power = power_controller_from_env()
            power_port = await _resolve_power_port(power, port, poe_port_override)
        except Exception as e:
            if power is not None:
                await power.close()
            if output == "json":
                print(json_mod.dumps({"event": "error", "message": str(e)}))
            else:
                console.print(f"[red]Power controller error:[/red] {e}")
            raise typer.Exit(1)

    if output == "human":
        console.print(f"Agent: [cyan]{agent_path.name}[/cyan] ({len(agent_data)} bytes)")
        console.print(f"SPL: {spl_source}")
        if power is None:
            console.print("\n[yellow]Power-cycle the camera now![/yellow]\n")

    transport = await create_transport(normalize_port_name(port))
    if power is not None:
        _attach_power_transport(power, transport)
    protocol = HiSiliconStandard()
    protocol.set_profile(profile)

    def on_progress(e: ProgressEvent) -> None:
        if e.message:
            if output == "human":
                console.print(f"  {e.message}")
            elif output == "json":
                print(json_mod.dumps({"event": "progress", "message": e.message}), flush=True)

    if power is not None:
        # The bootrom's catch window is short, so flood 0xAA from the start.
        protocol.set_continuous_ack(True)

        def on_power_log(message: str) -> None:
            on_progress(ProgressEvent(
                stage=Stage.POWER_CYCLE, bytes_sent=0, bytes_total=1, message=message,
            ))

        try:
            hs = await _power_cycle_into_handshake(
                power, power_port, transport,
                lambda: protocol.handshake(transport, on_progress),
                on_power_log,
            )
        except PowerControllerError as e:
            if output == "json":
                print(json_mod.dumps({"event": "error", "message": f"Power cycle failed: {e}"}))
            else:
                console.print(f"[red]Power cycle failed:[/red] {e}")
            await transport.close()
            raise typer.Exit(1)
        finally:
            await power.close()
    else:
        hs = await protocol.handshake(transport, on_progress)
    if not hs.success:
        if output == "json":
            print(json_mod.dumps({"event": "error", "message": "Handshake failed"}))
        else:
            console.print("[red]Handshake failed[/red]")
        await transport.close()
        raise typer.Exit(1)

    result = await protocol.send_firmware(
        transport, agent_data, on_progress, spl_override=spl_data,
        payload_label="Agent",
    )
    if not result.success:
        if output == "json":
            print(json_mod.dumps({"event": "error", "message": result.error or "Upload failed"}))
        else:
            console.print(f"[red]Upload failed:[/red] {result.error}")
        await transport.close()
        raise typer.Exit(1)

    if output == "human":
        console.print("[green]Agent uploaded![/green] Waiting for READY...")

    # Wait for agent
    import asyncio as aio
    await transport.close()
    await aio.sleep(2)
    transport = await create_transport(normalize_port_name(port))

    client = FlashAgentClient(transport, chip)
    if await client.connect(timeout=10.0):
        info = await client.get_info()
        if output == "human":
            console.print("[green bold]Agent ready![/green bold]")
            console.print(f"  RAM: 0x{info.get('ram_base', 0):08x}")
            console.print(f"  Flash: {int(info.get('flash_size', 0)) // 1024}KB")
        elif output == "json":
            print(json_mod.dumps({"event": "ready", **info}))
    else:
        diag = _agent_not_responding_message(chip, profile.uboot_address)
        if output == "json":
            print(json_mod.dumps({
                "event": "error",
                "message": "Agent not responding",
                "diagnostic": diag,
            }))
        else:
            console.print("[red]Agent not responding[/red]")
            console.print(diag)
        raise typer.Exit(1)

    await transport.close()


async def _resolve_power_port(
    power: PowerController, serial_port: str, poe_port_override: str,
) -> str:
    """The controller port that powers the camera on ``serial_port``.

    Only RouterOS addresses ports by name: ``--poe-port`` wins, otherwise
    the interface whose comment names the device (``/dev/uart-<NAME>`` ->
    ``<NAME>``).  Single-outlet controllers ignore the port, so ``""``.
    """
    from pathlib import Path

    from defib.power.routeros import RouterOSController

    if not isinstance(power, RouterOSController):
        return ""
    if poe_port_override:
        return poe_port_override
    label = Path(serial_port).name.removeprefix("uart-")
    return await power.find_port_by_comment(label)


def _attach_power_transport(power: PowerController, transport: Transport) -> None:
    """Let Vectis pulse reset over the UART connection defib already holds."""
    from defib.power.vectis import VectisController
    from defib.transport.rfc2217 import Rfc2217Transport

    if isinstance(power, VectisController) and isinstance(transport, Rfc2217Transport):
        power.attach_transport(transport)


async def _power_cycle_into_handshake(
    power: PowerController,
    power_port: str,
    transport: Transport,
    start_handshake: Callable[[], Coroutine[Any, Any, HandshakeResult]],
    log: Callable[[str], None],
    off_duration: float = 3.0,
    handshake_timeout: float = 15.0,
    attempts: int = 2,
    proactive: bool = False,
) -> HandshakeResult:
    """Power the device off, start the handshake, then power it back on.

    The handshake starts while the device is still off: the running OS
    is dead by then, so nothing on the line can be mistaken for bootrom
    markers, and the blaster is already on the wire when the bootrom's
    catch window opens.  This holds however long the controller takes
    to answer ``power_on`` — cloud-backed relays can lag by seconds.

    Pulse-only controllers (``supports_independent_power`` False) cannot
    hold the device off, so the order follows RecoverySession: a
    ``proactive`` handshake (V500, CV6xx: the magic must already be on the
    wire when the bootrom wakes) starts before the pulse; a reactive one
    (HiSilicon standard, which counts 0x20 markers that a running OS could
    also print) starts after it.

    A handshake that does not complete within ``handshake_timeout`` is
    retried with a fresh power cycle, up to ``attempts`` times in all.
    Power-controller failures propagate as ``PowerControllerError``.
    """
    import asyncio

    from defib.recovery.events import HandshakeResult

    hs = HandshakeResult(success=False, message="no attempt made")
    for attempt in range(1, attempts + 1):
        suffix = f" (attempt {attempt}/{attempts})" if attempt > 1 else ""
        if power.supports_independent_power:
            log(f"Powering off via {power.name()}{suffix}...")
            await power.power_off(power_port)
            await asyncio.sleep(off_duration)
        pulse_first = not power.supports_independent_power and not proactive
        if pulse_first:
            log(f"Power-cycling via {power.name()}{suffix}...")
            await power.power_cycle(power_port)
        await transport.flush_input()
        task = asyncio.create_task(start_handshake())
        # Yield so the first frames reach the wire before power returns.
        await asyncio.sleep(0.05)
        try:
            if power.supports_independent_power:
                log("Powering on...")
                await power.power_on(power_port)
            elif not pulse_first:
                log(f"Power-cycling via {power.name()}{suffix}...")
                await power.power_cycle(power_port)
        except BaseException:
            task.cancel()
            try:
                await task
            except BaseException:
                pass
            raise
        try:
            hs = await asyncio.wait_for(task, timeout=handshake_timeout)
        except asyncio.TimeoutError:
            hs = HandshakeResult(
                success=False,
                message=f"no bootrom response within {handshake_timeout:.0f}s of power-on",
            )
        if hs.success:
            return hs
        log(f"Handshake failed: {hs.message}")
    return hs


# How long agent upload waits for a human to power-cycle a V500 board.
MANUAL_HANDSHAKE_TIMEOUT = 60.0


async def _agent_upload_v500(
    *,
    chip: str,
    port: str,
    output: str,
    console: Any,
    agent_path: Any,
    agent_data: bytes,
    donor_path: str | None,
    power_cycle: bool,
    poe_port_override: str = "",
) -> None:
    """Upload the agent to a V500-family SoC inside a donor boot image."""
    import asyncio
    import json as json_mod
    from pathlib import Path

    from defib.agent.client import FlashAgentClient
    from defib.firmware import download_v500_donor
    from defib.power.base import PowerControllerError
    from defib.protocol.hisilicon_v500 import (
        V500_AGENT_LOAD_ADDR, V500_BOOT_LOAD_ADDR, V500_CHIP_IDS,
        V500_PUBLISHED_DONORS, HiSiliconV500, v500_member, wrap_v500_payload,
    )
    from defib.recovery.events import ProgressEvent, Stage
    from defib.transport.serial_platform import (
        create_transport, normalize_port_name,
    )

    def fail(message: str) -> NoReturn:
        if output == "json":
            print(json_mod.dumps({"event": "error", "message": message}))
        else:
            console.print(f"[red]{message}[/red]")
        raise typer.Exit(1)

    member = v500_member(chip) or ""
    load_addr = V500_AGENT_LOAD_ADDR.get(member)
    boot_base = V500_BOOT_LOAD_ADDR.get(member)
    if load_addr is None or boot_base is None:
        fail(f"No V500 agent load address is known for '{chip}'.")
    if not donor_path and member not in V500_PUBLISHED_DONORS:
        fail(
            f"{chip} has no published OpenIPC donor image, so there is nothing to "
            f"download. Pass -f/--file pointing at the board's own boot partition "
            f"(e.g. its 16 MiB flash dump) to use as the V500 donor."
        )

    try:
        donor_file = Path(donor_path) if donor_path else download_v500_donor(chip)
        wrapped = wrap_v500_payload(
            donor_file.read_bytes(), agent_data, load_addr, boot_base,
        )
    except (OSError, ValueError, ConnectionError) as e:
        fail(f"Cannot build the V500 boot image: {e}")

    power = None
    power_port = ""
    if power_cycle:
        from defib.power.factory import power_controller_from_env
        try:
            power = power_controller_from_env()
            power_port = await _resolve_power_port(power, port, poe_port_override)
        except Exception as e:
            if power is not None:
                await power.close()
            fail(f"Power controller error: {e}")

    if output == "human":
        console.print(f"Agent: [cyan]{agent_path.name}[/cyan] ({len(agent_data)} bytes)")
        console.print(f"Boot image: [cyan]{donor_file.name}[/cyan] header + DDR init, "
                      f"{len(wrapped)} bytes with the agent")
        if power is None:
            console.print("\n[yellow]Power-cycle the camera now![/yellow]\n")

    def on_progress(e: ProgressEvent) -> None:
        if e.message:
            if output == "human":
                console.print(f"  {e.message}")
            elif output == "json":
                print(json_mod.dumps({"event": "progress", "message": e.message}), flush=True)

    try:
        transport = await create_transport(normalize_port_name(port))
    except Exception as e:
        if power is not None:
            await power.close()
        fail(f"Cannot open {port}: {e}")
    if power is not None:
        _attach_power_transport(power, transport)
    try:
        protocol = HiSiliconV500()
        if power is not None:
            def on_power_log(message: str) -> None:
                on_progress(ProgressEvent(
                    stage=Stage.POWER_CYCLE, bytes_sent=0, bytes_total=1, message=message,
                ))

            try:
                hs = await _power_cycle_into_handshake(
                    power, power_port, transport,
                    lambda: protocol.handshake(transport, on_progress),
                    on_power_log, proactive=True,
                )
            except PowerControllerError as e:
                fail(f"Power cycle failed: {e}")
            finally:
                await power.close()
        else:
            # Without a power controller nobody retries for us; give the
            # human a generous window, then report instead of hanging.
            try:
                hs = await asyncio.wait_for(
                    protocol.handshake(transport, on_progress),
                    timeout=MANUAL_HANDSHAKE_TIMEOUT,
                )
            except asyncio.TimeoutError:
                fail(f"No bootrom response within {MANUAL_HANDSHAKE_TIMEOUT:.0f}s")
        if not hs.success:
            fail("Handshake failed")

        # The donor's DDR init is per family member: a gk7205v500 image does
        # not bring up a V510's DDR, and then the agent just never answers.
        detected = V500_CHIP_IDS.get(hs.chip_id or 0)
        if detected and not donor_path and detected != v500_member(chip):
            fail(
                f"The board answered as a {detected.upper()} (chip ID "
                f"0x{hs.chip_id:08x}), not {chip}: its boot image carries the "
                f"wrong DDR init. Re-run with -c gk7205{detected}."
            )

        result = await protocol.send_firmware(transport, wrapped, on_progress, boot_base)
        if not result.success:
            fail(f"Upload failed: {result.error}")

        if output == "human":
            console.print("[green]Agent uploaded![/green] Waiting for READY...")

        client = FlashAgentClient(transport, chip)
        if not await client.connect(timeout=10.0):
            fail(
                "Agent not responding. The bootrom accepted the image, so the "
                "donor's DDR init or the boot entry is the suspect: try "
                "-f with the board's own U-Boot as the donor."
            )
        info = await client.get_info()
        if output == "human":
            console.print("[green bold]Agent ready![/green bold]")
            console.print(f"  RAM: 0x{info.get('ram_base', 0):08x}")
            console.print(f"  Flash: {int(info.get('flash_size', 0)) // 1024}KB")
        elif output == "json":
            print(json_mod.dumps({"event": "ready", **info}))
    finally:
        await transport.close()


async def _agent_upload_cv6xx(
    *,
    chip: str,
    port: str,
    output: str,
    console: Any,
    agent_path: Any,
    agent_data: bytes,
    composite_path: str | None,
    power_cycle: bool,
) -> None:
    """CV6xx fastboot agent upload — single-composite, no separate SPL."""
    import asyncio
    import json as json_mod

    from defib.agent.client import FlashAgentClient
    from defib.power.factory import power_controller_from_env
    from defib.power.vectis import VectisController
    from defib.protocol.hisilicon_cv6xx import (
        HiSiliconCV6xx, parse_cv6xx_boot, wrap_cv6xx_payload,
    )
    from defib.recovery.events import ProgressEvent
    from defib.transport.rfc2217 import Rfc2217Transport
    from defib.transport.serial_platform import (
        create_transport, normalize_port_name,
    )

    if not composite_path:
        msg = (
            f"CV6xx chip '{chip}' needs a composite boot file (GSL+DDR+U-Boot) "
            "to derive the bootrom-loadable header — pass it via -f/--file."
        )
        if output == "json":
            print(json_mod.dumps({"event": "error", "message": msg}))
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(2)

    composite = open(composite_path, "rb").read()
    try:
        parts = parse_cv6xx_boot(composite)
    except Exception as e:
        msg = f"Failed to parse composite '{composite_path}': {e}"
        if output == "json":
            print(json_mod.dumps({"event": "error", "message": msg}))
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(2)

    wrapped = wrap_cv6xx_payload(parts.uboot_data, agent_data)

    if output == "human":
        console.print(f"Agent: [cyan]{agent_path.name}[/cyan] ({len(agent_data)} bytes)")
        console.print(f"Composite: [cyan]{composite_path}[/cyan] ({len(composite)} bytes)")
        console.print(f"Wrapped payload: {len(wrapped)} bytes (1024 B header + agent)")

    power = power_controller_from_env() if power_cycle else None

    transport = await create_transport(normalize_port_name(port))
    if power is not None and isinstance(power, VectisController) and isinstance(transport, Rfc2217Transport):
        power.attach_transport(transport)

    protocol = HiSiliconCV6xx()

    def on_progress(e: ProgressEvent) -> None:
        if e.message:
            if output == "human":
                console.print(f"  {e.message}")
            elif output == "json":
                print(json_mod.dumps({"event": "progress", "message": e.message}), flush=True)

    # Spawn handshake before reset — same ordering as RecoverySession's
    # proactive-blast path (see #109).
    if output == "human" and power is not None:
        console.print(f"Power-cycling via {power.name()}...")
    elif output == "human":
        console.print("\n[yellow]Power-cycle the camera now![/yellow]\n")

    await transport.flush_input()
    hs_task = asyncio.create_task(protocol.handshake(transport, on_progress))
    if power is not None:
        await asyncio.sleep(0.05)
        try:
            await power.power_cycle("")
        except Exception as e:
            hs_task.cancel()
            try:
                await hs_task
            except BaseException:
                pass
            if output == "json":
                print(json_mod.dumps({"event": "error", "message": f"Power cycle failed: {e}"}))
            else:
                console.print(f"[red]Power cycle failed:[/red] {e}")
            await transport.close()
            raise typer.Exit(1)

    hs = await hs_task
    if not hs.success:
        if output == "json":
            print(json_mod.dumps({"event": "error", "message": "Handshake failed"}))
        else:
            console.print("[red]Handshake failed[/red]")
        await transport.close()
        raise typer.Exit(1)

    result = await protocol.send_firmware(
        transport, composite, on_progress, uboot_override=wrapped,
    )
    if not result.success:
        if output == "json":
            print(json_mod.dumps({"event": "error", "message": result.error or "Upload failed"}))
        else:
            console.print(f"[red]Upload failed:[/red] {result.error}")
        await transport.close()
        raise typer.Exit(1)

    if output == "human":
        console.print("[green]Agent uploaded![/green] Waiting for READY...")

    client = FlashAgentClient(transport, chip)
    ready = await client.connect(timeout=10.0)
    if ready:
        info = await client.get_info()
        if output == "human":
            console.print("[green bold]Agent ready![/green bold]")
            console.print(f"  RAM: 0x{info.get('ram_base', 0):08x}")
            console.print(f"  Flash: {int(info.get('flash_size', 0)) // 1024}KB")
        elif output == "json":
            print(json_mod.dumps({"event": "ready", **info}))
    else:
        if output == "json":
            print(json_mod.dumps({"event": "error", "message": "Agent not responding"}))
        else:
            console.print("[red]Agent not responding[/red]")
        await transport.close()
        raise typer.Exit(1)

    await transport.close()
    if power is not None:
        await power.close()


@agent_app.command("flash")
def agent_flash(
    chip: str = typer.Option(..., "-c", "--chip", help="Chip model name"),
    input_file: str = typer.Option(..., "-i", "--input", help="Firmware binary file"),
    port: str = typer.Option("/dev/ttyUSB0", "-p", "--port", help="Serial device (/dev/ttyUSB0), tcp://host:port, rfc2217://host:port, or socket:///path"),
    verify: bool = typer.Option(True, "--verify/--no-verify", help="CRC32 verify after write"),
    reboot: bool = typer.Option(True, "--reboot/--no-reboot", help="Reboot after flash"),
    output: str = typer.Option("human", "--output", help="Output mode: human, json"),
) -> None:
    """Flash firmware in one step: upload agent, write flash, verify, reboot.

    Power-cycle the camera when prompted. The command handles everything:
    boot protocol upload, high-speed UART, streaming flash write with 0xFF
    sector skip, CRC32 verification, and device reboot.
    """
    import asyncio
    asyncio.run(_agent_flash_async(chip, input_file, port, verify, reboot, output))


async def _agent_flash_async(
    chip: str, input_file: str, port: str,
    verify: bool, reboot_device: bool, output: str,
) -> None:
    import json as json_mod
    import time
    import zlib
    from pathlib import Path

    from rich.console import Console

    from defib.agent.client import (
        FlashAgentClient, agent_binary_help, get_agent_binary,
    )
    from defib.firmware import get_cached_path
    from defib.profiles.loader import load_profile
    from defib.protocol.hisilicon_standard import HiSiliconStandard
    from defib.recovery.events import ProgressEvent
    from defib.transport.serial_platform import (
        create_transport, normalize_port_name,
    )

    console = Console()

    # --- Load firmware file ---
    fw_path = Path(input_file)
    if not fw_path.exists():
        msg = f"Firmware file not found: {input_file}"
        if output == "json":
            print(json_mod.dumps({"event": "error", "message": msg}))
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(1)

    firmware = fw_path.read_bytes()
    fw_crc = zlib.crc32(firmware) & 0xFFFFFFFF

    # --- Find agent binary ---
    agent_path = get_agent_binary(chip)
    if not agent_path:
        # A bare "No agent binary for '<chip>'" reads as an unsupported chip,
        # which sent the reporter in OpenIPC/firmware#2381 looking for another
        # tool when the answer was that nothing had compiled it yet.
        msg = agent_binary_help(chip)
        if output == "json":
            print(json_mod.dumps({"event": "error", "message": msg}))
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(1)

    agent_data = agent_path.read_bytes()

    # --- Get SPL from cached U-Boot ---
    profile = load_profile(chip)
    cached_fw = get_cached_path(chip)
    if not cached_fw:
        from defib.firmware import download_firmware
        if output == "human":
            console.print("Downloading U-Boot for SPL...")
        cached_fw = download_firmware(chip)
    # Pass full u-boot; _send_spl detects the actual SPL boundary so chips
    # where OpenIPC SPL is larger than HiTool's profile_max (e.g. av200's
    # SVB-enabled SPL = 0x6800 vs profile_max = 0x4F00) get the right size.
    # If the profile (or board variant) ships a pre-built SPL blob, use
    # that instead — needed on boards where the OpenIPC SPL doesn't bring
    # DDR up (e.g. eMMC-equipped hi3516av300 cameras).
    if profile.spl_data is not None:
        spl_data = profile.spl_data
    else:
        spl_data = cached_fw.read_bytes()

    if output == "human":
        console.print(f"Firmware: [cyan]{fw_path.name}[/cyan] ({len(firmware)} bytes, CRC {fw_crc:#010x})")
        console.print(f"Agent: [cyan]{agent_path.name}[/cyan] ({len(agent_data)} bytes)")
        console.print("\n[yellow]Power-cycle the camera now![/yellow]\n")

    # --- Phase 1: Upload agent via boot protocol ---
    transport = await create_transport(normalize_port_name(port))
    protocol = HiSiliconStandard()
    protocol.set_profile(profile)

    def on_boot_progress(e: ProgressEvent) -> None:
        if e.message:
            if output == "human":
                console.print(f"  {e.message}")
            elif output == "json":
                print(json_mod.dumps({"event": "boot", "message": e.message}), flush=True)

    hs = await protocol.handshake(transport, on_boot_progress)
    if not hs.success:
        msg = "Handshake failed"
        if output == "json":
            print(json_mod.dumps({"event": "error", "message": msg}))
        else:
            console.print(f"[red]{msg}[/red]")
        await transport.close()
        raise typer.Exit(1)

    result = await protocol.send_firmware(
        transport, agent_data, on_boot_progress, spl_override=spl_data,
        payload_label="Agent",
    )
    if not result.success:
        msg = result.error or "Upload failed"
        if output == "json":
            print(json_mod.dumps({"event": "error", "message": msg}))
        else:
            console.print(f"[red]Upload failed:[/red] {msg}")
        await transport.close()
        raise typer.Exit(1)

    # --- Phase 2: Connect to agent ---
    import asyncio as aio
    await transport.close()
    await aio.sleep(2)
    transport = await create_transport(normalize_port_name(port))

    client = FlashAgentClient(transport, chip)
    if not await client.connect(timeout=10.0):
        diag = _agent_not_responding_message(chip, profile.uboot_address)
        if output == "json":
            print(json_mod.dumps({
                "event": "error",
                "message": "Agent not responding",
                "diagnostic": diag,
            }))
        else:
            console.print("[red]Agent not responding[/red]")
            console.print(diag)
        await transport.close()
        raise typer.Exit(1)

    info = await client.get_info()
    flash_size = int(info.get("flash_size", 0))

    if output == "human":
        console.print(f"[green]Agent ready![/green] Flash: {flash_size // 1024}KB")

    if flash_size > 0 and len(firmware) > flash_size:
        msg = f"Firmware ({len(firmware)} bytes) exceeds flash size ({flash_size} bytes)"
        if output == "json":
            print(json_mod.dumps({"event": "error", "message": msg}))
        else:
            console.print(f"[red]{msg}[/red]")
        await transport.close()
        raise typer.Exit(1)

    # --- Phase 3: Flash firmware ---
    if output == "human":
        console.print(f"Flashing {len(firmware)} bytes...")

    t0 = time.monotonic()
    last_pct = [0]

    def on_flash_progress(done: int, total: int) -> None:
        pct = done * 100 // total if total > 0 else 0
        if pct >= last_pct[0] + 5:
            elapsed = time.monotonic() - t0
            speed = done / elapsed if elapsed > 0 else 0
            if output == "human":
                print(f"\r  {pct}% ({done // 1024}KB / {total // 1024}KB) "
                      f"{speed:.0f} B/s", end="", flush=True)
            elif output == "json":
                print(json_mod.dumps({"event": "flash", "pct": pct, "speed": int(speed)}),
                      flush=True)
            last_pct[0] = pct

    ok = await client.write_flash(0, firmware, on_progress=on_flash_progress)
    elapsed = time.monotonic() - t0

    if output == "human":
        print()  # newline after progress
    if not ok:
        msg = f"Flash write failed after {elapsed:.1f}s"
        if output == "json":
            print(json_mod.dumps({"event": "error", "message": msg}))
        else:
            console.print(f"[red]{msg}[/red]")
        await transport.close()
        raise typer.Exit(1)

    speed = len(firmware) / elapsed if elapsed > 0 else 0
    if output == "human":
        console.print(f"  Written in {elapsed:.1f}s ({speed:.0f} B/s)")

    # --- Phase 4: Verify ---
    if verify:
        if output == "human":
            console.print("  Verifying CRC32...")
        dev_crc = await client.crc32(client.flash_mem, len(firmware))
        match = dev_crc == fw_crc
        if output == "human":
            if match:
                console.print(f"  CRC32: [green]OK[/green] ({fw_crc:#010x})")
            else:
                console.print(f"  CRC32: [red]MISMATCH[/red] (device {dev_crc:#010x} != {fw_crc:#010x})")
        if not match:
            await transport.close()
            raise typer.Exit(1)

    # --- Phase 5: Reboot ---
    if reboot_device:
        if output == "human":
            console.print("  Rebooting...")
        await client.reboot()

    if output == "human":
        console.print(f"\n[green bold]Done![/green bold] Firmware flashed in {elapsed:.0f}s")
    elif output == "json":
        print(json_mod.dumps({
            "event": "done",
            "bytes": len(firmware),
            "elapsed": round(elapsed, 1),
            "speed": int(speed),
            "verified": verify,
            "rebooted": reboot_device,
        }))

    await transport.close()


@agent_app.command("info")
def agent_info(
    port: str = typer.Option("/dev/ttyUSB0", "-p", "--port", help="Serial device (/dev/ttyUSB0), tcp://host:port, rfc2217://host:port, or socket:///path"),
    output: str = typer.Option("human", "--output", help="Output mode: human, json"),
) -> None:
    """Query info from a running flash agent."""
    import asyncio
    asyncio.run(_agent_info_async(port, output))


async def _agent_info_async(port: str, output: str) -> None:
    import json as json_mod

    from rich.console import Console

    from defib.agent.client import FlashAgentClient
    from defib.transport.serial_platform import (
        create_transport, normalize_port_name,
    )

    console = Console()
    transport = await create_transport(normalize_port_name(port))
    client = FlashAgentClient(transport)

    if not await client.connect(timeout=5.0):
        if output == "json":
            print(json_mod.dumps({"event": "error", "message": "Agent not responding"}))
        else:
            console.print("[red]Agent not responding.[/red] Upload agent first with 'defib agent upload'.")
        await transport.close()
        raise typer.Exit(1)

    info = await client.get_info()
    await transport.close()

    if output == "json":
        print(json_mod.dumps(info))
    else:
        console.print("[bold]Flash Agent Info[/bold]")
        console.print(f"  JEDEC ID:    {info.get('jedec_id', 'unknown')}")
        console.print(f"  Flash size:  {int(info.get('flash_size', 0)) // 1024} KB")
        console.print(f"  RAM base:    0x{int(info.get('ram_base', 0)):08x}")
        console.print(f"  Sector size: {int(info.get('sector_size', 0)) // 1024} KB")
        if "agent_version" in info:
            caps = int(info.get("capabilities", 0))
            cap_names = []
            cap_map = [
                (1 << 0, "flash_stream"), (1 << 1, "sector_bitmap"),
                (1 << 2, "page_skip"), (1 << 3, "set_baud"),
                (1 << 4, "reboot"), (1 << 5, "selfupdate"),
                (1 << 6, "scan"), (1 << 7, "membw"),
            ]
            for bit, name in cap_map:
                if caps & bit:
                    cap_names.append(name)
            console.print(f"  Agent ver:   {info['agent_version']}")
            console.print(f"  Capabilities: {', '.join(cap_names) or 'none'}")


@agent_app.command("read")
def agent_read(
    port: str = typer.Option("/dev/ttyUSB0", "-p", "--port", help="Serial device (/dev/ttyUSB0), tcp://host:port, rfc2217://host:port, or socket:///path"),
    addr: str = typer.Option(None, "-a", "--addr", help="Start address (hex, default: agent-reported flash base, typically 0x14000000)"),
    size: str = typer.Option(None, "-s", "--size", help="Size in bytes (or 1KB, 16MB, etc; default: auto-detect)"),
    output_file: str = typer.Option("flash_dump.bin", "-o", "--output", help="Output binary file"),
    verify: bool = typer.Option(True, "--verify/--no-verify", help="CRC32 verify after read"),
    output: str = typer.Option("human", "--output-mode", help="Output mode: human, json"),
) -> None:
    """Read memory from device via flash agent."""
    import asyncio
    asyncio.run(_agent_read_async(port, addr, size, output_file, verify, output))


async def _agent_read_async(
    port: str, addr_str: str | None, size_str: str | None, output_file: str, verify: bool, output: str,
) -> None:
    import json as json_mod
    import time
    import zlib

    from rich.console import Console

    from defib.agent.client import FlashAgentClient
    from defib.transport.serial_platform import (
        create_transport, normalize_port_name,
    )

    console = Console()

    transport = await create_transport(normalize_port_name(port))
    client = FlashAgentClient(transport)
    if not await client.connect(timeout=5.0):
        console.print("[red]Agent not responding[/red]")
        await transport.close()
        raise typer.Exit(1)

    # Default to full flash dump when address/size not specified
    if addr_str is None or size_str is None:
        info = await client.get_info()
        if not info:
            console.print("[red]Failed to get device info[/red]")
            await transport.close()
            raise typer.Exit(1)

    address = int(addr_str, 0) if addr_str is not None else client.flash_mem
    size = _parse_size(size_str) if size_str is not None else int(info["flash_size"])

    if output == "human":
        console.print(f"Reading 0x{address:08x} + {size} bytes...")

    t0 = time.time()
    data = await client.read_memory(address, size, on_progress=lambda d, t: (
        print(f"\r  {d}/{t} ({d*100//t}%)", end="", flush=True) if output == "human" else None
    ))
    elapsed = time.time() - t0

    from pathlib import Path
    Path(output_file).write_bytes(data)

    speed = len(data) / elapsed if elapsed > 0 else 0
    if output == "human":
        console.print(f"\n  {len(data)} bytes in {elapsed:.1f}s ({speed:.0f} B/s)")

    if verify and len(data) > 0:
        local_crc = zlib.crc32(data) & 0xFFFFFFFF
        device_crc = await client.crc32(address, len(data))
        match = local_crc == device_crc
        if output == "human":
            console.print(f"  CRC32: {'[green]OK[/green]' if match else '[red]MISMATCH[/red]'}")
        if not match:
            await transport.close()
            raise typer.Exit(1)

    if output == "human":
        console.print(f"[green]Saved:[/green] {output_file}")
    elif output == "json":
        print(json_mod.dumps({"file": output_file, "bytes": len(data), "speed": speed}))

    await transport.close()


@agent_app.command("write")
def agent_write(
    port: str = typer.Option("/dev/ttyUSB0", "-p", "--port", help="Serial device (/dev/ttyUSB0), tcp://host:port, rfc2217://host:port, or socket:///path"),
    addr: str = typer.Option("0x14000000", "-a", "--addr", help="Start address (hex, default: flash base)"),
    input_file: str = typer.Option(..., "-i", "--input", help="Input binary file"),
    verify: bool = typer.Option(True, "--verify/--no-verify", help="CRC32 verify after write"),
    output: str = typer.Option("human", "--output", help="Output mode: human, json"),
) -> None:
    """Write data to device memory via flash agent."""
    import asyncio
    asyncio.run(_agent_write_async(port, addr, input_file, verify, output))


async def _agent_write_async(
    port: str, addr_str: str, input_file: str, verify: bool, output: str,
) -> None:
    import json as json_mod
    import time

    from rich.console import Console

    from defib.agent.client import FlashAgentClient
    from defib.transport.serial_platform import (
        create_transport, normalize_port_name,
    )

    console = Console()
    address = int(addr_str, 0)
    data = open(input_file, "rb").read()

    transport = await create_transport(normalize_port_name(port))
    client = FlashAgentClient(transport)
    if not await client.connect(timeout=5.0):
        console.print("[red]Agent not responding[/red]")
        await transport.close()
        raise typer.Exit(1)

    if output == "human":
        console.print(f"Writing {len(data)} bytes to 0x{address:08x}...")

    t0 = time.time()
    ok = await client.write_memory(address, data, on_progress=lambda d, t: (
        print(f"\r  {d}/{t} ({d*100//t}%)", end="", flush=True) if output == "human" else None
    ))
    elapsed = time.time() - t0

    if not ok:
        if output == "human":
            console.print("\n[red]Write failed[/red]")
        await transport.close()
        raise typer.Exit(1)

    speed = len(data) / elapsed if elapsed > 0 else 0
    if output == "human":
        console.print(f"\n  {len(data)} bytes in {elapsed:.1f}s ({speed:.0f} B/s)")

    if verify:
        match = await client.verify(address, data)
        if output == "human":
            console.print(f"  CRC32: {'[green]OK[/green]' if match else '[red]MISMATCH[/red]'}")
        if not match:
            await transport.close()
            raise typer.Exit(1)

    if output == "human":
        console.print("[green]Write complete[/green]")
    elif output == "json":
        print(json_mod.dumps({"bytes": len(data), "speed": speed, "verified": verify}))

    await transport.close()


@agent_app.command("scan")
def agent_scan(
    port: str = typer.Option("/dev/ttyUSB0", "-p", "--port", help="Serial device (/dev/ttyUSB0), tcp://host:port, rfc2217://host:port, or socket:///path"),
    output_file: str = typer.Option("", "-o", "--output", help="Save recoverable data to file (bad sectors filled with 0xFF)"),
    output: str = typer.Option("human", "--output-mode", help="Output mode: human, json"),
) -> None:
    """Scan flash health sector-by-sector (flash doctor)."""
    import asyncio
    asyncio.run(_agent_scan_async(port, output_file, output))


async def _agent_scan_async(port: str, output_file: str, output: str) -> None:
    import json as json_mod
    import time

    from rich.console import Console
    from rich.live import Live
    from rich.text import Text

    from defib.agent.client import (
        FlashAgentClient,
        ScanResult,
        SectorResult,
        SectorStatus,
    )
    from defib.transport.serial_platform import (
        create_transport, normalize_port_name,
    )

    console = Console()
    transport = await create_transport(normalize_port_name(port))
    client = FlashAgentClient(transport)

    if not await client.connect(timeout=5.0):
        console.print("[red]Agent not responding[/red]")
        await transport.close()
        raise typer.Exit(1)

    info = await client.get_info()
    flash_size = int(info.get("flash_size", 0))
    sector_size = int(info.get("sector_size", 0x10000))
    num_sectors = flash_size // sector_size if sector_size else 0

    if num_sectors == 0:
        console.print("[red]Could not detect flash[/red]")
        await transport.close()
        raise typer.Exit(1)

    # Status display mapping: (char, rich style)
    STATUS_DISPLAY = {
        SectorStatus.GOOD:           ("=", "green"),
        SectorStatus.EMPTY:          (".", "dim"),
        SectorStatus.STUCK_ZERO:     ("X", "red bold"),
        SectorStatus.STUCK_PATTERN:  ("X", "red bold"),
        SectorStatus.UNSTABLE:       ("?", "yellow"),
        SectorStatus.READ_ERROR:     ("!", "red"),
    }
    COLS = 16  # sectors per row

    sector_chars: list[tuple[str, str]] = [(" ", "dim")] * num_sectors
    scanned_count = 0
    t0 = time.time()

    def build_map() -> Text:
        text = Text()
        text.append("Flash Doctor", style="bold")
        text.append(f" — {flash_size // 1024}KB ({num_sectors} sectors x {sector_size // 1024}KB)\n\n")
        rows = (num_sectors + COLS - 1) // COLS
        for row in range(rows):
            addr = row * COLS * sector_size
            text.append(f"  0x{addr:06X} ", style="dim")
            for col in range(COLS):
                idx = row * COLS + col
                if idx >= num_sectors:
                    break
                ch, style = sector_chars[idx]
                text.append("[", style="dim")
                text.append(ch, style=style)
                text.append("]", style="dim")
            text.append("\n")
        text.append("\n  Legend: ")
        text.append("[=]", style="green")
        text.append(" Good  ")
        text.append("[.]", style="dim")
        text.append(" Empty  ")
        text.append("[X]", style="red bold")
        text.append(" Dead  ")
        text.append("[?]", style="yellow")
        text.append(" Unstable  ")
        text.append("[!]", style="red")
        text.append(" Error\n")

        elapsed = time.time() - t0
        text.append(f"  Scanned: {scanned_count}/{num_sectors}")
        if scanned_count > 0 and scanned_count < num_sectors:
            rate = scanned_count / elapsed
            eta = (num_sectors - scanned_count) / rate if rate > 0 else 0
            text.append(f"  ({elapsed:.1f}s elapsed, ~{eta:.0f}s remaining)")
        elif scanned_count == num_sectors:
            text.append(f"  ({elapsed:.1f}s)")
        text.append("\n")
        return text

    def on_sector(result: SectorResult) -> None:
        nonlocal scanned_count
        sector_chars[result.index] = STATUS_DISPLAY.get(
            result.status, ("?", "red"))
        scanned_count = result.index + 1

    scan_result: ScanResult
    if output == "human":
        console.print()
        with Live(build_map(), console=console, refresh_per_second=8) as live:
            def on_sector_live(r: SectorResult) -> None:
                on_sector(r)
                live.update(build_map())

            scan_result = await client.scan_flash(on_sector=on_sector_live)
            live.update(build_map())  # final refresh
    else:
        scan_result = await client.scan_flash(on_sector=on_sector)

    elapsed = time.time() - t0

    if output == "human":
        console.print()
        console.print("[bold]Scan Summary[/bold]")
        console.print(f"  Total sectors:  {scan_result.total}")
        console.print(f"  [green]Good:[/green]          {len(scan_result.good)}")
        console.print(f"  [dim]Empty:[/dim]         {len(scan_result.empty)}")
        console.print(f"  [yellow]Unstable:[/yellow]      {len(scan_result.unstable)}")
        console.print(f"  [red]Bad/Dead:[/red]      {len(scan_result.bad)}")
        console.print(f"  Time:           {elapsed:.1f}s")

        if scan_result.bad:
            console.print("\n[red bold]Bad sectors:[/red bold]")
            for s in scan_result.bad:
                console.print(f"  Sector {s.index:3d}: 0x{s.address:06X} — {s.status.name}")
        if scan_result.unstable:
            console.print("\n[yellow bold]Unstable sectors:[/yellow bold]")
            for s in scan_result.unstable:
                console.print(f"  Sector {s.index:3d}: 0x{s.address:06X} — CRC 0x{s.crc32:08X}")

        if not scan_result.bad and not scan_result.unstable:
            console.print("\n[green bold]Flash is healthy![/green bold]")

    elif output == "json":
        print(json_mod.dumps({
            "flash_size": scan_result.flash_size,
            "sector_size": scan_result.sector_size,
            "total": scan_result.total,
            "good": len(scan_result.good),
            "empty": len(scan_result.empty),
            "unstable": len(scan_result.unstable),
            "bad": len(scan_result.bad),
            "elapsed_s": round(elapsed, 1),
            "sectors": [
                {"index": s.index, "address": f"0x{s.address:06X}",
                 "status": s.status.name, "crc32": f"0x{s.crc32:08X}"}
                for s in scan_result.sectors
            ],
        }))

    # Optional: dump recoverable data
    if output_file:
        if output == "human":
            console.print(f"\nDumping recoverable data to [cyan]{output_file}[/cyan]...")

        recoverable = bytearray()
        readable_sectors = [
            s for s in scan_result.sectors
            if s.status in (SectorStatus.GOOD, SectorStatus.UNSTABLE)
        ]

        for i, sector in enumerate(scan_result.sectors):
            if sector.status in (SectorStatus.GOOD, SectorStatus.UNSTABLE):
                flash_base = client.flash_mem
                data = await client.read_memory(
                    flash_base + sector.address, sector_size, fast=True,
                )
                recoverable.extend(data)
                if output == "human":
                    done = sum(1 for s in scan_result.sectors[:i + 1]
                               if s.status in (SectorStatus.GOOD, SectorStatus.UNSTABLE))
                    console.print(
                        f"\r  Reading sector {done}/{len(readable_sectors)}...",
                        end="",
                    )
            else:
                recoverable.extend(b"\xFF" * sector_size)

        from pathlib import Path
        Path(output_file).write_bytes(recoverable)
        if output == "human":
            console.print(f"\n[green]Saved:[/green] {output_file} ({len(recoverable)} bytes)")

    await transport.close()


@agent_app.command("membw")
def agent_membw(
    port: str = typer.Option("/dev/ttyUSB0", "-p", "--port", help="Serial device (/dev/ttyUSB0), tcp://host:port, rfc2217://host:port, or socket:///path"),
    size: str = typer.Option("4MB", "-s", "--size", help="Buffer size per iteration (e.g. 4MB, 1024KB)"),
    iters: int = typer.Option(8, "-n", "--iters", help="Iterations per op (max 256)"),
    addr: str = typer.Option("0", "-a", "--addr", help="Base address in DDR (hex; 0 = agent picks)"),
    output: str = typer.Option("human", "--output", help="Output mode: human, json"),
) -> None:
    """Measure DDR memory bandwidth via the bare-metal agent.

    Tests memset / read-scan / memcpy throughput against a scratch DDR
    region. Useful for isolating "DDR fabric" from "Linux software stack"
    when comparing firmwares (e.g. OpenIPC vs vendor U-Boot on the same
    silicon). ARMv7 chips only (V4/V5/V6 family).
    """
    import asyncio
    asyncio.run(_agent_membw_async(port, size, iters, addr, output))


async def _agent_membw_async(
    port: str, size_str: str, iters: int, addr_str: str, output: str,
) -> None:
    import json as json_mod

    from rich.console import Console

    from defib.agent.client import FlashAgentClient
    from defib.transport.serial_platform import (
        create_transport, normalize_port_name,
    )

    console = Console()
    size_bytes = _parse_size(size_str)
    addr = int(addr_str, 0)

    transport = await create_transport(normalize_port_name(port))
    client = FlashAgentClient(transport)

    if not await client.connect(timeout=5.0):
        if output == "json":
            print(json_mod.dumps({"event": "error", "message": "Agent not responding"}))
        else:
            console.print("[red]Agent not responding.[/red] Upload agent first with 'defib agent upload'.")
        await transport.close()
        raise typer.Exit(1)

    try:
        result = await client.membw(size_bytes=size_bytes, iters=iters, addr=addr)
    except RuntimeError as e:
        if output == "json":
            print(json_mod.dumps({"event": "error", "message": str(e)}))
        else:
            console.print(f"[red]membw failed:[/red] {e}")
        await transport.close()
        raise typer.Exit(1)

    await transport.close()

    _print_membw(console, result, output)


def _print_membw(console, result, output: str) -> None:  # type: ignore[no-untyped-def]
    import json as json_mod

    def _record(ticks: int, write_amp: int = 1) -> dict[str, float | int | None]:
        return {
            "ticks": ticks,
            "cycles_per_byte": result.cycles_per_byte(ticks, write_amp),
            "mbps": result.mbps(ticks, write_amp),
        }

    if output == "json":
        print(json_mod.dumps({
            "addr": result.addr,
            "size_bytes": result.size_bytes,
            "iters": result.iters,
            "timer_hz": result.timer_hz,
            "memset": _record(result.memset_ticks),
            "read":   _record(result.read_ticks),
            "memcpy": _record(result.memcpy_ticks, write_amp=2),
        }))
        return

    console.print(
        f"[bold]DDR bandwidth[/bold] @ 0x{result.addr:08x} "
        f"({result.size_bytes >> 20} MiB × {result.iters} iters"
        + (f", CCNT={result.timer_hz / 1e6:.1f} MHz" if result.timer_hz else "")
        + ")"
    )

    def line(label: str, ticks: int, write_amp: int = 1) -> None:
        cpb = result.cycles_per_byte(ticks, write_amp)
        mb = result.mbps(ticks, write_amp)
        mbs = f"[cyan]{mb:7.1f}[/cyan] MB/s" if mb is not None else "    n/a    "
        console.print(
            f"  {label:<7}: {mbs}  ({cpb:6.3f} cyc/B, {ticks:>10} ticks)"
        )

    line("memset", result.memset_ticks)
    line("read",   result.read_ticks)
    line("memcpy", result.memcpy_ticks, write_amp=2)
    if result.timer_hz == 0:
        console.print(
            "[yellow]CNTFRQ not initialised by boot stage — MB/s unavailable. "
            "Compare cycles/byte across firmwares (CPU-clock-invariant).[/yellow]"
        )


def _parse_size(s: str) -> int:
    """Parse size string like '16MB', '4096', '0x1000'."""
    s = s.strip().upper()
    multipliers = {"KB": 1024, "MB": 1024 * 1024, "GB": 1024 * 1024 * 1024}
    for suffix, mult in multipliers.items():
        if s.endswith(suffix):
            return int(s[:-len(suffix)]) * mult
    return int(s, 0)


@app.command()
def install(
    chip: str = typer.Option(..., "-c", "--chip", help="Chip or chip:U-Boot variant"),
    firmware: str = typer.Option(
        ..., "--firmware", help="OpenIPC firmware tarball (.tgz)"
    ),
    uboot: str = typer.Option(
        "", "--uboot",
        help="Explicit U-Boot artifact override",
    ),
    port: str = typer.Option("/dev/ttyUSB0", "-p", "--port", help="Serial device (/dev/ttyUSB0), tcp://host:port, rfc2217://host:port, or socket:///path"),
    power_cycle: bool = typer.Option(False, "--power-cycle", help="Auto power-cycle via the controller selected by DEFIB_POWER_TYPE"),
    poe_port_override: str = typer.Option("", "--poe-port", help="Explicit MikroTik ether port (e.g. ether3) — overrides comment-based auto-discovery. Requires --power-cycle."),
    nic: str = typer.Option("", "--nic", help="Network interface for TFTP (auto-detect if empty)"),
    host_ip: str = typer.Option("192.168.1.10", "--host-ip", help="IP to assign to host NIC for TFTP"),
    device_ip: str = typer.Option("192.168.1.20", "--device-ip", help="IP for camera in U-Boot"),
    tftp_port: int = typer.Option(69, "--tftp-port", help="TFTP server port"),
    nor_size: int = typer.Option(
        0, "--nor-size",
        help="NOR size override in MB; 0 auto-detects from U-Boot",
    ),
    nand: bool = typer.Option(
        False, "--nand",
        help=(
            "Use NAND flash instead of NOR. hi3516ev200/ev300, hi3518ev300, "
            "hi3516dv200, gk7205v500/v510/v530 and hi3519dv500 get the UBI "
            "layout (768k boot, 256k env, rest ubi): u-boot-<chip>-nand.bin "
            "(u-boot-hi3519dv500-<variant>-nand.bin) plus the package's "
            "rootfs.ubifs.<board> in a rootfs UBI volume (or an older "
            "package's rootfs.ubi.<board>, written raw); it carries the kernel."
        ),
    ),
    wipe_env: bool = typer.Option(
        False,
        "--wipe-env",
        help=(
            "Erase the persistent U-Boot environment when the env stage runs. "
            "Required for the env stage on registered stock-U-Boot migrations; "
            "their captured factory ethaddr is restored."
        ),
    ),
    wipe_rootfs_data: bool = typer.Option(
        False,
        "--wipe-rootfs-data",
        help=(
            "Erase and CRC-verify the persistent rootfs_data overlay on NOR. "
            "Generic installs preserve it unless this flag is given; with exact "
            "--stage selection include --stage rootfs-data. Registered stock-U-Boot "
            "migrations keep their existing migration behavior."
        ),
    ),
    final_reset: bool = typer.Option(
        True,
        "--final-reset/--no-final-reset",
        help=(
            "Reset into OpenIPC when installation completes; "
            "use --no-final-reset to leave the device at the U-Boot prompt."
        ),
    ),
    stage: list[str] | None = typer.Option(
        None,
        "--stage",
        help=(
            "Run only the named install stage; repeat for combinations. "
            "Stages: uboot, kernel, rootfs, rootfs-data, env, reset. "
            "With --stage, reset runs only when explicitly selected."
        ),
    ),
    skip_stage: list[str] | None = typer.Option(
        None,
        "--skip-stage",
        help=(
            "Skip a named stage from the normal production install; repeat as needed. "
            "Cannot be combined with --stage."
        ),
    ),
    tftp_via: str = typer.Option(
        "auto", "--tftp-via",
        help="Where the camera fetches firmware from: "
             "'host' (defib starts a host-side TFTP server — needs sudo/port-69), "
             "'pod' (stage files in the rack pod's PSRAM and serve from the pod's "
             "192.168.1.1 — no host setup, requires DEFIB_POWER_TYPE=rack), "
             "'auto' (pod when power=rack, else host).",
    ),
    usb_path: str = typer.Option("", "--usb-path", help="GM8126, SigmaStar: pin to one physical USB port path (e.g. 1-4.2)"),
    wait: float = typer.Option(30.0, "--wait", help="GM8126, SigmaStar: seconds to wait for the USB device"),
    i2c_speed: int = typer.Option(400, "--i2c-speed", help="SigmaStar: I2C clock in kHz, 400 or 100 (for long or poor wires)"),
    output: str = typer.Option("human", "--output", help="Output mode: human, json"),
    debug: bool = typer.Option(False, "-d", "--debug", help="Enable debug logging"),
) -> None:
    """Install OpenIPC, including vendor-U-Boot bootstrap when registered."""
    import asyncio

    from defib.install import InstallRequest, run_install

    request = InstallRequest(
        chip=chip,
        firmware_path=firmware,
        uboot_path=uboot,
        port=port,
        power_cycle=power_cycle,
        poe_port_override=poe_port_override,
        nic=nic,
        host_ip=host_ip,
        device_ip=device_ip,
        tftp_port=tftp_port,
        nor_size=nor_size,
        nand=nand,
        wipe_env=wipe_env,
        wipe_rootfs_data=wipe_rootfs_data,
        final_reset=final_reset,
        stages=tuple(stage or ()),
        skip_stages=tuple(skip_stage or ()),
        tftp_via=tftp_via,
        output=output,
        debug=debug,
        usb_path=usb_path,
        usb_wait=wait,
        i2c_speed=i2c_speed,
    )
    asyncio.run(run_install(request))


@app.command()
def restore(
    chip: str = typer.Option(..., "-c", "--chip", help="Chip model name"),
    dump: str = typer.Option(..., "-i", "--input", help="Flash dump file or directory of mtdN files"),
    port: str = typer.Option("/dev/ttyUSB0", "-p", "--port", help="Serial device (/dev/ttyUSB0), tcp://host:port, rfc2217://host:port, or socket:///path"),
    uboot: str = typer.Option("", "--uboot", help="U-Boot binary to load (auto-downloads if omitted)"),
    flash_type: str = typer.Option("auto", "--flash-type", help="Flash type: auto, nor, nand, emmc"),
    mtdparts: str = typer.Option("", "--mtdparts", help="NAND partition layout (e.g. hinand:1M(boot),4M(kernel),8M(rootfs),...)"),
    host_ip: str = typer.Option("", "--host-ip", help="Host IP for TFTP (auto-detect if empty)"),
    device_ip: str = typer.Option("", "--device-ip", help="Device IP in U-Boot"),
    nic: str = typer.Option("", "--nic", help="Network interface for TFTP"),
    power_cycle: bool = typer.Option(False, "--power-cycle", help="Auto power-cycle via the controller selected by DEFIB_POWER_TYPE"),
    poe_port_override: str = typer.Option("", "--poe-port", help="Explicit MikroTik ether port (e.g. ether3) — overrides comment-based auto-discovery. Requires --power-cycle."),
    tftp_via: str = typer.Option(
        "auto", "--tftp-via",
        help="Where the camera fetches partitions from: "
             "'host' (defib starts a host-side TFTP server — needs sudo/port-69), "
             "'pod' (stage in the rack pod's PSRAM and serve from 192.168.1.1 — "
             "no host setup, requires DEFIB_POWER_TYPE=rack), "
             "'auto' (pod when power=rack, else host).",
    ),
    usb_path: str = typer.Option("", "--usb-path", help="GM8126, SigmaStar: pin to one physical USB port path (e.g. 1-4.2)"),
    wait: float = typer.Option(30.0, "--wait", help="GM8126, SigmaStar: seconds to wait for the USB device"),
    i2c_speed: int = typer.Option(400, "--i2c-speed", help="SigmaStar: I2C clock in kHz, 400 or 100 (for long or poor wires)"),
    output: str = typer.Option("human", "--output", help="Output mode: human, json"),
    debug: bool = typer.Option(False, "-d", "--debug", help="Enable debug logging"),
) -> None:
    """Restore a flash dump to a device.

    Loads U-Boot to RAM via boot protocol, then uses TFTP to transfer
    partition data and U-Boot commands to write it to flash.

    GM8126 is written over its USB updater, and SigmaStar through a CH347T on
    the console pins: the input is one whole-chip dump, and -p and the network
    options are not consulted.

    The input can be a directory of mtdN files (from a previous dump)
    or a single binary file to write to the entire flash.

    Examples:
        defib restore -c hi3516av200 -i /path/to/dump/ -p /dev/ttyUSB0 --power-cycle
        defib restore -c hi3516ev300 -i flash.bin -p /dev/ttyUSB0 --flash-type nor
        defib restore -c hi3516ev300 -i dump/ -p rack://10.216.128.69 --power-cycle
    """
    import asyncio
    asyncio.run(_restore_async(
        chip, dump, port, uboot, flash_type, mtdparts, host_ip, device_ip, nic,
        power_cycle, poe_port_override, tftp_via, output, debug,
        usb_path, wait, i2c_speed,
    ))


async def _restore_async(
    chip: str, dump: str, port: str, uboot_path: str, flash_type: str,
    mtdparts_arg: str, host_ip: str, device_ip: str, nic: str, power_cycle: bool,
    poe_port_override: str, tftp_via: str, output: str, debug: bool,
    usb_path: str = "", wait: float = 30.0, i2c_speed: int = 400,
) -> None:
    import json as json_mod
    import logging
    from pathlib import Path

    from rich.console import Console

    family = _usb_family(chip) if _recovery_mode_or_exit(chip, output) == "usb" else ""
    if family == "grainmedia":
        from defib.grainmedia.cli import restore as grainmedia_restore

        await _run_direct(output, grainmedia_restore(
            chip, dump, wait=wait, usb_path=usb_path, power_cycle=power_cycle,
            poe_port=poe_port_override, output=output,
        ))
        return
    if family == "sigmastar":
        from defib.sigmastar.cli import restore as sigmastar_restore

        await _run_direct(output, sigmastar_restore(
            chip, dump, wait=wait, usb_path=usb_path, power_cycle=power_cycle,
            poe_port=poe_port_override, speed=i2c_speed, output=output,
        ))
        return

    from defib.flashdump import get_ram_staging_addr, send_command
    from defib.recovery.events import LogEvent, ProgressEvent
    from defib.recovery.session import RecoverySession
    from defib.transport.serial_platform import create_transport, normalize_port_name

    console = Console()

    if debug:
        logging.basicConfig(level=logging.DEBUG)
    else:
        logging.basicConfig(level=logging.INFO)

    # --- Resolve input: directory of mtdN files or single binary ---
    dump_path = Path(dump)
    partitions: list[tuple[str, bytes]] = []  # (name, data)

    if dump_path.is_dir():
        # Find mtdN files sorted by number
        mtd_files = sorted(dump_path.glob("mtd*"), key=lambda p: int(''.join(c for c in p.name if c.isdigit()) or '0'))
        if not mtd_files:
            console.print(f"[red]No mtd files found in {dump}[/red]")
            raise typer.Exit(1)
        for f in mtd_files:
            partitions.append((f.name, f.read_bytes()))
    elif dump_path.is_file():
        raw = dump_path.read_bytes()
        if raw[:4] == b"---\n":
            # ipctool backup format: YAML header + null + [4-byte LE len + data]*
            import re as _re
            import struct as _struct

            null_pos = raw.index(b"\x00")
            yaml_text = raw[:null_pos].decode("utf-8", errors="replace")

            # Extract mtdparts from YAML if not provided via --mtdparts
            if not mtdparts_arg:
                # Parse partition names and sizes
                yaml_parts = _re.findall(
                    r"name: (\w+)\n\s+size: (0x[0-9a-fA-F]+)", yaml_text
                )
                if yaml_parts:
                    mtd_defs = []
                    for pname, size_hex in yaml_parts:
                        sz = int(size_hex, 16)
                        if sz % (1024 * 1024) == 0:
                            mtd_defs.append(f"{sz // (1024 * 1024)}M({pname})")
                        else:
                            mtd_defs.append(f"{sz // 1024}k({pname})")
                    # Last partition fills remainder
                    last_name = yaml_parts[-1][0]
                    mtd_defs[-1] = f"-({last_name})"
                    # Detect NAND device name from YAML
                    nand_match = _re.search(r"type: (nand|nor)", yaml_text)
                    nand_name = "hinand" if nand_match and nand_match.group(1) == "nand" else "hi_sfc"
                    mtdparts_arg = f"{nand_name}:{','.join(mtd_defs)}"
                    if output == "human":
                        console.print(f"  mtdparts from backup: [dim]{mtdparts_arg[:70]}[/dim]")

            # Extract data blocks
            pos = null_pos + 1
            block_num = 0
            while pos + 4 <= len(raw):
                block_len = _struct.unpack("<I", raw[pos:pos + 4])[0]
                pos += 4
                if pos + block_len > len(raw):
                    break
                partitions.append((f"mtd{block_num}", raw[pos:pos + block_len]))
                pos += block_len
                block_num += 1

            if output == "human":
                console.print(f"  ipctool backup: {block_num} partitions from [cyan]{dump_path.name}[/cyan]")
        else:
            partitions.append(("flash", raw))
    else:
        console.print(f"[red]Not found: {dump}[/red]")
        raise typer.Exit(1)

    total_bytes = sum(len(d) for _, d in partitions)
    if output == "human":
        console.print("[bold]Flash Restore[/bold]")
        console.print(f"  Chip: [cyan]{chip}[/cyan]")
        console.print(f"  Port: [cyan]{port}[/cyan]")
        console.print(f"  Partitions: {len(partitions)} ({total_bytes // 1024 // 1024}MB total)")
        for name, data in partitions:
            console.print(f"    {name}: {len(data) // 1024}KB")

    # --- Resolve U-Boot binary ---
    if not uboot_path:
        from defib.firmware import get_cached_path, download_firmware, has_firmware
        # SoCs with per-flash-type U-Boot builds need the NAND build to drive
        # NAND; anything other than an explicit --flash-type nand gets NOR.
        uboot_flash_type = "nand" if flash_type.lower() == "nand" else "nor"
        from defib.firmware import uses_per_flash_type_uboot
        if (
            flash_type.lower() == "auto"
            and uses_per_flash_type_uboot(chip)
            and output == "human"
        ):
            console.print(
                f"  [yellow]{chip} publishes separate NOR and NAND U-Boot builds; "
                "using NOR. Pass --flash-type nand for a NAND camera.[/yellow]"
            )
        if has_firmware(chip, uboot_flash_type):
            cached = get_cached_path(chip, uboot_flash_type)
            if not cached:
                if output == "human":
                    console.print(f"  Downloading U-Boot for [cyan]{chip}[/cyan]...")
                cached = download_firmware(chip, flash_type=uboot_flash_type)
            uboot_path = str(cached)
        else:
            console.print(f"[red]No U-Boot for '{chip}'. Specify --uboot.[/red]")
            raise typer.Exit(1)

    if output == "human":
        console.print(f"  U-Boot: [cyan]{Path(uboot_path).name}[/cyan]")

    # --- Resolve network ---
    if not host_ip:
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            host_ip = s.getsockname()[0]
        except Exception:
            host_ip = "192.168.1.10"
        finally:
            s.close()

    if not device_ip:
        # Use .55 on the same subnet
        parts = host_ip.rsplit(".", 1)
        device_ip = f"{parts[0]}.55"

    if output == "human":
        console.print(f"  Host IP: [cyan]{host_ip}[/cyan]")
        console.print(f"  Device IP: [cyan]{device_ip}[/cyan]")

    # --- Power controller ---
    power_controller = None
    poe_port = None
    if power_cycle:
        from defib.power.factory import power_controller_from_env
        from defib.power.rack import RackController
        from defib.power.routeros import RouterOSController
        try:
            power_controller = power_controller_from_env()
        except Exception as e:
            console.print(f"[red]Power controller error:[/red] {e}")
            raise typer.Exit(1)

        # restore on local UART needs independent power_off/power_on so
        # the host can start the boot-ROM frame-blast on a quiet line
        # and then trigger power-on. RouterOSController exposes that.
        # RackController is fine too — its `fastboot` endpoint does the
        # whole power-cycle + handshake on the pod locally, so we don't
        # need the host-side frame-blast race at all.
        if not isinstance(power_controller, (RouterOSController, RackController)):
            console.print(
                f"[red]restore requires a controller that supports independent "
                f"power_off/power_on (RouterOS) or pod-side fastboot (RackController); "
                f"{power_controller.name()!r} doesn't. "
                f"Use --power-cycle with DEFIB_POWER_TYPE=routeros|rack, "
                f"or run restore without --power-cycle and cycle power manually."
                f"[/red]"
            )
            await power_controller.close()
            raise typer.Exit(1)

        if isinstance(power_controller, RouterOSController):
            if poe_port_override:
                poe_port = poe_port_override
                if output == "human":
                    console.print(f"  PoE: [cyan]{poe_port}[/cyan] (explicit)")
            else:
                port_basename = Path(port).name
                device_label = port_basename.removeprefix("uart-") if port_basename.startswith("uart-") else port_basename
                try:
                    poe_port = await power_controller.find_port_by_comment(device_label)
                except Exception as e:
                    console.print(f"[red]PoE port discovery failed:[/red] {e}")
                    if power_controller:
                        await power_controller.close()
                    raise typer.Exit(1)

                if output == "human":
                    console.print(f"  PoE: [cyan]{poe_port}[/cyan]")
        else:
            # Rack: pod-side fastboot handles its own power-cycle.  Empty
            # string here signals "automated power available" to downstream
            # code paths (same convention as Vectis in install/burn).
            poe_port = ""
            if output == "human":
                console.print(f"  Power: [cyan]{power_controller.name()}[/cyan]")

    # --- Phase 1: Burn U-Boot to RAM ---
    if output == "human":
        console.print("\n[bold yellow]Phase 1: Loading U-Boot to RAM[/bold yellow]")

    from defib.power.rack import RackController
    use_rack_fastboot = isinstance(power_controller, RackController)

    def on_progress(e: ProgressEvent) -> None:
        if output == "human" and e.message:
            console.print(f"  {e.message}")

    def on_log(e: LogEvent) -> None:
        if output == "human" and e.level != "debug":
            console.print(f"  {e.message}")

    if use_rack_fastboot:
        # Pod-side fastboot: the rack pod owns UART exclusively for the
        # upload, so we open `transport` only after it returns.  Handles
        # its own power-cycle internally.
        from defib.recovery.rack_fastboot import run_rack_fastboot
        assert isinstance(power_controller, RackController)
        if output == "human":
            console.print("  Pod-side fastboot in progress…")
        uboot_bytes = Path(uboot_path).read_bytes()
        result = await run_rack_fastboot(power_controller, chip, uboot_bytes)
        if not result.success:
            console.print(f"[red]Burn failed:[/red] {result.error}")
            if power_controller:
                await power_controller.close()
            raise typer.Exit(1)
        transport = await create_transport(normalize_port_name(port))
    else:
        # RouterOS frame-blast: power off → open serial on a quiet line →
        # start session.run (frame-blast loop starts) → power on.
        if power_controller and poe_port:
            import asyncio as _aio
            from defib.power.routeros import RouterOSController
            assert isinstance(power_controller, RouterOSController)
            if output == "human":
                console.print("  Powering off...")
            power_controller._saved_poe_out[poe_port] = "forced-on"
            await power_controller.power_off(poe_port)
            await _aio.sleep(3)
            if output == "human":
                console.print("  Device off, opening serial...")

        transport = await create_transport(normalize_port_name(port))
        await transport.flush_input()

        # Don't pass power controller to session — it would call power_cycle
        # which doesn't work on an already-off port. We handle power-on below.
        session = RecoverySession(
            chip=chip, firmware_path=uboot_path,
        )

        if power_controller and poe_port:
            import asyncio as _aio
            session_task = _aio.create_task(
                session.run(transport, on_progress=on_progress, on_log=on_log)
            )
            await _aio.sleep(0.5)  # let frame-blast start
            if output == "human":
                console.print("  Powering on...")
            from defib.power.routeros import RouterOSController
            assert isinstance(power_controller, RouterOSController)
            await power_controller.power_on(poe_port)
            result = await session_task
        else:
            result = await session.run(transport, on_progress=on_progress, on_log=on_log)

        if not result.success:
            console.print(f"[red]Burn failed:[/red] {result.error}")
            await transport.close()
            if power_controller:
                await power_controller.close()
            raise typer.Exit(1)

    if output == "human":
        console.print(f"  [green]U-Boot loaded ({result.elapsed_ms:.0f}ms)[/green]")

    # --- Phase 2: Detect mode (download_process or shell) ---
    if output == "human":
        console.print("\n[bold yellow]Phase 2: Detecting U-Boot mode[/bold yellow]")

    import time as _time
    buf = bytearray()
    start = _time.monotonic()
    download_mode = False

    while _time.monotonic() - start < 15:
        await transport.write(b"\x03")
        try:
            data = await transport.read(256, timeout=0.2)
            buf.extend(data)
            text = buf.decode("ascii", errors="replace")
            if "start download process" in text:
                download_mode = True
                break
            if "hisilicon #" in text or "OpenIPC #" in text or "\n=> " in text:
                break
        except Exception:
            pass

    if download_mode:
        if output == "human":
            console.print("  [cyan]Download command mode[/cyan]")
        from defib.protocol.download_cmd import DownloadCommandClient
        client = DownloadCommandClient(transport)
        send_cmd = client.send_command

        async def _send(cmd: str, timeout: float = 60.0) -> str:
            ok, out = await send_cmd(cmd, timeout=timeout)
            if not ok and output == "human":
                console.print(f"  [yellow]Warning: {cmd} → ERROR[/yellow]")
            return out
    else:
        if output == "human":
            console.print("  [cyan]U-Boot shell mode[/cyan]")

        async def _send(cmd: str, timeout: float = 60.0) -> str:
            # Flash erases and writes are echo-verified (#148); a line that
            # never echoes back intact, or a console that does not return to
            # its prompt, ends the restore here, with the port closed.
            from defib.transport.base import TransportError

            try:
                return await send_command(transport, cmd, timeout=timeout, wait_for="# ")
            except TransportError as exc:
                message = f"U-Boot console failed while running {cmd!r}: {exc}"
                if output == "json":
                    print(json_mod.dumps({"event": "error", "message": message}))
                else:
                    console.print(f"[red]{message}[/red]")
                await transport.close()
                if power_controller:
                    await power_controller.close()
                raise typer.Exit(1) from exc

    # --- Phase 3: Detect flash type ---
    if output == "human":
        console.print("\n[bold yellow]Phase 3: Detecting flash[/bold yellow]")

    detected_flash = flash_type
    if flash_type == "auto":
        # Try NAND first, then NOR, then eMMC
        resp = await _send("nand info", timeout=10)
        if "device" in resp.lower() and "error" not in resp.lower():
            detected_flash = "nand"
        else:
            resp = await _send("sf probe 0", timeout=10)
            if "error" not in resp.lower() and "fail" not in resp.lower():
                detected_flash = "nor"
            else:
                resp = await _send("mmc dev 0", timeout=10)
                if "error" not in resp.lower():
                    detected_flash = "emmc"
                else:
                    console.print("[red]Could not detect flash type. Use --flash-type.[/red]")
                    await transport.close()
                    raise typer.Exit(1)

    if output == "human":
        console.print(f"  Flash type: [cyan]{detected_flash}[/cyan]")

    # --- Phase 4: Configure networking ---
    if output == "human":
        console.print("\n[bold yellow]Phase 4: Network setup[/bold yellow]")

    # Pick TFTP backend — same logic as install.  When --tftp-via=auto
    # (default), pod when power=rack, host otherwise.  Pod path means
    # the camera reaches the pod over its own LAN at 192.168.1.1 and
    # we use a camera-side IP from that subnet.
    use_pod_tftp = (
        tftp_via == "pod"
        or (tftp_via == "auto" and isinstance(power_controller, RackController))
    )
    if tftp_via == "pod" and not isinstance(power_controller, RackController):
        console.print(
            "[red]--tftp-via pod requires DEFIB_POWER_TYPE=rack[/red] "
            "(no rack pod to host TFTP)."
        )
        await transport.close()
        raise typer.Exit(1)

    # Auto-fallback: if the pod's PSRAM can't fit the dump, drop to
    # host TFTP rather than OOMing mid-stage.  Explicit --tftp-via=pod
    # stays strict.
    if use_pod_tftp and tftp_via == "auto":
        assert isinstance(power_controller, RackController)
        total_bytes = sum(len(d) for _, d in partitions)
        fits, pod_stats = await power_controller.psram_can_fit(total_bytes)
        if not fits:
            _raw = pod_stats.get("psram_largest_free_block", 0)
            largest = int(_raw) if isinstance(_raw, (int, float)) else 0
            if output == "human":
                console.print(
                    f"  [yellow]Pod PSRAM has {largest // 1024} KB contiguous free, "
                    f"need {total_bytes // 1024} KB for this dump — falling back "
                    f"to host TFTP.[/yellow]"
                )
            use_pod_tftp = False

    if use_pod_tftp:
        # Override host_ip + device_ip so they live on the pod's camera-
        # side subnet — the host_ip auto-detect picks something on the
        # WiFi-uplink subnet (e.g. 10.216.128.x) which the camera can't
        # reach.
        serverip = "192.168.1.1"
        device_ip = "192.168.1.20"
    else:
        serverip = host_ip

    await _send(f"setenv ipaddr {device_ip}")
    await _send(f"setenv serverip {serverip}")

    # Retry ping — PHY may need time to establish link
    import asyncio as _asyncio
    ping_ok = False
    for attempt in range(5):
        resp = await _send(f"ping {serverip}", timeout=15)
        if "is alive" in resp:
            ping_ok = True
            if output == "human":
                console.print(f"  [green]Network OK[/green] (attempt {attempt + 1})")
            break
        if output == "human":
            console.print(f"  Ping attempt {attempt + 1}/5 failed, retrying...")
        await _asyncio.sleep(3)

    if not ping_ok:
        console.print("[red]Network not available. Check ethernet connection.[/red]")
        await transport.close()
        raise typer.Exit(1)

    # --- Phase 5: TFTP + write each partition ---
    if output == "human":
        console.print("\n[bold yellow]Phase 5: Writing flash[/bold yellow]")

    tftp_files = {name: data for name, data in partitions}

    from contextlib import AsyncExitStack
    _tftp_stack = AsyncExitStack()
    await _tftp_stack.__aenter__()
    tftp_proto = None  # only host path uses this for UBI replacement

    if use_pod_tftp:
        assert isinstance(power_controller, RackController)
        _rack_for_close = power_controller

        # Wipe anything still staged from a prior aborted run BEFORE we
        # try to allocate — PSRAM is bounded and a leftover 4 MB rootfs
        # will OOM the next stage at 256 KB headroom.
        await power_controller.tftp_clear()

        async def _aclose_pod_tftp() -> None:
            try:
                await _rack_for_close.tftp_clear()
            except Exception:
                pass

        # Register cleanup BEFORE staging — so even a mid-stage OOM
        # still triggers cleanup on AsyncExitStack exit.
        _tftp_stack.push_async_callback(_aclose_pod_tftp)

        if output == "human":
            console.print(
                f"  [cyan]Staging {sum(len(d) for d in tftp_files.values()) // 1024} KB "
                f"in pod PSRAM via POST /tftp/<name>...[/cyan]"
            )
        for _name, _data in tftp_files.items():
            await power_controller.tftp_put(_name, _data, timeout=180.0)

        async def _replace_in_tftp(name: str, data: bytes) -> None:
            await _rack_for_close.tftp_put(name, data, timeout=180.0)

        if output == "human":
            console.print("  [green]Pod TFTP ready on 192.168.1.1:69[/green]")
    else:
        from defib.network.tftp_server import start_tftp_server
        tftp_transport, tftp_proto = await start_tftp_server(
            files=tftp_files, bind_addr=host_ip, port=69, done_count=len(partitions),
        )
        _tftp_stack.callback(tftp_transport.close)

        async def _replace_in_tftp(name: str, data: bytes) -> None:
            tftp_proto._files[name] = data
    try:

        # DRAM starts at 0x40000000 on ev200-era parts; a fixed 0x82000000
        # there points the TFTP load and every flash write at no memory.
        ram_addr = get_ram_staging_addr(chip)
        offset = 0
        ubi_partmap: dict[int, tuple[str, int, int]] | None = None
    
        # Write boot partition (offset 0) LAST — setenv/network commands during
        # restore cause U-Boot to save env to NAND within the boot area, so
        # writing boot last overwrites any env corruption.
        write_order = list(enumerate(partitions))
        boot_parts = [(i, p) for i, p in write_order if i == 0 or p[0] in ("mtd0", "boot")]
        other_parts = [(i, p) for i, p in write_order if (i, p) not in boot_parts]
        write_order = other_parts + boot_parts
    
        # Pre-compute partition offsets from mtdparts if available, else from data sizes
        _part_offsets: dict[int, int] = {}
        if mtdparts_arg and detected_flash == "nand":
            import re as _re_off
            _pstr = mtdparts_arg.split(":", 1)[1] if ":" in mtdparts_arg else mtdparts_arg
            _cur = 0
            for _i, _pd in enumerate(_pstr.split(",")):
                _part_offsets[_i] = _cur
                _fm = _re_off.match(r"-\(", _pd.strip())
                if _fm:
                    break  # fill remainder — no more offsets to compute
                _pm = _re_off.match(r"([\d]+)([kKmM]?)", _pd.strip())
                if _pm:
                    _sz = int(_pm.group(1))
                    _u = _pm.group(2).upper()
                    if _u == "M":
                        _sz *= 1024 * 1024
                    elif _u == "K":
                        _sz *= 1024
                    _cur += _sz
            # Fill remaining indices from cumulative
            for _i in range(len(partitions)):
                if _i not in _part_offsets:
                    _part_offsets[_i] = _cur
        else:
            _off = 0
            for i, (_, pdata) in enumerate(partitions):
                _part_offsets[i] = _off
                _off += len(pdata)
    
        for part_idx, (name, data) in write_order:
            # Pad to page alignment for NAND (2KB pages)
            page = 2048 if detected_flash == "nand" else 1
            write_size = ((len(data) + page - 1) // page) * page
    
            # Use real partition offset from mtdparts if available, else from sequential order
            if ubi_partmap is not None and part_idx in ubi_partmap:
                _, real_offset, _ = ubi_partmap[part_idx]
                offset = real_offset
            else:
                offset = _part_offsets[part_idx]
    
            if output == "human":
                console.print(
                    f"\n  [bold]{name}[/bold]: {len(data) // 1024}KB → "
                    f"0x{offset:X}"
                )
    
            t0 = _time.monotonic()
    
            # Detect partition type before TFTP
            # Raw UBI images (UBI# magic) must be converted to UBIFS first —
            # nand write of raw UBI corrupts UBIFS due to bad block shifting.
            from defib.ubi import extract_ubifs as _extract_ubifs, is_ubi_image as _is_ubi
    
            is_ubifs = (
                detected_flash == "nand"
                and len(data) >= 4
                and data[:4] == b"\x31\x18\x10\x06"  # UBIFS superblock
            )
            if detected_flash == "nand" and len(data) >= 4 and _is_ubi(data):
                if output == "human":
                    console.print("    Raw UBI image → extracting UBIFS volume data")
                data = _extract_ubifs(data)
                is_ubifs = True
                if output == "human":
                    console.print(f"    Extracted {len(data)} bytes of UBIFS")
                # Update TFTP file — works for both host (dict reassignment)
                # and pod (HTTP repost) via the unified _replace_in_tftp hook.
                await _replace_in_tftp(name, data)
                write_size = ((len(data) + page - 1) // page) * page
    
            if detected_flash == "nand" and is_ubifs:
                # UBI-aware write: let UBI handle bad block mapping
                if output == "human":
                    console.print("    UBI partition detected")
    
                # Need mtdids + mtdparts for ubi commands.
                # Parse NAND partition layout from bootargs or use default.
                if ubi_partmap is None:
                    import re as _re
                    mtdparts_val = None
    
                    # Use --mtdparts if provided
                    if mtdparts_arg:
                        mtdparts_val = mtdparts_arg
                    else:
                        # Try bootargs (look for NAND device like hinand)
                        resp = await _send("printenv bootargs", timeout=5)
                        m = _re.search(r"mtdparts=(hinand:[\S]+)", resp)
                        if not m:
                            resp = await _send("printenv mtdparts", timeout=5)
                            m = _re.search(r"mtdparts=(hinand:[\S]+)", resp)
                        if m:
                            mtdparts_val = m.group(1)
    
                    if not mtdparts_val:
                        if output == "human":
                            console.print("    [red]Cannot determine NAND partition layout for UBI.[/red]")
                            console.print("    [red]Use --mtdparts to specify it.[/red]")
                        continue
    
                    nand_name = mtdparts_val.split(":")[0]
                    await _send(f"setenv mtdids nand0={nand_name}")
                    await _send(f"setenv mtdparts mtdparts={mtdparts_val}")
                    await _send("mtdparts")
                    if output == "human":
                        console.print(f"    mtdparts: {mtdparts_val[:70]}")
    
                    # Parse partition offsets and sizes
                    ubi_partmap = {}
                    part_str = mtdparts_val.split(":", 1)[1]
                    cur_off = 0
                    for i, pdef in enumerate(part_str.split(",")):
                        pdef_s = pdef.strip()
                        # Handle "-(name)" fill-remainder syntax
                        fm = _re.match(r"-\((\w+)\)", pdef_s)
                        if fm:
                            ubi_partmap[i] = (fm.group(1), cur_off, 0)
                            continue
                        pm = _re.match(r"([\d]+[kKmM]?)\((\w+)\)", pdef_s)
                        if not pm:
                            continue
                        sz_str, pname = pm.group(1), pm.group(2)
                        if sz_str.upper().endswith("M"):
                            sz = int(sz_str[:-1]) * 1024 * 1024
                        elif sz_str.upper().endswith("K"):
                            sz = int(sz_str[:-1]) * 1024
                        else:
                            sz = int(sz_str)
                        ubi_partmap[i] = (pname, cur_off, sz)
                        cur_off += sz
    
                # Find the real NAND offset for this partition
                part_idx = [i for i, (n, d) in enumerate(partitions) if n == name][0]
                if part_idx in ubi_partmap:
                    real_name, real_off, real_sz = ubi_partmap[part_idx]
                    vol_name = real_name  # kernel mounts by name (e.g. "ubi0:rootfs")
                    if real_sz == 0:
                        real_sz = 0x8000000 - real_off  # fill to end of 128MB
    
                    # TFTP → erase → ubi part → ubi create → ubi write
                    # TFTP must be FIRST — ubi operations allocate memory that
                    # conflicts with TFTP's network stack on constrained U-Boot.
                    resp = await _send(f"tftpboot 0x{ram_addr:x} {name}", timeout=120)
                    if "unknown command" in resp.lower():
                        resp = await _send(f"tftp 0x{ram_addr:x} {name}", timeout=120)
                    if "done" not in resp.lower() and "bytes transferred" not in resp.lower():
                        if output == "human":
                            console.print("    [red]TFTP failed[/red]")
                        continue
                    if output == "human":
                        console.print("    TFTP OK")
    
                    if output == "human":
                        console.print(f"    Erasing 0x{real_off:X}+0x{real_sz:X}...")
                    await _send(f"nand erase 0x{real_off:x} 0x{real_sz:x}", timeout=120)
                    if output == "human":
                        console.print(f"    UBI format {real_name}...")
                    await _send(f"ubi part {real_name}", timeout=120)
                    # Use all available space so UBIFS has room for runtime writes
                    await _send(f"ubi create {vol_name}", timeout=60)
                    resp = await _send(f"ubi write 0x{ram_addr:x} {vol_name} 0x{len(data):x}", timeout=300)
                    if "error" in resp.lower() or "cannot" in resp.lower():
                        if output == "human":
                            console.print(f"    [red]ubi write failed: {resp.strip()[-80:]}[/red]")
                else:
                    if output == "human":
                        console.print(f"    [red]Partition {name} not in mtdparts[/red]")
                    continue
    
            else:
                # Non-UBI: TFTP first, then raw write
                resp = await _send(f"tftpboot 0x{ram_addr:x} {name}", timeout=120)
                if "unknown command" in resp.lower():
                    resp = await _send(f"tftp 0x{ram_addr:x} {name}", timeout=120)
                if "done" not in resp.lower() and "bytes transferred" not in resp.lower():
                    if output == "human":
                        console.print("    [red]TFTP failed[/red]")
                    continue
                if output == "human":
                    console.print("    TFTP OK")
    
                if detected_flash == "nand":
                    erase_size = ((len(data) + 0x1FFFF) // 0x20000) * 0x20000
                    await _send(f"nand erase 0x{offset:x} 0x{erase_size:x}", timeout=120)
                    await _send(f"nand write 0x{ram_addr:x} 0x{offset:x} 0x{write_size:x}", timeout=120)
                elif detected_flash == "nor":
                    erase_size = ((len(data) + 0xFFFF) // 0x10000) * 0x10000
                    await _send(f"sf erase 0x{offset:x} 0x{erase_size:x}", timeout=120)
                    await _send(f"sf write 0x{ram_addr:x} 0x{offset:x} 0x{len(data):x}", timeout=120)
                elif detected_flash == "emmc":
                    block_off = offset // 512
                    block_cnt = (len(data) + 511) // 512
                    await _send(f"mmc erase 0x{block_off:x} 0x{block_cnt:x}", timeout=120)
                    await _send(f"mmc write 0x{ram_addr:x} 0x{block_off:x} 0x{block_cnt:x}", timeout=120)
    
            elapsed = _time.monotonic() - t0
            if output == "human":
                console.print(f"    Written ({elapsed:.1f}s)")
    
        # Phase 6: Reset
        if output == "human":
            console.print("\n  Resetting device...")
        await _send("reset", timeout=5)

    finally:
        await _tftp_stack.__aexit__(None, None, None)


    await transport.close()
    if power_controller:
        await power_controller.close()

    if output == "human":
        console.print("\n[green bold]Restore complete![/green bold] Device is rebooting.")
    elif output == "json":
        print(json_mod.dumps({"event": "done", "success": True, "partitions": len(partitions)}))


def _recovery_mode_or_exit(chip: str, output: str) -> str:
    """Resolve how ``chip`` is recovered, reporting profile problems cleanly.

    ``recovery_mode`` deliberately lets a bad variant or malformed profile
    propagate rather than defaulting to UART, so this turns that into a
    message rather than a traceback.
    """
    from defib.profiles.loader import recovery_mode

    try:
        return recovery_mode(chip)
    except ValueError as e:
        _usb_fail(output, str(e))
        raise AssertionError("unreachable") from e  # pragma: no cover


def _usb_family(chip: str) -> str:
    from defib.profiles.loader import usb_family

    return usb_family(chip)


async def _run_direct(output: str, operation: Coroutine[Any, Any, None]) -> None:
    """Run one GM8126 or SigmaStar operation, reporting failures as the CLI does."""
    from defib.recovery.nor_image import NorError

    try:
        await operation
    except (NorError, ValueError, OSError) as e:
        _usb_fail(output, str(e))


def _usb_progress_printer(output: str) -> Any:
    """Progress callback that emits JSON lines, or nothing in other modes."""
    import json as json_mod

    from defib.recovery.events import ProgressEvent

    def on_progress(event: ProgressEvent) -> None:
        if output == "json":
            print(json_mod.dumps({
                "event": "progress", "stage": event.stage.value,
                "sent": event.bytes_sent, "total": event.bytes_total,
                "percent": round(event.percent, 1),
            }), flush=True)

    return on_progress


def _resolve_usb_loader(chip: str, ddr: str, usbplug: str, loader: str) -> Any:
    """Build the MaskROM loader blobs for a USB-recovery chip.

    ``--loader`` takes an RKBOOT container; ``--ddr``/``--usbplug`` take the
    two bare images. Both forms exist because the blobs Rockchip publishes for
    RV1106 carry no container header — which is exactly what ``rkdeveloptool
    db`` refuses to load.

    Neither is bundled: they are vendor binaries, so the profile records only
    the filenames it expects and the user supplies them.
    """
    from pathlib import Path

    from defib.profiles.loader import load_profile
    from defib.rockusb.loader import parse_loader, raw_blobs

    if loader:
        return parse_loader(Path(loader).read_bytes())
    if ddr and usbplug:
        return raw_blobs(Path(ddr).read_bytes(), Path(usbplug).read_bytes())

    profile = load_profile(chip)
    expected = " and ".join(
        n for n in (profile.loader_ddr, profile.loader_usbplug) if n
    )
    raise typer.BadParameter(
        f"{chip} recovers over USB and needs its vendor loader blobs: pass "
        f"--ddr and --usbplug (expected {expected}), or --loader for an "
        "RKBOOT container."
    )


async def _open_usb_target(
    blobs: Any, power_cycle: bool, output: str, wait: float,
    poe_port_override: str = "", usb_path: str = "",
    recovery_ids: Any = None,
) -> Any:
    """Power-cycle if asked, catch the board, and get its usbplug running.

    Returns a ``RockchipRecovery`` ready to touch flash.
    """
    from rich.console import Console

    from defib.rockusb.device import (
        DeviceMode,
        RockusbDevice,
        RockusbUsbError,
        wait_for_device,
    )
    from defib.rockusb.recovery import RockchipRecovery

    console = Console()

    if power_cycle:
        from defib.power.factory import power_controller_from_env

        controller = power_controller_from_env()
        if output == "human":
            console.print(f"  Power-cycling via {controller.name()}...")
        try:
            await controller.power_cycle(poe_port_override)
        finally:
            await controller.close()

    found = await wait_for_device(
        timeout=wait, usb_path=usb_path or None, recovery_ids=recovery_ids
    )
    if output == "human":
        console.print(f"  Found {found}")

    device = RockusbDevice(found)
    device.open()
    recovery = RockchipRecovery(device)

    # A usbplug left running by a previous invocation is not safe to reuse: it
    # reliably wedges on the next command from a fresh process. Every tool in
    # this space re-uploads the loader each run for that reason. So if we find
    # one already in loader mode, send it back to MaskROM and start clean.
    if found.mode is DeviceMode.LOADER:
        if output == "human":
            console.print("  Found a stale loader; returning it to MaskROM...")
        try:
            await recovery.return_to_maskrom(
                usb_path=found.usb_path, recovery_ids=recovery_ids
            )
        except RockusbUsbError as e:
            recovery.close()
            raise RockusbUsbError(
                f"{e}. A previous run left the loader wedged and it will not "
                "reset — power-cycle the board (BOOT + replug) and retry."
            ) from e
        found = recovery.device_info

    if found.mode is DeviceMode.MASKROM:
        if output == "human":
            console.print("  Uploading DDR init and usbplug...")
        # Pin re-enumeration to the port this board is plugged into, so a
        # second board appearing mid-upload cannot be adopted instead.
        await recovery.download_boot(
            blobs,
            on_progress=_usb_progress_printer(output),
            usb_path=found.usb_path,
            recovery_ids=recovery_ids,
        )

    return recovery


def _usb_fail(output: str, message: str) -> None:
    """Report a USB-recovery failure and exit non-zero."""
    import json as json_mod

    from rich.console import Console
    from rich.markup import escape

    if output == "json":
        print(json_mod.dumps({"event": "error", "message": message}))
    else:
        # Escaped: messages carry file paths and the "defib[rockchip]" install
        # hint, either of which Rich would read as markup.
        Console().print(f"[red]{escape(message)}[/red]")
    raise typer.Exit(1)


async def _burn_usb_async(
    chip: str, ddr: str, usbplug: str, loader: str,
    power_cycle: bool, output: str, wait: float,
    poe_port_override: str = "", usb_path: str = "",
) -> None:
    """``burn`` for chips whose boot ROM only answers on USB.

    The UART path uploads U-Boot into RAM; the USB equivalent is getting the
    usbplug running, after which flash is writable. It stops there — writing
    images is ``install``'s job.
    """
    import json as json_mod

    from rich.console import Console

    from defib.profiles.loader import load_profile
    from defib.rockusb.loader import LoaderFormatError
    from defib.rockusb.protocol import RockusbError

    console = Console()
    recovery_ids = load_profile(chip).usb_recovery_ids

    # Loader resolution sits inside the handler: an unreadable file, a
    # malformed container or missing arguments would otherwise escape as
    # Typer text or a traceback, and in JSON mode that means no error event
    # at all.
    recovery = None
    try:
        blobs = _resolve_usb_loader(chip, ddr, usbplug, loader)
        recovery = await _open_usb_target(
            blobs, power_cycle, output, wait, poe_port_override, usb_path,
            recovery_ids,
        )
        flash_id = await recovery.read_flash_id()
    except (RockusbError, LoaderFormatError, OSError, typer.BadParameter) as e:
        _usb_fail(output, str(e))
        return
    finally:
        # Release the interface either way. A claimed handle outliving the
        # command leaves the next attempt unable to open the board, which is
        # indistinguishable from a device that has stopped responding.
        if recovery is not None:
            recovery.close()

    if output == "json":
        print(json_mod.dumps({
            "event": "done", "success": True, "flash_id": flash_id.hex(),
        }))
    elif output != "quiet":
        console.print(f"  Flash ID: {flash_id.hex()}")
        console.print(
            "\n[green bold]Device is awake[/green bold] and in loader mode, "
            "ready for a flashing tool."
        )


async def _dump_flash_usb_async(
    chip: str, output_file: str, partition: str,
    ddr: str, usbplug: str, loader: str,
    wait: float, usb_path: str, power_cycle: bool, output: str,
) -> None:
    """``dump-flash`` for chips whose boot ROM only answers on USB.

    Reads through the usbplug's LBA space, which maps directly onto the
    kernel's mtd partitions — a partition dumped here compares byte for byte
    against one taken with ``cat /dev/mtdN`` on a running board.

    Streams to disk: a full RV1106 is 255 MiB and there is no reason for it
    to pass through memory twice.
    """
    import json as json_mod
    from pathlib import Path

    from rich.console import Console

    from defib.profiles.loader import load_profile
    from defib.rockusb.loader import LoaderFormatError
    from defib.rockusb.protocol import SECTOR_SIZE, RockusbError

    console = Console()
    profile = load_profile(chip)

    extent = None
    if partition:
        extent = profile.partitions.get(partition)
        if extent is None:
            known = ", ".join(sorted(profile.partitions)) or "(none declared)"
            _usb_fail(output, f"{chip} declares no partition {partition!r}. Known: {known}")
            return

    recovery = None
    written = 0
    try:
        blobs = _resolve_usb_loader(chip, ddr, usbplug, loader)
        recovery = await _open_usb_target(
            blobs, power_cycle, output, wait, "", usb_path,
            profile.usb_recovery_ids,
        )

        info = await recovery.read_flash_info()
        if output == "human":
            console.print(f"  Flash: {info}")

        if extent is not None:
            start, sectors = extent.lba, extent.sectors
        else:
            start, sectors = 0, info.sectors

        # Never read past what the device says it holds: the LBA commands
        # stop answering there, and a dump that ends in a stall is worse than
        # one that refuses to start.
        if start + sectors > info.sectors:
            _usb_fail(
                output,
                f"{partition or 'full dump'} runs to sector {start + sectors} "
                f"but the flash reports only {info.sectors}",
            )
            return

        target = Path(output_file)
        if output == "human":
            what = f"partition {partition!r}" if partition else "whole flash"
            console.print(
                f"  Dumping {what}: {sectors * SECTOR_SIZE / 1024 / 1024:.1f} MiB "
                f"from lba {start} -> {target}"
            )

        # Stream to a temp file beside the destination and atomically replace
        # it only once the whole transfer lands: a failure part-way must not
        # truncate an existing backup or strand a partial image at the path.
        tmp = target.with_name(target.name + ".partial")
        ok = False
        try:
            with tmp.open("wb") as fh:
                written = await recovery.dump_image(
                    start, sectors, fh.write,
                    on_progress=_usb_progress_printer(output),
                )
            tmp.replace(target)
            ok = True
        finally:
            if not ok:
                tmp.unlink(missing_ok=True)
    except (RockusbError, LoaderFormatError, OSError, typer.BadParameter) as e:
        _usb_fail(output, str(e))
        return
    finally:
        if recovery is not None:
            recovery.close()

    if output == "json":
        print(json_mod.dumps({
            "event": "done", "success": True,
            "file": output_file, "bytes": written,
        }))
    else:
        console.print(
            f"\n[green bold]Dumped {written / 1024 / 1024:.1f} MiB[/green bold] "
            f"to {output_file}"
        )


def main() -> None:
    app()
