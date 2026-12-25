"""SPI NOR written straight from the host: what the backends without a U-Boot share.

Used by ``grainmedia`` (the SoC's own USB updater) and ``sigmastar`` (an I2C
bridge on the console pins). Both address the chip itself, so both work in
whole 64 KiB blocks, save the whole flash before the first erase, and never
write what they cannot read back.
"""

from __future__ import annotations

import json
import secrets
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from rich.console import Console
from rich.markup import escape

from defib.install.model import InstallRequest
from defib.recovery.events import ProgressEvent

ERASE_SIZE = 0x10000
#: 24-bit addresses, on both backends.
MAX_FLASH_SIZE = 0x1000000

ProgressCallback = Callable[[ProgressEvent], None]


class NorError(Exception):
    """A direct flash operation failed or was refused."""


class NorBackend(Protocol):
    async def probe_read(self) -> None: ...

    async def dump(
        self,
        offset: int,
        length: int,
        write: Callable[[bytes], object],
        on_progress: ProgressCallback | None = None,
    ) -> int: ...

    async def write(
        self,
        segments: Sequence[Segment],
        flash_size: int,
        on_progress: ProgressCallback | None = None,
    ) -> int: ...


@dataclass(frozen=True)
class Segment:
    """What a range of flash must hold. ``data`` is padded with FF to a block."""

    name: str
    offset: int
    data: bytes

    def __post_init__(self) -> None:
        if self.offset % ERASE_SIZE:
            raise ValueError(f"{self.name}: offset {self.offset:#x} is not 64 KiB aligned")
        if not self.data:
            raise ValueError(f"{self.name}: no data")

    @property
    def end(self) -> int:
        blocks = (len(self.data) + ERASE_SIZE - 1) // ERASE_SIZE
        return self.offset + blocks * ERASE_SIZE


def check_segments(segments: Sequence[Segment], flash_size: int) -> list[Segment]:
    """Sort segments, refusing overlaps and anything past the chip."""
    ordered = sorted(segments, key=lambda s: s.offset)
    for before, after in zip(ordered, ordered[1:]):
        if before.end > after.offset:
            raise NorError(f"{before.name} overlaps {after.name}")
    for segment in ordered:
        if segment.end > flash_size:
            raise NorError(
                f"{segment.name} ends at {segment.end:#x}, past the {flash_size:#x}-byte flash"
            )
    return ordered


class Reporter:
    """Human lines or JSON events, as ``--output`` asks."""

    def __init__(self, output: str) -> None:
        self._output = output
        self._console = Console()
        self._stage = ""
        self._percent = -10

    def log(self, message: str) -> None:
        if self._output == "json":
            print(json.dumps({"event": "log", "message": message}), flush=True)
        elif self._output == "human":
            self._console.print(f"  {escape(message)}")

    def progress(self, event: ProgressEvent) -> None:
        if self._output == "json":
            print(json.dumps({
                "event": "progress", "stage": event.stage.value,
                "sent": event.bytes_sent, "total": event.bytes_total,
                "percent": round(event.percent, 1),
            }), flush=True)
        elif self._output == "human":
            if event.stage.value != self._stage or event.percent < self._percent:
                self._stage, self._percent = event.stage.value, -10
            if event.percent >= self._percent + 10 or event.percent >= 100:
                self._percent = int(event.percent)
                self._console.print(f"  {self._stage}: {event.percent:.0f}%")

    def done(self, message: str, **fields: object) -> None:
        if self._output == "json":
            print(json.dumps({"event": "done", "success": True, **fields}), flush=True)
        elif self._output == "human":
            self._console.print(f"\n[green bold]{escape(message)}[/green bold]")


def check_wipe_flags(request: InstallRequest) -> None:
    """A wipe flag whose stage does not run would silently do nothing."""
    chosen = {s.strip().lower() for s in request.stages}
    skipped = {s.strip().lower() for s in request.skip_stages}
    for flag, wanted, stage in (
        ("--wipe-rootfs-data", request.wipe_rootfs_data, "rootfs-data"),
        ("--wipe-env", request.wipe_env, "env"),
    ):
        if wanted and (stage in skipped or (chosen and stage not in chosen)):
            raise NorError(f"{flag} needs the {stage} stage")


async def power_cycle_camera(report: Reporter, poe_port: str) -> None:
    from defib.power.base import PowerControllerError
    from defib.power.factory import power_controller_from_env

    try:
        controller = power_controller_from_env()
        report.log(f"Power-cycling via {controller.name()}...")
        try:
            await controller.power_cycle(poe_port)
        finally:
            await controller.close()
    except PowerControllerError as e:
        raise NorError(f"power cycle failed: {e}") from e


def parse_size(size: str) -> int:
    """``--size``: 8MB, 0x800000, 8388608; 0 when empty."""
    if not size:
        return 0
    text = size.upper()
    try:
        if text.endswith("MB"):
            value = int(text[:-2]) * 0x100000
        else:
            value = int(size, 0)
    except ValueError as e:
        raise NorError(f"invalid flash size {size!r}") from e
    if value < ERASE_SIZE or value > MAX_FLASH_SIZE or value & (value - 1):
        raise NorError(
            f"flash size {size} is not a power of two up to 16 MiB, "
            "which is all defib can address here"
        )
    return value


async def dump_to(
    recovery: NorBackend, target: Path, offset: int, length: int, report: Reporter
) -> int:
    """Stream to a file beside the target, and move it there when complete."""
    tmp = target.with_name(f"{target.name}.{secrets.token_hex(4)}.partial")
    try:
        with tmp.open("xb") as fh:
            written = await recovery.dump(offset, length, fh.write, report.progress)
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)
    return written


def reserve_backup(chip: str) -> Path:
    """Create an empty file under a name no other run has or will get.

    A second attempt must not replace the backup that still holds the factory
    contents, and neither may a run on another port in the same second.
    """
    stem = f"{chip.split(':')[0]}-backup-{time.strftime('%Y%m%d-%H%M%S')}"
    number = 1
    while True:
        path = Path(f"{stem}.bin" if number == 1 else f"{stem}_{number}.bin")
        try:
            path.touch(exist_ok=False)
        except FileExistsError:
            number += 1
            continue
        return path


async def backup(
    chip: str, recovery: NorBackend, flash_size: int, report: Reporter
) -> Path:
    """Save the whole flash to a new file in the current directory."""
    path = reserve_backup(chip)
    report.log(f"Backing up the flash to {path} (may hold Wi-Fi keys and other secrets)")
    try:
        await recovery.probe_read()
        await dump_to(recovery, path, 0, flash_size, report)
    except BaseException:
        path.unlink(missing_ok=True)  # still the empty reservation
        raise
    return path


async def write_segments(
    recovery: NorBackend, segments: Sequence[Segment], flash_size: int,
    report: Reporter, saved: Path,
) -> None:
    """Write, naming the backup in ``saved`` if it does not finish."""
    for segment in segments:
        report.log(f"{segment.name}: {segment.offset:#x}..{segment.end:#x}")
    try:
        await recovery.write(segments, flash_size, report.progress)
    except NorError as e:
        raise type(e)(
            f"{e}. The write did not finish; the flash as it was is in {saved}. "
            "Power-cycle the camera and run the same command again"
        ) from e


async def backup_and_write(
    chip: str, recovery: NorBackend, segments: Sequence[Segment],
    flash_size: int, report: Reporter,
) -> Path:
    check_segments(segments, flash_size)
    saved = await backup(chip, recovery, flash_size, report)
    await write_segments(recovery, segments, flash_size, report, saved)
    return saved


def load_uboot(path: str, chip: str, report: Reporter) -> bytes:
    if path:
        return Path(path).read_bytes()
    from defib.firmware import download_firmware, get_cached_path

    cached = get_cached_path(chip, "nor")
    if cached is None:
        report.log(f"Downloading U-Boot for {chip}...")
        try:
            cached = download_firmware(chip, flash_type="nor")
        except Exception as e:
            raise NorError(
                f"cannot get U-Boot for {chip} ({e}); pass a u-boot-{chip}-nor.bin with --uboot"
            ) from e
    return cached.read_bytes()
