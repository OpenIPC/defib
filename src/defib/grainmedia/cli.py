"""The GM8126 side of ``dump-flash``, ``install`` and ``restore``."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from defib.grainmedia.device import GrainMediaDevice, wait_for_device
from defib.grainmedia.images import (
    FIRMWARE_STAGES,
    check_firmware,
    install_segments,
    restore_segments,
)
from defib.grainmedia.protocol import MAX_FLASH_SIZE, GrainMediaError
from defib.grainmedia.recovery import GrainMediaRecovery
from defib.install.model import InstallRequest, resolve_install_stages
from defib.profiles.loader import load_profile
from defib.recovery.nor_image import (
    Reporter,
    Segment,
    backup_and_write,
    check_wipe_flags,
    dump_to,
    load_uboot,
    parse_size,
    power_cycle_camera,
)


@asynccontextmanager
async def open_target(
    chip: str, report: Reporter, *, wait: float, usb_path: str,
    power_cycle: bool, poe_port: str = "",
) -> AsyncIterator[GrainMediaRecovery]:
    """Catch the board, check what it is and set it up for reading."""
    if power_cycle:
        await power_cycle_camera(report, poe_port)
    found = await wait_for_device(
        load_profile(chip).usb_recovery_ids, timeout=wait, usb_path=usb_path or None
    )
    report.log(f"Found {found}")
    device = GrainMediaDevice(found)
    await asyncio.to_thread(device.open)
    recovery = GrainMediaRecovery(device)
    try:
        report.log(f"Identified {await recovery.identify()}, SPI NOR")
        await recovery.set_geometry()
        yield recovery
    finally:
        recovery.close()


async def resolve_size(recovery: GrainMediaRecovery, size: int, report: Reporter) -> int:
    detected = await recovery.detect_size()
    if detected is None and not size:
        raise GrainMediaError(
            "the flash contents do not tell the chip's size (it looks erased): "
            "give it (--size on dump-flash, --nor-size on install; "
            "restore takes it from the dump)"
        )
    if size and detected and size != detected:
        raise GrainMediaError(
            f"the flash contents show a {detected:#x}-byte chip, not {size:#x}"
        )
    chosen = size or detected
    assert chosen is not None
    report.log(f"Flash: {chosen // 1024} KiB ({'given' if size else 'detected'})")
    return chosen


async def dump_flash(
    chip: str, output_file: str, *, size: str, partition: str, wait: float,
    usb_path: str, power_cycle: bool, output: str,
) -> None:
    report = Reporter(output)
    profile = load_profile(chip)
    extent = profile.partitions.get(partition) if partition else None
    if partition and extent is None:
        known = ", ".join(sorted(profile.partitions)) or "(none declared)"
        raise GrainMediaError(f"{chip} declares no partition {partition!r}. Known: {known}")
    given = parse_size(size)
    async with open_target(
        chip, report, wait=wait, usb_path=usb_path, power_cycle=power_cycle
    ) as recovery:
        flash_size = await resolve_size(recovery, given, report)
        offset, length = 0, flash_size
        if extent is not None:
            offset, length = extent.lba * 512, extent.size_bytes
            if offset + length > flash_size:
                raise GrainMediaError(f"{partition} runs past the {flash_size:#x}-byte flash")
        await recovery.probe_read()
        written = await dump_to(recovery, Path(output_file), offset, length, report)
    report.done(f"Dumped {written} bytes to {output_file}", file=output_file, bytes=written)


async def restore(
    chip: str, dump: str, *, wait: float, usb_path: str,
    power_cycle: bool, poe_port: str, output: str,
) -> None:
    report = Reporter(output)
    source = Path(dump)
    if not source.is_file():
        raise GrainMediaError(f"{dump} is not a file: {chip} restores one whole-chip dump")
    image = source.read_bytes()
    size = parse_size(str(len(image)))
    segments = restore_segments(image, size)
    async with open_target(
        chip, report, wait=wait, usb_path=usb_path,
        power_cycle=power_cycle, poe_port=poe_port,
    ) as recovery:
        detected = await recovery.detect_size()
        if detected is not None and detected != size:
            raise GrainMediaError(f"the dump is {size:#x} bytes and the flash {detected:#x}")
        backup = await backup_and_write(chip, recovery, segments, size, report)
    report.done("Restore complete. Power-cycle the camera.", backup=str(backup))


async def install(request: InstallRequest) -> None:
    from defib.install.firmware import load_firmware_bundle

    report = Reporter(request.output)
    chip = request.chip
    if request.nand:
        raise GrainMediaError(f"{chip} install supports SPI NOR only")
    stages = set(resolve_install_stages(
        request.stages, request.skip_stages, final_reset=request.final_reset
    ))
    check_wipe_flags(request)
    profile = load_profile(chip)
    base = chip.split(":")[0].lower()
    bundle = None
    if stages & FIRMWARE_STAGES:
        bundle = load_firmware_bundle(request.firmware_path)
        check_firmware(bundle, base)
    uboot = load_uboot(request.uboot_path, chip, report) if "uboot" in stages else None

    def plan(flash_size: int) -> list[Segment]:
        return install_segments(
            profile, stages, flash_size, bundle=bundle, uboot=uboot,
            wipe_env=request.wipe_env, wipe_rootfs_data=request.wipe_rootfs_data,
        )

    given = parse_size(f"{request.nor_size * 0x100000}") if request.nor_size else 0
    # Image problems show before the camera is touched.
    if not plan(given or MAX_FLASH_SIZE):
        raise GrainMediaError(
            "nothing to write: the env and rootfs-data stages need --wipe-env and "
            "--wipe-rootfs-data, and the updater has no reset command"
        )
    async with open_target(
        chip, report, wait=request.usb_wait, usb_path=request.usb_path,
        power_cycle=request.power_cycle, poe_port=request.poe_port_override,
    ) as recovery:
        flash_size = await resolve_size(recovery, given, report)
        backup = await backup_and_write(chip, recovery, plan(flash_size), flash_size, report)
    report.done("Install complete. Power-cycle the camera.", backup=str(backup))
