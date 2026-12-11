"""Firmware auto-download from OpenIPC releases.

Downloads pre-built U-Boot binaries from the OpenIPC firmware repository.
Two asset families are published, and which one applies depends on the SoC:

- Classic SoCs: ``u-boot-{chip}-universal.bin`` — a bare U-Boot image.
- Selected classic board variants may publish a dedicated U-Boot release asset.
- u-boot-xmedia SoCs (hi3516ev200/ev300, hi3518ev300, hi3516dv200,
  gk7205v500/v510/v530): ``u-boot-{chip}-{nor|nand}.bin`` — one bare U-Boot per
  flash type, because each build carries that flash type's partition layout.
- SoCs booted from a signed boot image (hi3516cv608/cv610, hi3519dv500):
  ``boot-{chip}[-{variant}]-nor.bin`` — a composite image (GSL + DDR tables +
  U-Boot) that the bootrom expects as a single blob. hi3519dv500 also
  publishes ``boot-{chip}-{variant}-nand.bin``, whose U-Boot drives SPI NAND.

Caches downloads in a platform-appropriate directory to avoid re-downloading.
"""

from __future__ import annotations

import logging
import os
import sys
import json
import urllib.request
from email.utils import parsedate_to_datetime
from collections.abc import Callable
from pathlib import Path

from defib.protocol.novatek import NOVATEK_SOCS
from defib.protocol.hisilicon_cv6xx import CV6XX_SOCS

logger = logging.getLogger(__name__)

OPENIPC_BASE_URL = (
    "https://github.com/OpenIPC/firmware/releases/download/latest"
)

# Novatek recovery: one archive for every SoC, with each one's write loader
# and pack in recovery-<chip>-<flash>/ (defib.protocol.novatek), on the
# release OpenIPC/u-boot keeps for Novatek.
NOVATEK_RECOVERY_ASSET = "novatek-recovery.tar.gz"
NOVATEK_RELEASE_URL = "https://github.com/OpenIPC/u-boot/releases/download/novatek"

# Chips that have pre-built u-boot-{chip}-universal.bin binaries on OpenIPC.
# Boot-image SoCs are deliberately absent — see BOOT_IMAGE_VARIANTS below.
AVAILABLE_FIRMWARE: set[str] = {
    "hi3518av100", "hi3536cv100", "hi3536dv100",
    "t40a", "t40n", "t40xp",
}

# SoCs whose OpenIPC U-Boot is published once per flash type as
# u-boot-{chip}-nor.bin / u-boot-{chip}-nand.bin: the u-boot-xmedia SoCs, and
# the gk7205v200 family and hi3516cv300/hi3516ev100 built from OpenIPC/u-boot
# (openipc-hisilicon). The
# NAND build owns the UBI-only layout (768k boot, 256k env, rest ubi) in its
# default environment, so a NOR image must never be installed on NAND or vice
# versa. The old u-boot-{chip}-universal.bin of these SoCs came from retired
# per-SoC repositories (u-boot-hi3516ev200, u-boot-gk7205v200); it is never
# downloaded for them again. hi3516cv300/hi3516ev100 and the classic
# HiSilicon parts below them still have a u-boot-*-universal.bin (U-Boot
# 2010.06 or the vendor's), which knows no split layout.
#
# The classic HiSilicon parts (CV100 to CV500 generations) moved here when
# OpenIPC/firmware made the split NOR layout their standard: their
# OpenIPC/u-boot NOR build finds the kernel and rootfs on the flash, and the
# site installs nothing else on them (OpenIPC/website#596).
CLASSIC_SPLIT_SOCS: frozenset[str] = frozenset({
    "hi3516av100", "hi3516av200", "hi3516av300",
    "hi3516cv100", "hi3516cv200", "hi3516cv500",
    "hi3516dv100", "hi3516dv300",
    "hi3518cv100", "hi3518ev100", "hi3518ev200",
    "hi3519v101",
    # The Hi3520D DVR/NVR die, on the same footing. Its -nor build needs
    # OpenIPC/u-boot#226 to start on real silicon at all.
    "hi3520dv200",
})

PER_FLASH_TYPE_UBOOT: frozenset[str] = frozenset({
    "hi3516ev200", "hi3516ev300", "hi3518ev300", "hi3516dv200",
    "gk7205v500", "gk7205v510", "gk7205v530",
    "gk7202v300", "gk7205v200", "gk7205v300", "gk7605v100",
    "gk7201v200",
    "hi3516cv300", "hi3516ev100",
    "gm8126",
}) | CLASSIC_SPLIT_SOCS

# Of those, the SoCs whose NAND keeps the older layout (boot, env, kernel,
# ubi) behind their -universal U-Boot: they publish NAND firmware but no
# -nand.bin, so the NOR build's move does not take NAND with it.
LEGACY_NAND_UBOOT: frozenset[str] = frozenset({
    "hi3516av100", "hi3516av200", "hi3516dv100", "hi3518ev200",
})

# Of those, the SoCs with no NAND build published: asking for one finds none.
NOR_ONLY_UBOOT: frozenset[str] = frozenset({
    "hi3516ev100", "gm8126",
    "hi3516cv100", "hi3516cv200", "hi3518cv100", "hi3518ev100", "hi3519v101",
    "hi3520dv200",
})

# Of those, the SoCs whose old u-boot-*-universal.bin must never stand in for
# the -nor build, even offline: it is U-Boot 2010.06, which knows no split
# layout, and install writes the split firmware and loads that U-Boot's
# default environment.
NO_UNIVERSAL_FALLBACK: frozenset[str] = frozenset({"hi3516cv300", "hi3516ev100"}) | CLASSIC_SPLIT_SOCS

# The firmware package a chip installs, where it is not the chip's own: one
# hi3516cv6xx build serves the whole CV6xx family, and hi3516dv500 is the
# hi3519dv500 die. Packages are openipc.<board>-<flash>-<variant>[-split].tgz.
FIRMWARE_PACKAGE_BOARD: dict[str, str] = {
    "hi3516cv608": "hi3516cv6xx",
    "hi3516cv610": "hi3516cv6xx",
    "hi3516cv613": "hi3516cv6xx",
    "hi3516dv500": "hi3519dv500",
    # one gk7205v500 build serves the V500 family, as on NAND
    "gk7205v510": "gk7205v500",
    "gk7205v530": "gk7205v500",
}

# Package boards whose OpenIPC firmware ships the split NOR layout,
# openipc.<board>-nor-<variant>-split.tgz: one firmware.bin (the uImage, then
# the squashfs at the next 64 KiB) written where the boot area ends, which the
# kernel divides into kernel, rootfs and rootfs_data at boot from its own
# device tree. Any U-Boot that loads the kernel from there boots it; their
# OpenIPC/u-boot NOR build also scans the flash and owns mtdparts and bootcmd.
NOR_SPLIT_SOCS: frozenset[str] = frozenset({
    "gk7202v300", "gk7205v200", "gk7205v300", "gk7605v100",
    "hi3516cv6xx", "hi3519dv500",
    "hi3516cv300", "hi3516ev100",
    "hi3516ev200", "hi3518ev300", "hi3516dv200",
    "gk7205v500", "gk7201v200",
    # Split-only, like hi3516cv6xx: its kernel fills the 2 MiB slot, so no
    # fixed-slot package can ship beside the split one.
    "hi3516ev300",
}) | CLASSIC_SPLIT_SOCS

# NOR boot area -- (boot partition size, env partition size) -- where it is
# not OpenIPC's usual 256k(boot),64k(env), keyed by package board. The
# firmware starts where it ends. hi3519dv500's signed boot image is 383 KiB,
# so its board has 512k(boot),256k(env) and the firmware at 0xc0000.
DEFAULT_NOR_BOOT_AREA: tuple[int, int] = (0x40000, 0x10000)
NOR_BOOT_AREAS: dict[str, tuple[int, int]] = {
    "hi3519dv500": (0x80000, 0x40000),
}

FLASH_TYPES: tuple[str, ...] = ("nor", "nand")
DEFAULT_FLASH_TYPE = "nor"

# SoCs booted from a signed composite boot image (GSL + DDR tables + U-Boot)
# publish boot-{chip}[-{variant}]-nor.bin, not a bare U-Boot, and no
# u-boot-{chip}-universal.bin exists for any of them — the URL assumed by
# #112 always 404'd, so auto-download could never work and users had to
# hand-seed the cache.
#
# Variants are board-specific: the hi3516cv610 images carry different DDR
# tables -- 00g/00s share one (512 MB BGA), 10b another, 20g/20s a third
# (128 MB DDR3 QFN) -- and 00s-qfn128 is an 00S on 128 MB DDR3 QFN, with the
# factory table of an H5SVX-50PSD-V2 (#148, OpenIPC/u-boot#302). The chip
# SKU alone does not settle the memory, and nothing in the recovery handshake
# identifies the board, so a variant cannot be guessed -- a chip with more
# than one published image must be requested explicitly as "chip:variant"
# (e.g. hi3516cv610:00g).
BOOT_IMAGE_VARIANTS: dict[str, tuple[str, ...]] = {
    "hi3516cv608": (),  # single image, no variant suffix
    "hi3516cv610": ("00g", "00s", "00s-qfn128", "10b", "20g", "20s"),
    "hi3519dv500": ("dmeb", "dmebpro"),
    # hi3516cv613 and hi3516dv500 have no published boot image yet.
}

# Boot-image SoCs that also publish a NAND build, boot-{chip}-{variant}-nand.bin
# (OpenIPC/u-boot#184): its U-Boot has nand/ubi and the UBI layout. The others'
# one image serves either flash for a RAM boot, so --nand still names it.
BOOT_IMAGE_NAND: frozenset[str] = frozenset({"hi3519dv500"})

# Classic SoCs normally use one universal U-Boot per chip. Some hardware
# needs a different published U-Boot because its DDR cold-init data or memory
# geometry is incompatible with the generic image. Device selectors map to the
# matching hardware artifact while the generic per-chip image remains unchanged.
CLASSIC_UBOOT_VARIANTS: dict[str, dict[str, str]] = {
    "hi3518ev100": {
        "hiwatch-ds-i203": "u-boot-hi3518ev100-ddr3-256m-universal.bin",
    },
}

# Chip aliases: map chip names to the firmware download name
# e.g. hi3518ev201 has its own profile but boots the hi3518ev200 U-Boot.
CHIP_TO_FIRMWARE: dict[str, str] = {
    "hi3518ev201": "hi3518ev200",
    "hi3516dv100": "hi3516dv100",
    "gk7201v300": "gk7205v200",
    "gk7205v210": "gk7205v200",
}


def get_cache_dir(create: bool = True) -> Path:
    """Get platform-appropriate cache directory for downloaded firmware.

    `create=False` just names the directory. Callers that are only searching
    should use it: an unwritable cache location must not stop a lookup that
    would have found the file somewhere else entirely.
    """
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    elif sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    cache_dir = base / "defib" / "firmware"
    if create:
        cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


def _split_variant(chip: str) -> tuple[str, str | None]:
    """Split ``chip[:variant]`` into its parts."""
    base, _, variant = chip.partition(":")
    return base, variant or None


def _strip_variant(chip: str) -> str:
    """Drop the optional ``:variant`` suffix for legacy universal cache names."""
    return _split_variant(chip)[0]


def normalize_flash_type(flash_type: str | None) -> str:
    """Normalize an optional flash type; NOR when the caller does not know."""
    if flash_type is None:
        return DEFAULT_FLASH_TYPE
    normalized = flash_type.strip().lower()
    if normalized not in FLASH_TYPES:
        raise ValueError(
            f"unknown flash type {flash_type!r}; expected one of: "
            + ", ".join(FLASH_TYPES)
        )
    return normalized


def _pinned_classic_variant(chip: str) -> bool:
    """True for a board variant that boots its own CLASSIC_UBOOT_VARIANTS image.

    Such a board (the HiWatch DS-I203's DDR3 hi3518ev100) keeps that
    -universal U-Boot and the fixed slots it boots, whatever its SoC moved to.
    """
    base, variant = _split_variant(chip)
    name = CHIP_TO_FIRMWARE.get(base.lower(), base.lower())
    return variant is not None and variant in CLASSIC_UBOOT_VARIANTS.get(name, {})


def uses_per_flash_type_uboot(chip: str) -> bool:
    """True for SoCs whose U-Boot is published per flash type (nor/nand)."""
    if _pinned_classic_variant(chip):
        return False
    base = _strip_variant(chip).lower()
    return CHIP_TO_FIRMWARE.get(base, base) in PER_FLASH_TYPE_UBOOT


def uses_ubi_nand(chip: str) -> bool:
    """True for SoCs whose NAND install is the UBI-only layout of a -nand.bin.

    The per-flash-type SoCs, less those whose NAND keeps the older layout
    behind their -universal U-Boot (LEGACY_NAND_UBOOT), and the SoCs with a
    NAND boot image (BOOT_IMAGE_NAND): hi3519dv500's NAND U-Boot keeps its
    environment at 0xc0000 and boots /boot/fitImage from the UBI image at
    0x100000, the same layout.
    """
    if _pinned_classic_variant(chip):
        return False
    base = _strip_variant(chip).lower()
    name = CHIP_TO_FIRMWARE.get(base, base)
    if name in BOOT_IMAGE_NAND:
        return True
    return name in PER_FLASH_TYPE_UBOOT and name not in LEGACY_NAND_UBOOT


def package_board(chip: str) -> str:
    """The board name of the firmware package ``chip`` installs."""
    base = _strip_variant(chip).lower()
    name = CHIP_TO_FIRMWARE.get(base, base)
    return FIRMWARE_PACKAGE_BOARD.get(name, name)


def is_boot_image_soc(chip: str) -> bool:
    """True for SoCs recovered with a signed boot image (GSL + DDR + U-Boot),
    the CV6xx-protocol ones, whether or not OpenIPC publishes one for them."""
    return _strip_variant(chip).lower() in CV6XX_SOCS


def supports_nor_split(chip: str) -> bool:
    """True for SoCs whose firmware and NOR U-Boot use the split NOR layout."""
    if _pinned_classic_variant(chip):
        return False
    return package_board(chip) in NOR_SPLIT_SOCS


def nor_boot_area(chip: str) -> tuple[int, int]:
    """``(boot size, env size)`` of ``chip``'s NOR layout; the firmware follows."""
    return NOR_BOOT_AREAS.get(package_board(chip), DEFAULT_NOR_BOOT_AREA)


def asset_name(chip: str, flash_type: str | None = None) -> str | None:
    """Published release filename for a chip, or None if there isn't one.

    Returns None both for chips OpenIPC doesn't build and for a boot-image
    chip named without the variant needed to pick between several board images.

    ``flash_type`` (``"nor"``/``"nand"``) picks the build for SoCs listed in
    PER_FLASH_TYPE_UBOOT and defaults to NOR there. Every other chip publishes
    one image whatever its flash, so the argument does not change its name.
    """
    kind = normalize_flash_type(flash_type)
    base, variant = _split_variant(chip)
    name = CHIP_TO_FIRMWARE.get(base.lower(), base.lower())

    if name in NOVATEK_SOCS:
        return NOVATEK_RECOVERY_ASSET

    classic_variants = CLASSIC_UBOOT_VARIANTS.get(name)
    if variant is not None and classic_variants is not None:
        # A board variant pins its own image; an unknown one names none.
        return classic_variants.get(variant)

    if name in PER_FLASH_TYPE_UBOOT:
        if kind == "nand" and name in NOR_ONLY_UBOOT:
            return None
        if kind == "nand" and name in LEGACY_NAND_UBOOT:
            return f"u-boot-{name}-universal.bin"
        # Board variants (e.g. ``:emmc``) do not change the per-flash build.
        return f"u-boot-{name}-{kind}.bin"

    if name in BOOT_IMAGE_VARIANTS:
        variants = BOOT_IMAGE_VARIANTS[name]
        flash = kind if name in BOOT_IMAGE_NAND else "nor"
        if not variants:
            # Only one image published; any variant suffix is not meaningful.
            return f"boot-{name}-{flash}.bin"
        if variant in variants:
            return f"boot-{name}-{variant}-{flash}.bin"
        return None

    if name in AVAILABLE_FIRMWARE:
        return f"u-boot-{name}-universal.bin"
    return None


def firmware_url(chip: str, flash_type: str | None = None) -> str | None:
    """Get the OpenIPC download URL for a chip, or None if unavailable."""
    name = asset_name(chip, flash_type)
    if name == NOVATEK_RECOVERY_ASSET:
        return f"{NOVATEK_RELEASE_URL}/{name}"
    return f"{OPENIPC_BASE_URL}/{name}" if name else None


def has_firmware(chip: str, flash_type: str | None = None) -> bool:
    """Check if firmware can be obtained for this chip.

    True when OpenIPC publishes an image *or* one is already cached — the
    latter keeps hand-seeded blobs working for chips with no published build.
    """
    return (
        firmware_url(chip, flash_type) is not None
        or get_cached_path(chip, flash_type) is not None
    )


def _legacy_cache_name(chip: str) -> str:
    """Historic cache filename, which assumed every chip used the universal
    naming. Boot-image users were told to seed the cache under this name by #112,
    so keep reading it rather than silently re-downloading over it."""
    base = _strip_variant(chip)
    return f"u-boot-{CHIP_TO_FIRMWARE.get(base, base)}-universal.bin"


def _cached_file(name: str) -> Path | None:
    path = get_cache_dir() / name
    if path.exists() and path.stat().st_size > 0:
        return path
    return None


def _has_hi3536e_ddr_config(data: bytes) -> bool:
    """Built after OpenIPC/u-boot-hi3536dv100#1, whose SPL programs the
    Hi3536E's DDR. Its DMC timing values sit in the SPL's literal pool
    whichever registers the compiler picks; older builds lack them, and on
    a Hi3536E their DDR training resets the chip."""
    spl = data[:0x5000]
    return all(v.to_bytes(4, "little") in spl for v in (0x34421A12, 0x4144B48D))


# Cache entries that a later published build fixed in a way recovery depends
# on. One that fails its check is downloaded again; offline it is still used
# (it works on the boards the fix is not about), with a warning.
_CACHE_CHECKS: dict[str, Callable[[bytes], bool]] = {
    "u-boot-hi3536dv100-universal.bin": _has_hi3536e_ddr_config,
}


def _is_stale(path: Path) -> bool:
    check = _CACHE_CHECKS.get(path.name)
    return check is not None and not check(path.read_bytes())


# A published image is cached once and was then reused for good, so a camera
# whose boot image OpenIPC later fixed kept being installed with the broken
# one (defib#148: the hi3516cv610 20s image gained a WP# fix a day after a
# user had cached it). Each download now records the asset's validators in a
# sidecar, and a cached copy is checked against the release before use.


def _meta_path(path: Path) -> Path:
    return path.with_name(path.name + ".meta")


def _validators(headers: object) -> dict[str, object]:
    get = getattr(headers, "get")
    size = get("Content-Length")
    return {
        "etag": get("ETag"),
        "last_modified": get("Last-Modified"),
        "size": int(size) if size and str(size).isdigit() else None,
    }


def _write_meta(path: Path, validators: dict[str, object]) -> None:
    try:
        _meta_path(path).write_text(json.dumps(validators))
    except OSError:
        pass  # without it the next run compares sizes and dates instead


def _read_meta(path: Path) -> dict[str, object] | None:
    try:
        data = json.loads(_meta_path(path).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _remote_validators(url: str) -> dict[str, object] | None:
    """The published asset's ETag, Last-Modified and size, from a HEAD request,
    or None when they cannot be had (offline, rate-limited, anything else)."""
    try:
        req = urllib.request.Request(
            url, method="HEAD", headers={"User-Agent": "defib/0.1"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return _validators(resp.headers)
    except Exception as e:  # noqa: BLE001 - any failure means "unknown"
        logger.debug("Could not check %s: %s", url, e)
        return None


def _is_current(path: Path, remote: dict[str, object] | None) -> bool:
    """Whether a cached copy still matches the published asset.

    Unknown counts as current: offline, the cache is all there is. With the
    sidecar a download left, the ETag (else Last-Modified) decides. A copy
    cached before sidecars existed is current only if its size matches and
    it is newer than the published file.
    """
    if remote is None:
        return True
    meta = _read_meta(path)
    if meta is not None:
        for key in ("etag", "last_modified"):
            if remote.get(key) and meta.get(key):
                return remote[key] == meta[key]
    size = remote.get("size")
    if isinstance(size, int) and size != path.stat().st_size:
        return False
    modified = remote.get("last_modified")
    if isinstance(modified, str):
        try:
            if parsedate_to_datetime(modified).timestamp() > path.stat().st_mtime:
                return False
        except (TypeError, ValueError):
            pass
    return True


def get_cached_path(
    chip: str,
    flash_type: str | None = None,
    *,
    check_release: bool = True,
) -> Path | None:
    """Get the path to cached firmware, or None if not cached.

    A cached copy of a published image that no longer matches the release
    counts as not cached, so the caller downloads it again: every install,
    burn and recovery path asks here first and downloads only on None.
    ``check_release=False`` skips that network round trip for callers that
    only display what is cached.

    A registered classic board variant must never fall back to the chip-wide
    universal cache entry: doing so could select incompatible DDR init data.

    Per-flash-type SoCs report only their exact ``-nor``/``-nand`` entry, so a
    universal image cached from the retired build cannot shadow the published
    one. download_firmware() still reads that universal entry for NOR, as a
    last resort when the download itself fails.
    """
    base, variant = _split_variant(chip)
    base = base.lower()  # as asset_name() and uses_ubi_nand() read it
    name = CHIP_TO_FIRMWARE.get(base, base)
    candidates: list[str | None] = [asset_name(chip, flash_type)]
    # The legacy universal entry is a NOR-era seed; a NAND request for a SoC
    # that publishes a NAND boot image must not fall back to it.
    nand_boot_image = (
        normalize_flash_type(flash_type) == "nand" and name in BOOT_IMAGE_NAND
    )
    if not uses_per_flash_type_uboot(chip) and not nand_boot_image and not (
        variant is not None and name in CLASSIC_UBOOT_VARIANTS
    ):
        candidates.append(_legacy_cache_name(chip))
    published = asset_name(chip, flash_type)
    for candidate in candidates:
        if not candidate:
            continue
        path = _cached_file(candidate)
        if path is None or _is_stale(path):
            continue
        # Only the published asset itself has a release to match: a legacy
        # or hand-seeded blob has nothing upstream.
        if check_release and candidate == published:
            url = firmware_url(chip, flash_type)
            if url is not None and not _is_current(path, _remote_validators(url)):
                logger.info("Published %s changed since it was cached", candidate)
                return None
        return path
    return None


def pad_to_size(data: bytes, target_size: int, fill: int = 0xFF) -> bytes:
    """Right-pad `data` to `target_size` with `fill` bytes (default 0xFF).

    OpenIPC dropped the historical 1 MiB padding from published U-Boot
    assets (issue #73). Consumers that flash to a fixed-size partition
    must now pad locally to the partition size so trailing flash bytes
    are erased (0xFF), not left at whatever was previously written.
    """
    if len(data) > target_size:
        raise ValueError(
            f"Data is {len(data)} bytes, larger than target {target_size}"
        )
    return data.ljust(target_size, bytes([fill]))


def _unavailable_message(chip: str) -> str:
    """Explain why a chip/variant cannot be resolved to a published asset."""
    base, _ = _split_variant(chip)
    name = CHIP_TO_FIRMWARE.get(base, base)
    variants = BOOT_IMAGE_VARIANTS.get(name)
    if variants:
        return (
            f"'{chip}' needs an explicit board variant — OpenIPC publishes "
            f"{len(variants)} different boot images for {name} and they carry "
            f"different DDR settings, so the right one cannot be guessed. "
            f"Use one of: " + ", ".join(f"{name}:{v}" for v in variants)
            + ". Or use -f/--file to specify a local firmware file."
        )
    classic_variants = CLASSIC_UBOOT_VARIANTS.get(name)
    if classic_variants and _split_variant(chip)[1] is not None:
        return (
            f"Unknown U-Boot variant for '{chip}'. Available variants: "
            + ", ".join(f"{name}:{v}" for v in sorted(classic_variants))
            + ". Or use -f/--file to specify a local firmware file."
        )
    return (
        f"No pre-built firmware available for '{chip}'. "
        f"Use -f/--file to specify a local firmware file."
    )


def download_firmware(
    chip: str,
    on_progress: Callable[[int, int], None] | None = None,
    flash_type: str | None = None,
) -> Path:
    """Download U-Boot firmware from OpenIPC, with caching.

    Args:
        chip: Chip name (e.g., "hi3516ev300").
        on_progress: Optional callback(bytes_downloaded, total_bytes).
        flash_type: "nor" or "nand" for SoCs that publish one U-Boot per
            flash type (NOR when omitted); other chips ignore it.

    Returns:
        Path to the downloaded (or cached) firmware file.

    Raises:
        ValueError: If no firmware is available for this chip.
        ConnectionError: If download fails.
    """
    url = firmware_url(chip, flash_type)
    if url is None:
        # Check the cache before giving up: a chip with no published build may
        # still have a hand-seeded blob.
        cached = get_cached_path(chip, flash_type)
        if cached is not None:
            logger.info("Using cached firmware: %s", cached)
            return cached
        raise ValueError(_unavailable_message(chip))

    name = asset_name(chip, flash_type)
    assert name is not None  # firmware_url() is None otherwise

    # Check cache (get_cached_path() also checks it against the release)
    cached = get_cached_path(chip, flash_type)
    if cached is not None:
        logger.info("Using cached firmware: %s", cached)
        return cached

    # Download
    dest = get_cache_dir() / name
    # A stale entry is about to be replaced, and _download() deletes dest
    # when it fails; keep its bytes to put back if we turn out to be offline.
    stale = _cached_file(name)
    stale_data = stale.read_bytes() if stale is not None else None
    stale_times = (stale.stat().st_atime, stale.stat().st_mtime) if stale else None
    try:
        return _download(url, dest, on_progress)
    except ConnectionError:
        if stale_data is not None:
            _restore(dest, stale_data, stale_times)
            logger.warning(
                "Download of %s failed; using the cached copy, which predates "
                "a fix this chip may need",
                name,
            )
            return dest
        # A universal image cached before the per-flash-type split still boots
        # a NOR board, so keep it usable offline. It is never downloaded, and
        # never used for NAND, whose split layout it carries is retired.
        if (
            uses_per_flash_type_uboot(chip)
            and normalize_flash_type(flash_type) == "nor"
            and package_board(chip) not in NO_UNIVERSAL_FALLBACK
        ):
            legacy = _cached_file(_legacy_cache_name(chip))
            if legacy is not None:
                logger.warning(
                    "Download of %s failed; using cached legacy %s",
                    name, legacy.name,
                )
                return legacy
        raise


def _restore(
    dest: Path, data: bytes, times: tuple[float, float] | None,
) -> None:
    """Put back the copy a failed refresh replaced, with its own timestamps:
    a copy cached before sidecars is judged by its mtime, and a fresh one
    would make it look newer than the release it is not."""
    dest.write_bytes(data)
    if times is not None:
        os.utime(dest, times)


def _download(
    url: str,
    dest: Path,
    on_progress: Callable[[int, int], None] | None = None,
) -> Path:
    """Fetch ``url`` into ``dest``, removing any partial file on failure."""
    logger.info("Downloading firmware from %s", url)

    try:
        req = urllib.request.Request(url, headers={"User-Agent": "defib/0.1"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            validators = _validators(resp.headers)
            size = validators["size"]
            total = size if isinstance(size, int) else 0
            data = bytearray()
            while True:
                chunk = resp.read(8192)
                if not chunk:
                    break
                data.extend(chunk)
                if on_progress and total:
                    on_progress(len(data), total)

        if len(data) < 1024:
            raise ConnectionError(f"Download too small ({len(data)} bytes)")

        dest.write_bytes(data)
        _write_meta(dest, validators)
        logger.info("Downloaded %d bytes to %s", len(data), dest)
        return dest

    except Exception as e:
        # Clean up partial download
        if dest.exists():
            dest.unlink()
        # Every failure is a ConnectionError, which is what the callers'
        # rollback catches: anything else would leave dest deleted.
        if isinstance(e, ConnectionError):
            raise
        raise ConnectionError(f"Failed to download firmware: {e}") from e


# V500-family (gk7205v500/v510/v530) U-Boot is OpenIPC/u-boot's NOR build on
# the OpenIPC/firmware release, as for every other per-flash-type SoC (the
# retired OpenIPC/u-boot-xmedia published it before). defib only needs its
# boot-image header and DDR-init (aux) code to carry the flash agent, and
# those do not depend on the flash type, so the smaller NOR build is the donor.
# Both builds carry the same key area and aux area byte for byte, so the agent
# boot image does not change with the source.


def download_v500_donor(chip: str) -> Path:
    """Fetch (or reuse the cached) V500 U-Boot used as the agent's boot image.

    Raises:
        ConnectionError: If the download fails.
    """
    name = f"u-boot-{_strip_variant(chip).lower()}-nor.bin"
    dest = get_cache_dir() / name
    url = f"{OPENIPC_BASE_URL}/{name}"
    if dest.exists() and _is_current(dest, _remote_validators(url)):
        logger.info("Using cached V500 donor: %s", dest)
        return dest
    # _download() deletes dest when it fails: keep a stale donor's bytes, it
    # still carries the agent.
    stale_data = dest.read_bytes() if dest.exists() else None
    stale_times = (dest.stat().st_atime, dest.stat().st_mtime) if stale_data else None
    try:
        return _download(url, dest)
    except ConnectionError:
        if stale_data is None:
            raise
        _restore(dest, stale_data, stale_times)
        logger.warning("Download of %s failed; using the cached copy", name)
        return dest
