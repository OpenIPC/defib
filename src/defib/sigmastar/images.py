"""Which bytes go where on an OpenIPC SigmaStar NOR flash."""

from __future__ import annotations

import re
from dataclasses import dataclass

from defib.firmware import nor_boot_area
from defib.install.firmware import UIMAGE_MAGIC, FirmwareBundle, split_image_end
from defib.recovery.nor_image import ERASE_SIZE, Segment
from defib.sigmastar.ch347 import SigmaStarError

#: The first-stage loader's header, at offset 0 of flash: a jump, then this.
IPL_MAGIC = b"IPL_"
UIMAGE_NAME = 32
#: SigmaStar image names: MVX4##I6B0..., the die in four characters.
DIE_RE = re.compile(rb"MVX\d##([A-Z0-9#]{4})")
ETHADDR_RE = re.compile(rb"\0ethaddr=((?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2})\0")


def has_ipl(image: bytes) -> bool:
    return image[4:8] == IPL_MAGIC


def die_tag(image: bytes) -> str | None:
    """The die the U-Boot in a boot area is built for, e.g. ``I6B0``."""
    at = image.find(UIMAGE_MAGIC)
    while at >= 0:
        match = DIE_RE.match(image, at + UIMAGE_NAME)
        if match:
            return match[1].decode().rstrip("#")
        at = image.find(UIMAGE_MAGIC, at + 1)
    return None


def check_die(new: str | None, flash: bytes, what: str) -> bool:
    """Refuse another die's boot code. False when the flash does not tell its own."""
    present = die_tag(flash)
    if new is None or present is None:
        return False
    if new != present:
        raise SigmaStarError(f"{what} is built for {new} and this camera is {present}")
    return True


def stock_ethaddr(flash: bytes) -> str | None:
    match = ETHADDR_RE.search(flash)
    return match[1].decode() if match else None


def check_uboot(uboot: bytes, chip: str) -> str:
    """A boot area image for this layout. Returns its die tag."""
    size, _ = nor_boot_area(chip)
    if not has_ipl(uboot):
        raise SigmaStarError(
            "the U-Boot image has no SigmaStar IPL at its start: "
            f"use u-boot-{chip.split(':')[0]}-nor.bin"
        )
    if len(uboot) > size:
        raise SigmaStarError(f"U-Boot is {len(uboot)} bytes, its partition is {size}")
    tag = die_tag(uboot)
    if tag is None:
        raise SigmaStarError("the U-Boot image does not name its die")
    return tag


def check_firmware(bundle: FirmwareBundle, chip: str) -> None:
    if not bundle.split:
        raise SigmaStarError(
            f"{chip} installs the split NOR package "
            f"(openipc.{chip.split(':')[0]}-nor-<variant>-split.tgz)"
        )


@dataclass(frozen=True)
class InstallPlan:
    segments: list[Segment]
    notes: list[str]


def install_plan(
    chip: str,
    stages: set[str],
    flash: bytes,
    *,
    uboot: bytes | None,
    bundle: FirmwareBundle | None,
    wipe_env: bool,
    wipe_rootfs_data: bool,
) -> InstallPlan:
    """What an install writes over ``flash``, the chip's present contents.

    ``rootfs_data`` starts at the first block after firmware.bin. An overlay
    survives only where that place does not move.
    """
    boot_size, env_size = nor_boot_area(chip)
    start = boot_size + env_size
    out: list[Segment] = []
    notes: list[str] = []

    def blank(name: str, at: int, end: int) -> None:
        out.append(Segment(name, at, b"\xff" * (end - at)))

    # The vendor's layout has no kernel where OpenIPC's is, and its own data in
    # what become the environment and the overlay.
    foreign = flash[start:start + 4] != UIMAGE_MAGIC
    if foreign:
        missing = {"uboot", "rootfs", "rootfs-data", "env"} - stages
        if missing:
            raise SigmaStarError(
                f"this flash does not hold OpenIPC (no kernel at {start:#x}): "
                f"a partial install cannot boot, it needs {', '.join(sorted(missing))} too"
            )
        notes.append(f"No OpenIPC kernel at {start:#x}: replacing the whole flash")
        ethaddr = stock_ethaddr(flash[:start])
        if ethaddr:
            notes.append(
                f"The vendor's U-Boot had ethaddr {ethaddr}, but its firmware may use another "
                "MAC address: check the camera's label or your router. To set one, run in the "
                "OpenIPC shell: fw_setenv ethaddr <address>"
            )

    # Writes put the boot area last, so without one this may be half an install
    # over the vendor's firmware, whose data can still be where the overlay goes.
    unknown = foreign or not has_ipl(flash)
    if unknown and not foreign and "rootfs" in stages:
        notes.append("The flash has no bootloader: its env and rootfs_data are not kept")

    if "uboot" in stages:
        assert uboot is not None
        if not check_die(check_uboot(uboot, chip), flash[:start], "U-Boot"):
            notes.append("The flash does not name its die: cannot check that U-Boot fits it")
        out.append(Segment("boot", 0, uboot.ljust(boot_size, b"\xff")))
    if "env" in stages and (wipe_env or foreign or (unknown and "rootfs" in stages)):
        blank("env", boot_size, start)

    old_end = 0
    if not unknown:
        try:
            old_end = start + split_image_end(_split_part(flash[start:]))
        except ValueError:
            pass  # OpenIPC's older layout, or half an install
    data_at = old_end
    if "rootfs" in stages:
        assert bundle is not None
        data_at = start + split_image_end(bundle.rootfs)
        if data_at + ERASE_SIZE > len(flash):
            raise SigmaStarError(
                f"{bundle.rootfs_name} ends at {data_at:#x}: "
                f"no room for settings on a {len(flash):#x}-byte flash"
            )
        out.append(Segment("firmware", start, bundle.rootfs))
    moved = "rootfs" in stages and data_at != old_end
    if moved and "rootfs-data" not in stages:
        raise SigmaStarError(
            "rootfs_data starts at another place with this firmware (or is not known), "
            "so the old one cannot be kept: run the rootfs-data stage too"
        )
    if "rootfs-data" in stages and (wipe_rootfs_data or moved):
        if not data_at:
            raise SigmaStarError(
                "cannot tell where rootfs_data starts: --wipe-rootfs-data needs the rootfs stage"
            )
        if moved and not unknown and not wipe_rootfs_data:
            notes.append("rootfs_data moves with this firmware: its old contents are erased")
        blank("rootfs_data", data_at, len(flash))
    return InstallPlan(out, notes)


def _split_part(flash: bytes) -> bytes:
    """Cut a flash tail to its firmware.bin, which ``split_image_end`` wants alone."""
    kernel = 64 + int.from_bytes(flash[12:16], "big")
    squash = (kernel + ERASE_SIZE - 1) // ERASE_SIZE * ERASE_SIZE
    used = int.from_bytes(flash[squash + 40:squash + 48], "little")
    return flash[:squash + used]


def restore_segments(image: bytes, flash_size: int) -> list[Segment]:
    if len(image) != flash_size:
        raise SigmaStarError(
            f"the dump is {len(image)} bytes and the flash {flash_size}: "
            "only a whole-chip dump can be restored"
        )
    return [Segment("flash", 0, image)]


def check_dump(image: bytes) -> None:
    if not has_ipl(image):
        raise SigmaStarError(
            "the dump has no SigmaStar IPL at offset 0: not a dump of a SigmaStar NOR flash"
        )
