"""Split NOR install (OpenIPC/u-boot openipc-hisilicon): the gk7205v200 family,
hi3516cv6xx and hi3519dv500.

openipc.<board>-nor-<variant>-split.tgz carries one firmware.bin: the uImage,
then the squashfs at the next 64 KiB block. It is written where the board's
boot area ends (0x50000; 0xc0000 on hi3519dv500) and the rest of the chip is
erased; the kernel divides it into kernel, rootfs and
rootfs_data at boot. That U-Boot works out the NOR layout itself, so the env
stage loads its defaults rather than writing fixed-slot mtdparts.
"""

from __future__ import annotations

import hashlib
import zlib
from pathlib import Path

import pytest
import typer

from defib.install import InstallRequest
from defib.install.firmware import load_firmware_bundle, split_image_end
from tests.test_nand_ubi_install import FACTORY_MAC, _patch_install, _write_tar

BLOCK = 0x10000
CHIP_8M = 8 * 1024 * 1024


def _split_image(kernel_size: int = 0x18000, squashfs_used: int = 0x2F000) -> bytes:
    """A uImage whose header and data round up to 0x20000, then a squashfs there."""
    data = kernel_size - 64
    kernel = b"\x27\x05\x19\x56" + b"\x00" * 8 + data.to_bytes(4, "big")
    kernel = (kernel + b"\x00" * 16 + b"Linux-4.9.37-gk7205v200").ljust(64, b"\x00")
    kernel = kernel.ljust((kernel_size + BLOCK - 1) // BLOCK * BLOCK, b"\xab")
    squashfs = b"hsqs" + b"\x00" * 36 + squashfs_used.to_bytes(8, "little")
    squashfs = squashfs.ljust((squashfs_used + BLOCK - 1) // BLOCK * BLOCK, b"\xcd")
    return kernel + squashfs


def _split_package(path: Path, board: str = "gk7205v200", image: bytes | None = None,
                   md5: str | None = None) -> Path:
    image = _split_image() if image is None else image
    digest = md5 or hashlib.md5(image).hexdigest()
    _write_tar(path, {
        f"firmware.bin.{board}.md5sum": f"{digest}  firmware.bin.{board}\n".encode(),
        f"firmware.bin.{board}": image,
    })
    return path


class FakeNorUBoot:
    """An OpenIPC/u-boot NOR console over a byte-accurate 8 MiB chip."""

    def __init__(self) -> None:
        self.commands: list[str] = []
        self.tftp_files: dict[str, bytes] = {}
        self.ram = b""
        self.flash = bytearray(b"\x5a" * CHIP_8M)  # an old layout's leftovers
        # totalmem as this U-Boot sets it at boot, from the DRAM it measured.
        self.env: dict[str, str] = {
            "ethaddr": FACTORY_MAC, "mtdparts": "saved", "totalmem": "128M",
        }

    def reply(self, command: str) -> str:
        return "".join(self._one(part.strip()) for part in command.split(";")) or "\nOpenIPC # "

    def _one(self, command: str) -> str:
        self.commands.append(command)
        prompt = "\nOpenIPC # "
        words = command.split()
        if not words:
            return ""
        if command == "sf lock 0":
            # This U-Boot's sf has no lock subcommand: echo, then the table.
            return ("sf lock 0\nsf - SPI flash sub-system\n\nUsage:\n"
                    "sf probe [[bus:]cs] [hz] [mode] - init flash device\n"
                    "sf protect lock/unlock sector len - protect/unprotect" + prompt)
        if command == "sf probe 0":
            # Probed at boot already: says nothing, as on the cameras.
            return prompt
        if words[0] in ("tftpboot", "tftp"):
            self.ram = self.tftp_files[words[-1]]
            return f"Bytes transferred = {len(self.ram)} (hex)" + prompt
        if words[0] == "crc32":
            size = int(words[2], 16)
            return f"crc32 for {words[1]} ... ==> {zlib.crc32(self.ram[:size]):08x}" + prompt
        if words[:2] == ["sf", "erase"]:
            off, size = int(words[2], 16), int(words[3], 16)
            assert off + size <= len(self.flash)
            self.flash[off:off + size] = b"\xff" * size
            return f"SF: {size} bytes @ {off:#x} Erased: OK" + prompt
        if words[:2] == ["sf", "write"]:
            off, size = int(words[3], 16), int(words[4], 16)
            self.flash[off:off + size] = self.ram[:size]
            return f"SF: {size} bytes @ {off:#x} Written: OK" + prompt
        if words[:2] == ["sf", "read"]:
            off, size = int(words[3], 16), int(words[4], 16)
            if off + size > len(self.flash):
                return "Offset exceeds device limit\nsf - SPI flash sub-system\n\nUsage:" + prompt
            self.ram = bytes(self.flash[off:off + size])
            return f"SF: {size} bytes @ {off:#x} Read: OK" + prompt
        if words[0] == "printenv":
            key = words[1]
            if key in self.env:
                return f"{key}={self.env[key]}" + prompt
            return f'## Error: "{key}" not defined' + prompt
        if words[0] == "setenv":
            self.env[words[1]] = " ".join(words[2:])
            return prompt
        if command == "env default -a":
            self.env = {"bootcmd": "run bootflash"}
            return "## Resetting to default environment" + prompt
        if command == "saveenv":
            return "Saving Environment to SPI Flash... OK" + prompt
        if command == "reset":
            return "resetting ..."
        return prompt


def _seed_cache(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr("sys.platform", "linux")
    from defib.firmware import get_cache_dir

    cache = get_cache_dir()
    for soc in ("gk7205v200", "hi3516ev300"):
        (cache / f"u-boot-{soc}-nor.bin").write_bytes(b"N" * 0x36000)
        (cache / f"u-boot-{soc}-universal.bin").write_bytes(b"X" * 0x30000)
    # Signed boot images; hi3519dv500's is 383 KiB, past a 256 KiB boot partition.
    (cache / "u-boot-hi3516cv610-20s-nor.bin").write_bytes(b"C" * 0x3A000)
    (cache / "u-boot-hi3519dv500-dmeb-nor.bin").write_bytes(b"D" * 0x5FC00)


async def _install(monkeypatch, tmp_path, firmware: Path, *, chip: str = "gk7205v200",
                   chip_size: int = CHIP_8M,
                   **kwargs) -> tuple[FakeNorUBoot, dict[str, object]]:
    from defib.install.orchestrator import run_install

    _seed_cache(monkeypatch, tmp_path)
    device = FakeNorUBoot()
    device.flash = bytearray(b"\x5a" * chip_size)
    seen = _patch_install(monkeypatch, device)
    await run_install(InstallRequest(
        chip=chip, firmware_path=str(firmware), port="COM15", nic="eth0",
        output="json", **kwargs,
    ))
    return device, seen


# --- the package --------------------------------------------------------------

def test_split_package_is_recognised(tmp_path):
    bundle = load_firmware_bundle(_split_package(tmp_path / "fw.tgz"), boards={"gk7205v200"})
    assert bundle.split
    assert bundle.rootfs_name == "firmware.bin.gk7205v200"
    assert bundle.rootfs == _split_image()
    assert bundle.kernel == b""
    assert split_image_end(bundle.rootfs) == 0x50000


def test_split_package_md5_mismatch(tmp_path):
    with pytest.raises(ValueError, match="MD5 mismatch"):
        load_firmware_bundle(_split_package(tmp_path / "fw.tgz", md5="0" * 32))


def test_split_package_for_another_board(tmp_path):
    with pytest.raises(ValueError, match="built for gk7205v300"):
        load_firmware_bundle(
            _split_package(tmp_path / "fw.tgz", board="gk7205v300"), boards={"gk7205v200"}
        )


@pytest.mark.parametrize("image, reason", [
    (b"\xd0\x0d\xfe\xed" + b"\x00" * 0x1FFFC, "does not start with a uImage"),
    (_split_image()[:0x20000] + b"\x00" * 0x30000, "no squashfs"),
    (_split_image() + b"\x00" * BLOCK, "runs past the end of its squashfs"),
    (_split_image()[:0x20000 + 0x2E000], "truncated"),
    (_split_image(kernel_size=64)[:0x40] + b"\x00" * (BLOCK - 0x40) + _split_image()[0x20000:],
     "holds no kernel"),
], ids=["uimage", "no-squashfs", "trailing-bytes", "truncated", "empty-kernel"])
def test_split_package_shape_is_checked(tmp_path, image, reason):
    with pytest.raises(ValueError, match=reason):
        load_firmware_bundle(_split_package(tmp_path / "fw.tgz", image=image))


# --- the install --------------------------------------------------------------

@pytest.mark.asyncio
async def test_split_install_writes_firmware_bin_over_the_whole_chip(monkeypatch, tmp_path):
    firmware = _split_package(tmp_path / "openipc.gk7205v200-nor-lite-split.tgz")
    device, seen = await _install(monkeypatch, tmp_path, firmware)

    assert Path(str(seen["burned"])).name == "u-boot-gk7205v200-nor.bin"
    assert sorted(device.tftp_files) == ["r", "u"]
    assert seen["done_count"] == 2
    image = _split_image()
    assert bytes(device.flash[0x50000:0x50000 + len(image)]) == image
    # Nothing of the old layout is left for U-Boot's scan or the overlay.
    assert bytes(device.flash[0x50000 + len(image):]) == b"\xff" * (CHIP_8M - 0x50000 - len(image))
    # The chip size came from reads, since sf probe says nothing.
    assert "sf read 0x42000000 0x7ffff0 0x10" in device.commands
    assert "sf erase 0x50000 0x7b0000" in device.commands
    # U-Boot's own defaults, the MAC carried across; no fixed-slot env.
    assert "env default -a" in device.commands
    assert device.env.get("ethaddr") == FACTORY_MAC
    assert device.env.get("totalmem") == "128M"
    assert not any(c.startswith("setenv mtdparts") for c in device.commands)
    assert not any("bootcmdnor" in c for c in device.commands)


@pytest.mark.asyncio
async def test_split_install_behind_a_larger_boot_area(monkeypatch, tmp_path):
    """hi3519dv500: 512k boot, 256k env, firmware.bin from 0xc0000."""
    chip_16m = 16 * 1024 * 1024
    firmware = _split_package(tmp_path / "openipc.hi3519dv500-nor-ultimate-split.tgz",
                              board="hi3519dv500")
    device, seen = await _install(monkeypatch, tmp_path, firmware,
                                  chip="hi3519dv500:dmeb", chip_size=chip_16m)

    assert Path(str(seen["burned"])).name == "u-boot-hi3519dv500-dmeb-nor.bin"
    # The whole signed boot image, padded to its 512 KiB partition.
    assert bytes(device.flash[:0x80000]) == b"D" * 0x5FC00 + b"\xff" * (0x80000 - 0x5FC00)
    image = _split_image()
    assert bytes(device.flash[0xC0000:0xC0000 + len(image)]) == image
    assert bytes(device.flash[0xC0000 + len(image):]) == (
        b"\xff" * (chip_16m - 0xC0000 - len(image))
    )
    assert f"sf erase 0xc0000 0x{chip_16m - 0xC0000:x}" in device.commands


@pytest.mark.asyncio
async def test_split_install_of_a_family_package(monkeypatch, tmp_path):
    """hi3516cv610 installs the one hi3516cv6xx build, at 0x50000."""
    firmware = _split_package(tmp_path / "openipc.hi3516cv6xx-nor-lite-split.tgz",
                              board="hi3516cv6xx")
    device, seen = await _install(monkeypatch, tmp_path, firmware, chip="hi3516cv610:20s")

    assert Path(str(seen["burned"])).name == "u-boot-hi3516cv610-20s-nor.bin"
    image = _split_image()
    assert bytes(device.flash[0x50000:0x50000 + len(image)]) == image
    assert "sf erase 0x50000 0x7b0000" in device.commands


@pytest.mark.asyncio
async def test_fixed_slot_package_behind_a_larger_boot_area_is_refused(
    monkeypatch, tmp_path, capsys
):
    firmware = tmp_path / "openipc.hi3519dv500-nor-ultimate.tgz"
    _write_tar(firmware, {"uImage.hi3519dv500": b"K" * 1024,
                          "rootfs.squashfs.hi3519dv500": b"R" * 2048})
    with pytest.raises(typer.Exit) as exc:
        await _install(monkeypatch, tmp_path, firmware, chip="hi3519dv500:dmeb")
    assert exc.value.exit_code == 2
    assert "install the split NOR package" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_fixed_slot_install_on_this_uboot_keeps_its_bootcmd(monkeypatch, tmp_path):
    """The openipc-hisilicon environment has no bootcmdnor to point bootcmd at."""
    firmware = tmp_path / "openipc.gk7205v200-nor-lite.tgz"
    _write_tar(firmware, {"uImage.gk7205v200": b"K" * 1024,
                          "rootfs.squashfs.gk7205v200": b"R" * 2048})
    device, _ = await _install(monkeypatch, tmp_path, firmware)

    assert bytes(device.flash[0x50000:0x50400]) == b"K" * 1024
    assert bytes(device.flash[0x250000:0x250800]) == b"R" * 2048
    assert "env default -a" in device.commands
    assert device.env.get("bootcmd") == "run bootflash"
    assert not any("bootcmdnor" in c for c in device.commands)


@pytest.mark.asyncio
async def test_split_kernel_and_rootfs_data_stages_write_nothing(monkeypatch, tmp_path):
    firmware = _split_package(tmp_path / "fw.tgz")
    device, seen = await _install(monkeypatch, tmp_path, firmware,
                                  stages=("kernel", "rootfs-data"))
    assert not any(c.startswith(("sf erase", "sf write")) for c in device.commands)
    assert "done_count" not in seen


@pytest.mark.asyncio
async def test_split_image_too_big_for_the_chip(monkeypatch, tmp_path):
    image = _split_image(kernel_size=0x18000, squashfs_used=0x7B0000 - 0x20000)  # ends at the chip end
    firmware = _split_package(tmp_path / "fw.tgz", image=image)
    with pytest.raises(typer.Exit):
        await _install(monkeypatch, tmp_path, firmware)


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs, code", [
    ({"chip": "hi3536dv100"}, 2),
    # NAND here is the UBI layout, whose package loader names the mistake.
    ({"nand": True}, 1),
    ({"wipe_rootfs_data": True, "stages": ("rootfs-data",)}, 2),
])
async def test_split_install_refusals(monkeypatch, tmp_path, capsys, kwargs, code):
    board = "hi3536dv100" if kwargs.get("chip") == "hi3536dv100" else "gk7205v200"
    firmware = _split_package(tmp_path / "fw.tgz", board=board)
    with pytest.raises(typer.Exit) as exc:
        await _install(monkeypatch, tmp_path, firmware, **kwargs)
    assert exc.value.exit_code == code
    if kwargs.get("nand"):
        assert "cannot be installed on NAND" in capsys.readouterr().out


def test_aliased_chip_accepts_the_nand_package_it_is_published_under():
    from defib.install.layout import ubi_nand_boards

    assert "gk7205v200" in ubi_nand_boards("gk7205v210")
    assert "gk7205v500" in ubi_nand_boards("gk7205v510")


def test_gk7201v200_installs_its_own_build():
    """gk7201v200 publishes its own U-Boot (nor and nand) and firmware, on the
    gk7205v500 kernel tree with the split layout; it is no gk7205v200 alias."""
    from defib.firmware import (
        CHIP_TO_FIRMWARE, PER_FLASH_TYPE_UBOOT, asset_name, package_board,
        supports_nor_split,
    )
    from defib.install.layout import split_boards, ubi_nand_boards

    assert "gk7201v200" not in CHIP_TO_FIRMWARE
    assert "gk7201v200" in PER_FLASH_TYPE_UBOOT
    assert package_board("gk7201v200") == "gk7201v200"
    assert supports_nor_split("gk7201v200")
    assert split_boards("gk7201v200") == {"gk7201v200"}
    assert ubi_nand_boards("gk7201v200") == {"gk7201v200"}
    assert asset_name("gk7201v200", "nor") == "u-boot-gk7201v200-nor.bin"
    assert asset_name("gk7201v200", "nand") == "u-boot-gk7201v200-nand.bin"


@pytest.mark.asyncio
async def test_split_erase_timeout_scales_with_the_chip(monkeypatch, tmp_path):
    """0x50000 to the end of a 32 MiB chip is 507 blocks, not one partition."""
    import defib.flashdump

    timeouts: dict[str, float] = {}
    firmware = _split_package(tmp_path / "fw.tgz")
    device = FakeNorUBoot()
    device.flash = bytearray(b"\x5a" * 32 * 1024 * 1024)
    _seed_cache(monkeypatch, tmp_path)
    _patch_install(monkeypatch, device)

    async def send(transport_obj, command: str, timeout: float = 0.0, **kw):
        timeouts[command] = timeout
        if command.startswith("sf read") and "0x10" == command.split()[-1]:
            device.commands.append(command)
            return "SF: 16 bytes Read: OK\nOpenIPC # "
        return device.reply(command)

    monkeypatch.setattr(defib.flashdump, "send_command", send)
    from defib.install.orchestrator import run_install

    global CHIP_8M
    saved, CHIP_8M = CHIP_8M, 32 * 1024 * 1024
    try:
        await run_install(InstallRequest(
            chip="gk7205v200", firmware_path=str(firmware), port="COM15", nic="eth0",
            output="json", stages=("rootfs",),
        ))
    finally:
        CHIP_8M = saved
    assert timeouts["sf erase 0x50000 0x1fb0000"] >= 0x1FB0000 / 0x10000


def test_package_board_and_boot_area_are_data():
    from defib.firmware import nor_boot_area, package_board, supports_nor_split
    from defib.install.layout import nor_layout, split_boards

    assert package_board("hi3516cv610:00g") == "hi3516cv6xx"
    assert package_board("hi3516dv500") == "hi3519dv500"
    assert package_board("gk7205v210") == "gk7205v200"
    assert "hi3516cv6xx" in split_boards("hi3516cv608")
    for chip in ("hi3516cv608", "hi3516cv610", "hi3516cv613", "hi3519dv500",
                 "hi3516dv500", "gk7205v200", "hi3516cv300", "hi3516ev100",
                 "hi3516ev200", "hi3518ev300", "hi3516dv200",
                 "gk7205v500", "gk7205v510", "gk7205v530"):
        assert supports_nor_split(chip), chip
    assert package_board("gk7205v530") == "gk7205v500"
    assert "gk7205v500" in split_boards("gk7205v510")
    assert nor_boot_area("hi3516cv300") == (0x40000, 0x10000)
    assert supports_nor_split("hi3516ev300")
    # The classic HiSilicon parts, split since OpenIPC/website#596.
    for chip in ("hi3516av100", "hi3516av200", "hi3516av300", "hi3516cv100",
                 "hi3516cv200", "hi3516cv500", "hi3516dv100", "hi3516dv300",
                 "hi3518cv100", "hi3518ev100", "hi3518ev200", "hi3518ev201",
                 "hi3519v101", "hi3520dv200"):
        assert supports_nor_split(chip), chip
        assert nor_boot_area(chip) == (0x40000, 0x10000), chip
    assert not supports_nor_split("hi3536dv100")
    assert not supports_nor_split("hi3518ev100:hiwatch-ds-i203")

    assert nor_boot_area("hi3516cv610") == (0x40000, 0x10000)
    assert nor_boot_area("hi3516dv500") == (0x80000, 0x40000)
    layout = nor_layout(16, nor_boot_area("hi3519dv500"))
    assert layout["env"] == (0x80000, 0x40000)
    assert layout["kernel"] == (0xC0000, 0)
    assert layout["rootfs"] == (0xC0000, 16 * 1024 * 1024 - 0xC0000)
    assert nor_layout(16, nor_boot_area("hi3516cv610"))["kernel"] == (0x50000, 0x300000)
