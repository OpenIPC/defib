"""The SigmaStar side of ``dump-flash``, ``install`` and ``restore``."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from defib.firmware import nor_boot_area
from defib.install.layout import split_boards
from defib.install.model import InstallRequest, resolve_install_stages
from defib.recovery.nor_image import (
    Reporter,
    backup,
    check_segments,
    check_wipe_flags,
    dump_to,
    load_uboot,
    parse_size,
    power_cycle_camera,
    write_segments,
)
from defib.sigmastar.ch347 import (
    DEFAULT_SPEED,
    Ch347I2c,
    I2cNack,
    SigmaStarError,
    wait_for_programmer,
)
from defib.sigmastar.images import (
    check_die,
    check_dump,
    check_firmware,
    check_uboot,
    die_tag,
    install_plan,
    restore_segments,
)
from defib.sigmastar.recovery import SigmaStarRecovery


@asynccontextmanager
async def open_target(
    report: Reporter, *, wait: float, usb_path: str, power_cycle: bool,
    poe_port: str = "", speed: int = DEFAULT_SPEED, for_writing: bool,
) -> AsyncIterator[SigmaStarRecovery]:
    """Reach the flash with the camera's CPU parked.

    The camera is started again on the way out, unless its flash was touched:
    after a write that is the caller's to do.
    """
    found = await wait_for_programmer(wait, usb_path)
    report.log(f"Found {found}, I2C at {speed} kHz")
    bus = Ch347I2c(found, speed)
    await asyncio.to_thread(bus.open)
    recovery = SigmaStarRecovery(bus)
    try:
        if power_cycle:
            await power_cycle_camera(report, poe_port)
            await recovery.wait_power_cut()
        await recovery.attach(wait if power_cycle else 1.0)
        try:
            await recovery.park()
            report.log("Camera held in reset: nothing else uses the flash")
        except SigmaStarError as e:
            if for_writing:
                raise SigmaStarError(
                    f"cannot stop the camera's CPU ({e}); nothing has been written"
                ) from e
            report.log(f"Cannot stop the camera's CPU ({e}): reading while it runs. "
                       "Its console output can spoil the read: dump twice and compare")
        chip = await recovery.identify()
        report.log(f"Flash: id {chip}, {recovery.flash_size // 1024} KiB")
        yield recovery
    finally:
        try:
            if not recovery.touched:
                if recovery.parked:
                    await recovery.start_camera()
                    report.log("Camera restarted")
                else:
                    await recovery.release()
        except I2cNack:
            pass  # never attached
        except SigmaStarError as e:
            report.log(f"Could not restart the camera ({e}): power-cycle it")
        finally:
            recovery.close()


def _check_size(given: int, detected: int) -> None:
    if given and given != detected:
        raise SigmaStarError(f"this flash has {detected:#x} bytes, not {given:#x}")


async def dump_flash(
    chip: str, output_file: str, *, size: str, partition: str, wait: float,
    usb_path: str, power_cycle: bool, speed: int, output: str,
) -> None:
    report = Reporter(output)
    boot, env = nor_boot_area(chip)
    known = {"boot": (0, boot), "env": (boot, env)}
    if partition and partition not in known:
        raise SigmaStarError(
            f"{chip} has no partition {partition!r}. Known: {', '.join(sorted(known))}"
        )
    given = parse_size(size)
    async with open_target(
        report, wait=wait, usb_path=usb_path, power_cycle=power_cycle,
        speed=speed, for_writing=False,
    ) as recovery:
        _check_size(given, recovery.flash_size)
        offset, length = known.get(partition, (0, recovery.flash_size))
        await recovery.probe_read()
        written = await dump_to(recovery, Path(output_file), offset, length, report)
    report.done(f"Dumped {written} bytes to {output_file}", file=output_file, bytes=written)


async def _finish(recovery: SigmaStarRecovery, report: Reporter, start: bool) -> None:
    if start:
        try:
            await recovery.start_camera()
            report.log("Camera restarted")
        except SigmaStarError as e:  # the flash is written and verified
            report.log(f"Could not restart the camera ({e}): power-cycle it")
    else:
        report.log("Camera left stopped: power-cycle it to start")


async def restore(
    chip: str, dump: str, *, wait: float, usb_path: str, power_cycle: bool,
    poe_port: str, speed: int, output: str,
) -> None:
    report = Reporter(output)
    source = Path(dump)
    if not source.is_file():
        raise SigmaStarError(f"{dump} is not a file: {chip} restores one whole-chip dump")
    image = source.read_bytes()
    check_dump(image)
    area = sum(nor_boot_area(chip))
    async with open_target(
        report, wait=wait, usb_path=usb_path, power_cycle=power_cycle,
        poe_port=poe_port, speed=speed, for_writing=True,
    ) as recovery:
        size = recovery.flash_size
        segments = restore_segments(image, size)
        saved = await backup(chip, recovery, size, report)
        if not check_die(die_tag(image[:area]), saved.read_bytes()[:area], "the dump"):
            report.log("The flash or the dump does not name its die: cannot compare them")
        await write_segments(recovery, segments, size, report, saved)
        await _finish(recovery, report, True)
    report.done("Restore complete.", backup=str(saved))


async def install(request: InstallRequest) -> None:
    from defib.install.firmware import load_firmware_bundle

    report = Reporter(request.output)
    chip = request.chip
    if request.nand:
        raise SigmaStarError(f"{chip} install supports SPI NOR only")
    stages = set(resolve_install_stages(
        request.stages, request.skip_stages, final_reset=request.final_reset
    ))
    check_wipe_flags(request)
    if not stages & {"uboot", "rootfs"} and not (request.wipe_env or request.wipe_rootfs_data):
        raise SigmaStarError(
            "nothing to write: firmware.bin goes with the rootfs stage, and the env and "
            "rootfs-data stages need --wipe-env and --wipe-rootfs-data"
        )
    # Image problems show before the camera is touched.
    bundle = None
    if "rootfs" in stages:
        bundle = load_firmware_bundle(request.firmware_path, boards=split_boards(chip))
        check_firmware(bundle, chip)
    uboot = load_uboot(request.uboot_path, chip, report) if "uboot" in stages else None
    if uboot is not None:
        check_uboot(uboot, chip)
    given = parse_size(f"{request.nor_size * 0x100000}") if request.nor_size else 0

    async with open_target(
        report, wait=request.usb_wait, usb_path=request.usb_path,
        power_cycle=request.power_cycle, poe_port=request.poe_port_override,
        speed=request.i2c_speed, for_writing=True,
    ) as recovery:
        size = recovery.flash_size
        _check_size(given, size)
        saved = await backup(chip, recovery, size, report)
        plan = install_plan(
            chip, stages, saved.read_bytes(), uboot=uboot, bundle=bundle,
            wipe_env=request.wipe_env, wipe_rootfs_data=request.wipe_rootfs_data,
        )
        for note in plan.notes:
            report.log(note)
        segments = check_segments(plan.segments, size)
        await write_segments(recovery, segments, size, report, saved)
        await _finish(recovery, report, "reset" in stages)
    report.done("Install complete.", backup=str(saved))
