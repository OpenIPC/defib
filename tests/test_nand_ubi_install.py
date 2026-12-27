"""UBI-only NAND install for the u-boot-xmedia SoCs (hi3516ev300 & co.).

Layout: 0x000000 boot 768K, 0x0C0000 env 256K, 0x100000 ubi to the chip end.
The NAND U-Boot's default environment owns mtdparts/bootcmd/bootargs, so the
installer must only write U-Boot and the UBI image, and carry the MAC across.
"""

from __future__ import annotations

import hashlib
import io
import tarfile
import zlib
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import typer

from defib.firmware import pad_to_size
from defib.install import InstallRequest
from defib.install.firmware import load_firmware_bundle
from defib.install.layout import (
    NAND_UBI_LAYOUT,
    NAND_UBI_OFFSET,
    mtdparts_partition_offset,
    ubi_nand_boards,
    parse_nand_erase_range,
    uboot_reports_ok,
)
from defib.recovery.events import RecoveryResult
from defib.transport.base import Transport, TransportTimeout

RAM = 0x42000000
UBI_IMAGE = b"UBI#" + b"\x01" * 0x1FFFC + b"\xff" * 0x20000  # two 128 KiB PEBs
FACTORY_MAC = "00:12:34:56:78:9a"
XMEDIA_MTDPARTS = "mtdparts=hinand:768k(boot),256k(env),-(ubi)"


def _write_tar(path: Path, members: dict[str, bytes]) -> None:
    with tarfile.open(path, "w:gz") as archive:
        for name, payload in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))


LEB = 0x20000 - 2 * 2048  # 128 KiB blocks, 2 KiB pages


def _ubifs(min_io: int = 2048, leb: int = LEB, size: int = 4096) -> bytes:
    """A UBIFS image's start: its superblock node (type 6 at byte 20), with
    the min. I/O unit and LEB size it was made for at bytes 32 and 36."""
    head = (
        b"\x31\x18\x10\x06" + b"\x00" * 16 + bytes([6]) + b"\x00" * 11
        + min_io.to_bytes(4, "little") + leb.to_bytes(4, "little")
    )
    return head + b"\x00" * (size - len(head))


UBIFS_IMAGE = _ubifs()


def _nand_package(path: Path, board: str = "hi3516ev300", *, with_ubi: bool = True) -> Path:
    """Shape of openipc.<board>-nand-<variant>.tgz: no uImage, no squashfs.

    ``with_ubi=False`` is the package since OpenIPC/firmware#3253: the
    UBIFS image alone, without rootfs.ubi.
    """
    fit = b"F" * 4096
    ubifs = UBIFS_IMAGE
    members = {
        f"fitImage.{board}": fit,
        f"fitImage.{board}.md5sum": f"{hashlib.md5(fit).hexdigest()}  fitImage.{board}\n".encode(),
        f"rootfs.ubifs.{board}": ubifs,
        f"rootfs.ubifs.{board}.md5sum": (
            f"{hashlib.md5(ubifs).hexdigest()}  rootfs.ubifs.{board}\n".encode()
        ),
    }
    if with_ubi:
        members[f"rootfs.ubi.{board}"] = UBI_IMAGE
        members[f"rootfs.ubi.{board}.md5sum"] = (
            f"{hashlib.md5(UBI_IMAGE).hexdigest()}  rootfs.ubi.{board}\n".encode()
        )
    _write_tar(path, members)
    return path


class ShellTransport(Transport):
    def __init__(self) -> None:
        self.rx = bytearray()
        self.closed = False

    async def read(self, size: int, timeout: float | None = None) -> bytes:
        if not self.rx:
            raise TransportTimeout("no data")
        data = bytes(self.rx[:size])
        del self.rx[:size]
        return data

    async def write(self, data: bytes) -> None:
        if b"\x03" in data:
            self.rx.extend(b"OpenIPC # ")

    async def flush_input(self) -> None:
        self.rx.clear()

    async def flush_output(self) -> None:
        return None

    async def bytes_waiting(self) -> int:
        return len(self.rx)

    async def close(self) -> None:
        self.closed = True


class FakeNandUBoot:
    """Just enough of a u-boot-xmedia NAND console to drive run_install."""

    def __init__(
        self,
        *,
        mtdparts: str | None = XMEDIA_MTDPARTS,
        erase_part_supported: bool = True,
        size: int = 0x8000000,
        bad_blocks: tuple[int, ...] = (),
        ubi_avail_pebs: int = 900,
        ubi_leb: int = LEB,
        ubi_write_error: bool = False,
        page_size: int = 2048,
    ) -> None:
        self.commands: list[str] = []
        self.tftp_files: dict[str, bytes] = {}
        self.ram = b""
        self.flash: dict[int, bytes] = {}
        self.env: dict[str, str] = {"ethaddr": FACTORY_MAC}
        if mtdparts is not None:
            self.env["mtdparts"] = mtdparts
        self.erase_part_supported = erase_part_supported
        self.size = size
        self.bad_blocks = bad_blocks
        # UBI as U-Boot's cmd/ubi.c reports it: what a fresh device can give
        # its volumes, and what each volume holds.
        self.ubi_avail_pebs = ubi_avail_pebs
        self.ubi_leb = ubi_leb
        self.ubi_attached = False
        self.page_size = page_size
        self.volumes: dict[str, int] = {}
        self.volume_data: dict[str, bytes] = {}
        self.ubi_write_error = ubi_write_error

    def reply(self, command: str) -> str:
        self.commands.append(command)
        prompt = "\nOpenIPC # "
        words = command.split()
        if command == "nand info":
            return (
                "Device 0: nand0, sector size 128 KiB\n"
                f"  Page size      {self.page_size} b\n  OOB size          64 b" + prompt
            )
        if words[:2] == ["nand", "read.raw"]:
            if int(words[3], 16) >= self.size:
                return "Offset exceeds device limit" + prompt
            return " 2112 bytes read: OK" + prompt
        if command == "nand bad":
            lines = "".join(f"  {b:08x}\n" for b in self.bad_blocks)
            return "\nDevice 0 bad blocks:\n" + lines + prompt
        if words[0] in ("tftpboot", "tftp"):
            self.ram = self.tftp_files[words[-1]]
            return f"Bytes transferred = {len(self.ram)} (hex)" + prompt
        if words[0] == "crc32":
            size = int(words[2], 16)
            crc = zlib.crc32(self.ram[:size]) & 0xFFFFFFFF
            return f"crc32 for {words[1]} ... ==> {crc:08x}" + prompt
        if words[0] == "printenv":
            key = words[1]
            if key in self.env:
                return f"{key}={self.env[key]}" + prompt
            return f'## Error: "{key}" not defined' + prompt
        if words[0] == "setenv":
            self.env[words[1]] = " ".join(words[2:])
            return prompt
        if command == "env default -a":
            self.env = {"mtdparts": XMEDIA_MTDPARTS, "bootcmd": "default"}
            return "## Resetting to default environment" + prompt
        if command == "nand erase.part ubi":
            if not self.erase_part_supported:
                return "Usage:\nnand - NAND sub-system" + prompt
            return (
                "\nNAND erase.part: device 0 offset 0x100000, size 0x7f00000\n"
                "Erasing at 0x7fe0000 -- 100% complete.\nOK" + prompt
            )
        if command == "nand erase 0x100000":
            return (
                "\nNAND erase: device 0 offset 0x100000, size 0x7f00000\n"
                "Erasing at 0x7fe0000 -- 100% complete.\nOK" + prompt
            )
        if words[:2] == ["nand", "erase"]:
            return "Erasing at 0x0 -- 100% complete.\nOK" + prompt
        if words[0] == "nand" and words[1].startswith("write"):
            offset, size = int(words[3], 16), int(words[4], 16)
            self.flash[offset] = self.ram[:size]
            return f" {size} bytes written: OK" + prompt
        if words[:2] == ["nand", "read"]:
            offset, size = int(words[3], 16), int(words[4], 16)
            self.ram = self.flash[offset][:size].ljust(size, b"\xff")
            return f" {size} bytes read: OK" + prompt
        if command == "ubi detach":
            self.ubi_attached = False
            return prompt
        if command == "ubi part ubi":
            if self.ubi_attached:
                return "UBI partition 'ubi' already selected" + prompt
            self.ubi_attached = True
            # The banner of drivers/mtd/ubi/attach.c and build.c, as U-Boot
            # prints it on a freshly erased partition.
            return (
                "ubi0: attaching mtd2\n"
                "ubi0: scanning is finished\n"
                "ubi0: empty MTD device detected\n"
                "ubi0: attached mtd2 (name \"ubi\", size 127 MiB)\n"
                f"ubi0: PEB size: 131072 bytes (128 KiB), LEB size: {self.ubi_leb} bytes\n"
                "ubi0: min./max. I/O unit sizes: 2048/2048, sub-page size 2048\n"
                "ubi0: VID header offset: 2048 (aligned 2048), data offset: 4096\n"
                "ubi0: good PEBs: 1016, bad PEBs: 0, corrupted PEBs: 0\n"
                "ubi0: user volume: 0, internal volumes: 1, max. volumes count: 128\n"
                "ubi0: max/mean erase counter: 1/0, WL threshold: 4096, "
                "image sequence number: 0\n"
                f"ubi0: available PEBs: {self.ubi_avail_pebs}, total reserved PEBs: 24, "
                "PEBs reserved for bad PEB handling: 20" + prompt
            )
        if words[:2] == ["ubi", "create"]:
            want = int(words[3], 16)
            if not want:
                lebs = self.ubi_avail_pebs
                head = f"No size specified -> Using max size ({lebs * self.ubi_leb})\n"
            else:
                lebs = -(-want // self.ubi_leb)
                head = ""
            head += f"Creating dynamic volume {words[2]} of size {want or lebs * self.ubi_leb}\n"
            if lebs > self.ubi_avail_pebs or lebs == 0:
                return (
                    head + "ubi0 error: ubi_create_volume: not enough PEBs, "
                    f"only {self.ubi_avail_pebs} available" + prompt
                )
            self.ubi_avail_pebs -= lebs
            self.volumes[words[2]] = lebs
            return head + prompt
        if words[:2] == ["ubi", "write"]:
            name, size = words[3], int(words[4], 16)
            if self.ubi_write_error:
                return "ubi0 error: ubi_io_write: error -5 while writing" + prompt
            self.volume_data[name] = self.ram[:size]
            return f"{size} bytes written to volume {name}" + prompt
        if words[:2] == ["ubi", "read"]:
            name, size = words[3], int(words[4], 16)
            self.ram = self.volume_data[name][:size]
            return f"Read {size} bytes from volume {name} to {words[2]}" + prompt
        if command == "saveenv":
            return "Saving Environment to NAND...\nWriting to NAND... OK" + prompt
        if command == "reset":
            return "resetting ..."
        return prompt


def _patch_install(monkeypatch, device: FakeNandUBoot) -> dict[str, object]:
    import defib.flashdump
    import defib.network.ip_manager
    import defib.network.tftp_server
    import defib.recovery.session
    import defib.transport.serial_platform

    transport = ShellTransport()
    seen: dict[str, object] = {"transport": transport}

    class FakeRecoverySession:
        def __init__(self, *args, **kwargs) -> None:
            seen["burned"] = kwargs.get("firmware_path")

        async def run(self, transport_obj, **kwargs):
            assert transport_obj is transport
            return RecoveryResult(success=True)

    async def fake_create_transport(port: str):
        return transport

    @asynccontextmanager
    async def fake_temporary_ip(interface: str, ip: str, netmask: str):
        yield

    class FakeTFTPTransport:
        def close(self) -> None:
            pass

    class FakeTFTPProtocol:
        def __init__(self, files):
            self._files = files

        def set_max_blocksize(self, blocksize: int) -> None:
            raise AssertionError("no retry expected")

    async def fake_start_tftp_server(*, files, bind_addr, port, done_count):
        seen["done_count"] = done_count
        device.tftp_files = dict(files)
        return FakeTFTPTransport(), FakeTFTPProtocol(device.tftp_files)

    async def fake_send_command(transport_obj, command: str, timeout: float = 0.0, **kw):
        assert transport_obj is transport
        return device.reply(command)

    monkeypatch.setattr(defib.flashdump, "send_command", fake_send_command)
    monkeypatch.setattr(defib.recovery.session, "RecoverySession", FakeRecoverySession)
    monkeypatch.setattr(
        defib.transport.serial_platform, "create_transport", fake_create_transport
    )
    monkeypatch.setattr(
        defib.transport.serial_platform, "normalize_port_name", lambda port: port
    )
    monkeypatch.setattr(defib.network.ip_manager, "temporary_ip", fake_temporary_ip)
    monkeypatch.setattr(
        defib.network.tftp_server, "start_tftp_server", fake_start_tftp_server
    )
    return seen


def _seed_cache(monkeypatch, tmp_path: Path) -> Path:
    """Cache holding both builds plus a stale universal image."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr("sys.platform", "linux")
    from defib.firmware import get_cache_dir

    cache = get_cache_dir()
    (cache / "u-boot-hi3516ev300-nor.bin").write_bytes(b"R" * 0x30000)
    (cache / "u-boot-hi3516ev300-nand.bin").write_bytes(b"N" * 0x40000)
    (cache / "u-boot-hi3516ev300-universal.bin").write_bytes(b"X" * 0x30000)
    return cache


# The exact console sequence a full hi3516ev300 NAND install sends (default
# stage plan: uboot, kernel, rootfs, rootfs-data, env, reset).
# The size probe of a 128 MiB chip: one raw page read at the last block of
# each power of two, until U-Boot says the offset is past the end.
NAND_PROBE_128M = [
    f"nand read.raw 0x{RAM:x} 0x{size - 0x20000:x} 1"
    for size in (1 << 24, 1 << 25, 1 << 26, 1 << 27, 1 << 28)
]

EXPECTED_HI3516EV300_NAND_SEQUENCE = [
    "nand info",
    *NAND_PROBE_128M,
    "nand bad",
    "setenv ipaddr 192.168.1.20",
    "setenv serverip 192.168.1.10",
    # uboot: u-boot-hi3516ev300-nand.bin, padded host-side to 0xC0000
    f"tftpboot 0x{RAM:x} u",
    f"crc32 0x{RAM:x} 0xc0000",
    "nand erase 0x0 0xc0000",
    f"nand write 0x{RAM:x} 0x0 0xc0000",
    # kernel and rootfs-data: no-ops, the UBI image carries both
    # rootfs: the whole rootfs.ubi.<board>
    f"tftpboot 0x{RAM:x} r",
    f"crc32 0x{RAM:x} 0x40000",
    "printenv mtdparts",
    "nand erase.part ubi",
    f"nand write.trimffs 0x{RAM:x} 0x100000 0x40000",
    f"nand read 0x{RAM:x} 0x100000 0x40000",
    f"crc32 0x{RAM:x} 0x40000",
    # env: start from the new U-Boot's defaults, keep the camera's MAC
    "printenv ethaddr",
    "env default -a",
    "printenv ethaddr",
    f"setenv ethaddr {FACTORY_MAC}",
    "saveenv",
    "reset",
]


@pytest.mark.asyncio
async def test_hi3516ev300_nand_install_command_sequence(monkeypatch, tmp_path):
    from defib.install.orchestrator import run_install

    _seed_cache(monkeypatch, tmp_path)
    device = FakeNandUBoot()
    seen = _patch_install(monkeypatch, device)

    await run_install(
        InstallRequest(
            chip="hi3516ev300",
            firmware_path=str(_nand_package(tmp_path / "openipc.hi3516ev300-nand-lite.tgz")),
            port="COM15",
            nic="eth0",
            nand=True,
            output="json",
        )
    )

    assert device.commands == EXPECTED_HI3516EV300_NAND_SEQUENCE
    joined = "\n".join(device.commands)
    for forbidden in (
        "setenv mtdparts", "setenv mtdids", "setenv bootcmd", "setenv bootargs",
        "ubi create", "ubi write", "ubi part",
    ):
        assert forbidden not in joined

    # Burned and installed the NAND build, never the stale universal image.
    assert Path(str(seen["burned"])).name == "u-boot-hi3516ev300-nand.bin"
    assert seen["done_count"] == 2
    assert set(device.tftp_files) == {"u", "r"}
    assert device.tftp_files["u"] == pad_to_size(b"N" * 0x40000, 0xC0000)
    assert device.tftp_files["r"] == UBI_IMAGE
    assert device.flash[0x100000] == UBI_IMAGE
    assert device.env["ethaddr"] == FACTORY_MAC
    assert seen["transport"].closed is True  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_nand_install_falls_back_to_erase_to_chip_end(monkeypatch, tmp_path):
    from defib.install.orchestrator import run_install

    _seed_cache(monkeypatch, tmp_path)
    device = FakeNandUBoot(erase_part_supported=False)
    _patch_install(monkeypatch, device)

    await run_install(
        InstallRequest(
            chip="hi3516ev300",
            firmware_path=str(_nand_package(tmp_path / "fw.tgz")),
            port="COM15",
            nic="eth0",
            nand=True,
            stages=("rootfs",),
            output="json",
        )
    )

    erase_part = device.commands.index("nand erase.part ubi")
    fallback = device.commands.index("nand erase 0x100000")
    write = device.commands.index(f"nand write.trimffs 0x{RAM:x} 0x100000 0x40000")
    assert erase_part < fallback < write


@pytest.mark.asyncio
async def test_nand_install_without_mtdparts_erases_by_offset(monkeypatch, tmp_path):
    from defib.install.orchestrator import run_install

    _seed_cache(monkeypatch, tmp_path)
    device = FakeNandUBoot(mtdparts=None)
    _patch_install(monkeypatch, device)

    await run_install(
        InstallRequest(
            chip="hi3516ev300",
            firmware_path=str(_nand_package(tmp_path / "fw.tgz")),
            port="COM15",
            nic="eth0",
            nand=True,
            stages=("rootfs",),
            output="json",
        )
    )

    assert "nand erase.part ubi" not in device.commands
    assert "nand erase 0x100000" in device.commands


@pytest.mark.asyncio
async def test_nand_install_refuses_a_foreign_ubi_offset(monkeypatch, tmp_path):
    from defib.install.orchestrator import run_install

    _seed_cache(monkeypatch, tmp_path)
    device = FakeNandUBoot(
        mtdparts="mtdparts=hinand:1024k(boot),1024k(env),8192k(kernel),-(ubi)"
    )
    _patch_install(monkeypatch, device)

    with pytest.raises(typer.Exit):
        await run_install(
            InstallRequest(
                chip="hi3516ev300",
                firmware_path=str(_nand_package(tmp_path / "fw.tgz")),
                port="COM15",
                nic="eth0",
                nand=True,
                stages=("rootfs",),
                output="json",
            )
        )

    assert not any(c.startswith("nand erase") for c in device.commands)
    assert not any(c.startswith("nand write") for c in device.commands)


@pytest.mark.asyncio
async def test_env_only_stage_keeps_the_existing_environment(monkeypatch, tmp_path):
    """Without a new U-Boot there is no `env default -a`; the MAC stays."""
    from defib.install.orchestrator import run_install

    _seed_cache(monkeypatch, tmp_path)
    device = FakeNandUBoot()
    _patch_install(monkeypatch, device)

    await run_install(
        InstallRequest(
            chip="hi3516ev300",
            firmware_path=str(_nand_package(tmp_path / "fw.tgz")),
            port="COM15",
            nand=True,
            stages=("env",),
            output="json",
        )
    )

    assert device.commands == ["nand info", "printenv ethaddr", "saveenv"]


@pytest.mark.asyncio
async def test_hi3516ev300_nor_install_uses_the_nor_build(monkeypatch, tmp_path):
    import defib.flashdump
    from defib.install.orchestrator import run_install

    _seed_cache(monkeypatch, tmp_path)
    device = FakeNandUBoot()
    seen = _patch_install(monkeypatch, device)
    nor_firmware = tmp_path / "openipc.hi3516ev300-nor-lite.tgz"
    _write_tar(
        nor_firmware,
        {"uImage.hi3516ev300": b"K" * 1024, "rootfs.squashfs.hi3516ev300": b"R" * 2048},
    )

    async def nor_send_command(transport_obj, command: str, timeout: float = 0.0, **kw):
        if command == "sf probe 0":
            device.commands.append(command)
            return 'Spi(cs1): Block:64KB Chip:8MB Name:"XT25F64B"\nOpenIPC # '
        if command.startswith("sf read"):
            device.commands.append(command)
            device.ram = device.tftp_files["u"]
            return "SF: done\nOpenIPC # "
        if command.startswith("sf "):
            device.commands.append(command)
            return "SF: done\nOpenIPC # "
        return device.reply(command)

    monkeypatch.setattr(defib.flashdump, "send_command", nor_send_command)

    await run_install(
        InstallRequest(
            chip="hi3516ev300",
            firmware_path=str(nor_firmware),
            port="COM15",
            nic="eth0",
            stages=("uboot",),
            output="json",
        )
    )

    assert Path(str(seen["burned"])).name == "u-boot-hi3516ev300-nor.bin"
    assert device.tftp_files["u"] == pad_to_size(b"R" * 0x30000, 0x40000)
    assert "sf erase 0x0 0x40000" in device.commands


def test_nand_package_selects_rootfs_ubi_not_ubifs(tmp_path):
    bundle = load_firmware_bundle(_nand_package(tmp_path / "fw.tgz"), ubi_only=True)
    assert bundle.rootfs_name == "rootfs.ubi.hi3516ev300"
    assert bundle.rootfs == UBI_IMAGE
    assert bundle.kernel == b""


def test_nand_package_for_gk7205v510_uses_gk7205v500_board(tmp_path):
    bundle = load_firmware_bundle(
        _nand_package(tmp_path / "fw.tgz", board="gk7205v500"),
        ubi_only=True,
        boards=ubi_nand_boards("gk7205v510"),
    )
    assert bundle.rootfs_name == "rootfs.ubi.gk7205v500"


def test_nand_package_for_another_board_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="built for hi3516ev200"):
        load_firmware_bundle(
            _nand_package(tmp_path / "fw.tgz", board="hi3516ev200"),
            ubi_only=True,
            boards=ubi_nand_boards("hi3516ev300"),
        )


def test_split_layout_package_is_rejected_for_ubi_layout(tmp_path):
    old = tmp_path / "old.tgz"
    _write_tar(old, {"uImage.hi3516ev300": b"K" * 64, "rootfs.squashfs.hi3516ev300": b"R" * 64})
    with pytest.raises(ValueError, match="rootfs.ubi"):
        load_firmware_bundle(old, ubi_only=True)


def test_ubi_md5_mismatch_is_rejected(tmp_path):
    bad = tmp_path / "bad.tgz"
    _write_tar(
        bad,
        {
            "rootfs.ubi.hi3516ev300": UBI_IMAGE,
            "rootfs.ubi.hi3516ev300.md5sum": b"0" * 32 + b"  rootfs.ubi.hi3516ev300\n",
        },
    )
    with pytest.raises(ValueError, match="MD5 mismatch"):
        load_firmware_bundle(bad, ubi_only=True)


class TestLayoutHelpers:
    def test_ubi_layout_constants(self):
        assert NAND_UBI_LAYOUT["boot"] == (0x0, 0xC0000)
        assert NAND_UBI_LAYOUT["env"] == (0xC0000, 0x40000)
        assert NAND_UBI_OFFSET == 0x100000

    @pytest.mark.parametrize(
        "value",
        [
            "mtdparts=hinand:768k(boot),256k(env),-(ubi)",
            "hinand:768k(boot),256k(env),-(ubi)",
            "nand:768k(boot),256k(env),-(ubi)",
            "spi:1m(x);nand:0xc0000(boot),0x40000(env),-(ubi)",
        ],
    )
    def test_ubi_offset_from_mtdparts(self, value):
        assert mtdparts_partition_offset(value, "ubi") == 0x100000

    def test_split_layout_ubi_offset(self):
        value = "hinand:1024k(boot),1024k(env),8192k(kernel),-(ubi)"
        assert mtdparts_partition_offset(value, "ubi") == 0xA00000

    def test_ubi_on_a_spi_device_is_not_the_nand_one(self):
        value = "sfc:256k(boot),-(ubi);hinand:768k(boot),256k(env),-(ubi)"
        assert mtdparts_partition_offset(value, "ubi") == 0x40000
        assert mtdparts_partition_offset(value, "ubi", nand_only=True) == 0x100000
        assert mtdparts_partition_offset("sfc:256k(boot),-(ubi)", "ubi", nand_only=True) is None

    def test_missing_partition(self):
        assert mtdparts_partition_offset("hinand:768k(boot),-(rest)", "ubi") is None

    def test_erase_range_and_ok(self):
        resp = (
            "NAND erase.part: device 0 offset 0x100000, size 0x7f00000\n"
            "Erasing at 0x7fe0000 -- 100% complete.\nOK\nOpenIPC # "
        )
        assert parse_nand_erase_range(resp) == (0x100000, 0x7F00000)
        assert uboot_reports_ok(resp)
        assert uboot_reports_ok(" 262144 bytes written: OK\nOpenIPC # ")
        assert not uboot_reports_ok("Usage:\nnand - NAND sub-system\nOpenIPC # ")


@pytest.mark.asyncio
async def test_hi3519dv500_nand_install_writes_the_boot_image_and_ubi(monkeypatch, tmp_path):
    """hi3519dv500 (OpenIPC/firmware#3101): its NAND boot image (GSL, DDR
    table and U-Boot, 383 KiB) in the 768k boot area, and rootfs.ubi, which
    carries the kernel as /boot/fitImage, from 0x100000. The same UBI layout
    and console sequence as the u-boot-xmedia NAND SoCs."""
    from defib.install.orchestrator import run_install

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr("sys.platform", "linux")
    from defib.firmware import get_cache_dir

    cache = get_cache_dir()
    boot_image = b"D" * 0x5FC00
    (cache / "u-boot-hi3519dv500-dmeb-nand.bin").write_bytes(boot_image)
    (cache / "u-boot-hi3519dv500-dmeb-nor.bin").write_bytes(b"R" * 0x5FC00)
    device = FakeNandUBoot()
    seen = _patch_install(monkeypatch, device)

    await run_install(
        InstallRequest(
            chip="hi3519dv500:dmeb",
            firmware_path=str(
                _nand_package(tmp_path / "openipc.hi3519dv500-nand-ultimate.tgz",
                              board="hi3519dv500")
            ),
            port="COM5",
            nic="eth0",
            nand=True,
            output="json",
        )
    )

    assert device.commands == EXPECTED_HI3516EV300_NAND_SEQUENCE
    assert Path(str(seen["burned"])).name == "u-boot-hi3519dv500-dmeb-nand.bin"
    assert device.tftp_files["u"] == pad_to_size(boot_image, 0xC0000)
    assert device.flash[0x0] == pad_to_size(boot_image, 0xC0000)
    assert device.flash[0x100000] == UBI_IMAGE
    assert device.env["ethaddr"] == FACTORY_MAC


@pytest.mark.parametrize("chip", ["hi3519dv500", "hi3519dv500:dmeb"])
def test_hi3519dv500_nand_uses_the_ubi_layout(chip):
    from defib.firmware import uses_ubi_nand

    assert uses_ubi_nand(chip)


def _hi3519dv500_install(monkeypatch, tmp_path, device, **kw):
    from defib.firmware import get_cache_dir
    from defib.install.orchestrator import run_install

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr("sys.platform", "linux")
    (get_cache_dir() / "u-boot-hi3519dv500-dmeb-nand.bin").write_bytes(b"D" * 0x5FC00)
    _patch_install(monkeypatch, device)
    return run_install(
        InstallRequest(
            chip=kw.pop("chip", "hi3519dv500:dmeb"),
            firmware_path=str(
                _nand_package(tmp_path / "openipc.hi3519dv500-nand-ultimate.tgz",
                              board="hi3519dv500")
            ),
            port="COM5",
            nic="eth0",
            nand=True,
            output="json",
            **kw,
        )
    )


def _wrote_or_erased(device) -> list[str]:
    return [c for c in device.commands
            if c.startswith(("nand erase", "nand write", "saveenv"))]


@pytest.mark.asyncio
async def test_dv500_install_waits_for_the_next_full_prompt(monkeypatch, tmp_path):
    from defib.flashdump import send_command

    device = FakeNandUBoot()
    install = _hi3519dv500_install(monkeypatch, tmp_path, device, stages=("env",))
    # Exercise the actual command reader with fragmented UART output.
    monkeypatch.setattr("defib.flashdump.send_command", send_command)
    incoming = []

    async def write(self, data):
        if data == b"\x03":
            # The second interrupt reply has not arrived at detection time.
            incoming.extend([b"OpenIPC # ", b"<INTERRUPT>\r\nOpenIPC # "])
            return
        assert not incoming, "previous command still in flight"
        reply = device.reply(data.decode().strip())
        # Both '## Resetting' and '## Error' can arrive before the prompt.
        incoming.extend(reply.encode().splitlines(keepends=True))

    async def read(self, size, timeout=None):
        if not incoming:
            raise TransportTimeout("no data")
        return incoming.pop(0)

    monkeypatch.setattr(ShellTransport, "write", write)
    monkeypatch.setattr(ShellTransport, "read", read)
    await install
    assert device.env["ethaddr"] == FACTORY_MAC
    assert device.commands[-1] == "saveenv"
    assert not incoming


@pytest.mark.asyncio
async def test_nand_install_rejects_a_volatile_environment(monkeypatch, tmp_path):
    class VolatileUBoot(FakeNandUBoot):
        def reply(self, command: str) -> str:
            reply = super().reply(command)
            if command == "saveenv":
                return "Saving Environment to nowhere... not possible\r\nOpenIPC # "
            return reply

    device = VolatileUBoot()
    with pytest.raises(typer.Exit):
        await _hi3519dv500_install(monkeypatch, tmp_path, device, stages=("env",))
    assert "saveenv" in device.commands
    assert "reset" not in device.commands


@pytest.mark.asyncio
async def test_a_bad_block_in_the_boot_area_stops_the_install_before_any_erase(
    monkeypatch, tmp_path,
):
    # nand write skips a bad block and goes on into the next: the padded boot
    # image would run past 0xc0000 into the environment.
    device = FakeNandUBoot(bad_blocks=(0x40000,))
    with pytest.raises(typer.Exit):
        await _hi3519dv500_install(monkeypatch, tmp_path, device, stages=("uboot",))
    assert _wrote_or_erased(device) == []


@pytest.mark.asyncio
async def test_a_bad_block_in_the_boot_area_does_not_stop_a_rootfs_only_install(
    monkeypatch, tmp_path,
):
    device = FakeNandUBoot(bad_blocks=(0x40000,))
    await _hi3519dv500_install(monkeypatch, tmp_path, device, stages=("rootfs",))
    assert device.flash[0x100000] == UBI_IMAGE
    assert 0x0 not in device.flash


@pytest.mark.asyncio
async def test_a_ubi_image_too_big_for_the_chip_stops_the_install_before_any_erase(
    monkeypatch, tmp_path,
):
    # 16 MiB with every block after 0x100000 but one bad: no room for the image.
    bad = tuple(range(0x100000, 0x1000000 - 0x20000, 0x20000))
    device = FakeNandUBoot(size=0x1000000, bad_blocks=bad)
    with pytest.raises(typer.Exit):
        await _hi3519dv500_install(monkeypatch, tmp_path, device)
    assert _wrote_or_erased(device) == []


@pytest.mark.asyncio
async def test_a_mixed_case_chip_installs_the_lowercase_package_and_nand_image(
    monkeypatch, tmp_path,
):
    device = FakeNandUBoot()
    await _hi3519dv500_install(monkeypatch, tmp_path, device, chip="HI3519DV500:dmeb")
    assert device.flash[0x100000] == UBI_IMAGE
    assert device.tftp_files["u"] == pad_to_size(b"D" * 0x5FC00, 0xC0000)


class TestUbiNandPlanProblem:
    def test_a_clean_chip_takes_the_plan(self):
        from defib.install.layout import ubi_nand_plan_problem

        assert ubi_nand_plan_problem(
            0x8000000, 0x20000, (), writes_boot=True, ubi_len=0x1600000,
        ) is None

    def test_a_bad_block_in_the_boot_area(self):
        from defib.install.layout import ubi_nand_plan_problem

        problem = ubi_nand_plan_problem(
            0x8000000, 0x20000, (0xa0000,), writes_boot=True, ubi_len=None,
        )
        assert problem and "0xa0000" in problem
        # Bad blocks past the boot area are UBI's to skip.
        assert ubi_nand_plan_problem(
            0x8000000, 0x20000, (0xc0000, 0x200000), writes_boot=True, ubi_len=None,
        ) is None

    def test_the_ubi_room_leaves_out_bad_blocks(self):
        from defib.install.layout import ubi_nand_plan_problem

        room = 0x1000000 - 0x100000 - 0x20000
        assert ubi_nand_plan_problem(
            0x1000000, 0x20000, (0x200000,), writes_boot=False, ubi_len=room,
        ) is None
        assert ubi_nand_plan_problem(
            0x1000000, 0x20000, (0x200000,), writes_boot=False, ubi_len=room + 1,
        )


# --- NAND packages without rootfs.ubi (OpenIPC/firmware#3253) ---------------

EXPECTED_UBIFS_ROOTFS = [
    f"tftpboot 0x{RAM:x} r",
    f"crc32 0x{RAM:x} 0x{len(UBIFS_IMAGE):x}",
    "ubi detach",
    "printenv mtdparts",
    "nand erase.part ubi",
    "ubi part ubi",
    f"ubi create rootfs 0x{len(UBIFS_IMAGE) + 0x400000:x} d",
    "ubi create rootfs_data 0 d",
    f"ubi write 0x{RAM:x} rootfs 0x{len(UBIFS_IMAGE):x}",
    f"ubi read 0x{RAM:x} rootfs 0x{len(UBIFS_IMAGE):x}",
    f"crc32 0x{RAM:x} 0x{len(UBIFS_IMAGE):x}",
]


def _ubifs_install(monkeypatch, tmp_path, device, **kw):
    from defib.firmware import get_cache_dir
    from defib.install.orchestrator import run_install

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr("sys.platform", "linux")
    (get_cache_dir() / "u-boot-hi3519dv500-dmeb-nand.bin").write_bytes(b"D" * 0x5FC00)
    _patch_install(monkeypatch, device)
    return run_install(
        InstallRequest(
            chip="hi3519dv500:dmeb",
            firmware_path=str(
                _nand_package(tmp_path / "openipc.hi3519dv500-nand-ultimate.tgz",
                              board="hi3519dv500", with_ubi=False)
            ),
            port="COM5",
            nic="eth0",
            nand=True,
            output="json",
            **kw,
        )
    )


@pytest.mark.asyncio
async def test_a_ubifs_only_package_goes_into_rootfs_and_rootfs_data_volumes(
    monkeypatch, tmp_path,
):
    """What U-Boot's urwrite does on empty flash: rootfs of the image plus
    4 MiB, rootfs_data taking the rest, the image written into rootfs."""
    device = FakeNandUBoot()
    await _ubifs_install(monkeypatch, tmp_path, device)

    rootfs_at = device.commands.index(f"tftpboot 0x{RAM:x} r")
    assert device.commands[rootfs_at:rootfs_at + len(EXPECTED_UBIFS_ROOTFS)] == (
        EXPECTED_UBIFS_ROOTFS
    )
    assert device.volume_data["rootfs"] == UBIFS_IMAGE
    assert device.volumes["rootfs"] == -(-(len(UBIFS_IMAGE) + 0x400000) // LEB)
    assert device.volumes["rootfs_data"] == 900 - device.volumes["rootfs"]
    assert device.tftp_files["r"] == UBIFS_IMAGE
    # No raw write into the ubi partition: UBI places the blocks.
    assert not any(c.startswith("nand write.trimffs") for c in device.commands)
    assert device.flash[0x0] == pad_to_size(b"D" * 0x5FC00, 0xC0000)
    assert device.env["ethaddr"] == FACTORY_MAC


@pytest.mark.asyncio
async def test_a_ubifs_volume_takes_the_exact_size_when_4_mib_more_leaves_no_rootfs_data(
    monkeypatch, tmp_path,
):
    # The image plus 4 MiB would fit, but take the last block: rootfs_data
    # could then not be made, after the erase.
    roomy = -(-(len(UBIFS_IMAGE) + 0x400000) // LEB)
    device = FakeNandUBoot(ubi_avail_pebs=roomy)
    await _ubifs_install(monkeypatch, tmp_path, device)
    assert device.commands.count("ubi create rootfs 0x1000 d") == 1
    assert not any("0x401000" in c for c in device.commands)
    assert device.volumes == {"rootfs": 1, "rootfs_data": roomy - 1}
    assert device.volume_data["rootfs"] == UBIFS_IMAGE


@pytest.mark.asyncio
async def test_a_ubifs_volume_gets_the_headroom_when_one_block_is_left_after_it(
    monkeypatch, tmp_path,
):
    roomy = -(-(len(UBIFS_IMAGE) + 0x400000) // LEB)
    device = FakeNandUBoot(ubi_avail_pebs=roomy + 1)
    await _ubifs_install(monkeypatch, tmp_path, device)
    assert device.volumes == {"rootfs": roomy, "rootfs_data": 1}


@pytest.mark.asyncio
async def test_a_device_leb_other_than_the_images_stops_before_any_volume(
    monkeypatch, tmp_path,
):
    device = FakeNandUBoot(ubi_leb=LEB - 2048)
    with pytest.raises((typer.Exit, RuntimeError)):
        await _ubifs_install(monkeypatch, tmp_path, device)
    assert not any(c.startswith(("ubi create", "ubi write")) for c in device.commands)


@pytest.mark.asyncio
async def test_a_ubifs_image_for_other_pages_stops_the_install_before_any_erase(
    monkeypatch, tmp_path,
):
    device = FakeNandUBoot(page_size=4096)
    with pytest.raises(typer.Exit):
        await _ubifs_install(monkeypatch, tmp_path, device)
    assert _wrote_or_erased(device) == []


@pytest.mark.asyncio
async def test_a_failed_ubi_write_fails_the_install(monkeypatch, tmp_path):
    device = FakeNandUBoot(ubi_write_error=True)
    with pytest.raises((typer.Exit, RuntimeError)):
        await _ubifs_install(monkeypatch, tmp_path, device)
    assert not any(c.startswith("ubi read") for c in device.commands)
    assert "saveenv" not in device.commands


@pytest.mark.asyncio
async def test_a_ubifs_image_too_big_for_the_chip_stops_the_install_before_any_erase(
    monkeypatch, tmp_path,
):
    bad = tuple(range(0x100000, 0x1000000 - 0x20000, 0x20000))
    device = FakeNandUBoot(size=0x1000000, bad_blocks=bad)
    with pytest.raises(typer.Exit):
        await _ubifs_install(monkeypatch, tmp_path, device)
    assert _wrote_or_erased(device) == []
    assert not any(c.startswith("ubi ") for c in device.commands)


def test_a_package_with_both_images_still_installs_rootfs_ubi(tmp_path):
    bundle = load_firmware_bundle(
        _nand_package(tmp_path / "p.tgz"), ubi_only=True, boards={"hi3516ev300"},
    )
    assert bundle.rootfs_name == "rootfs.ubi.hi3516ev300"
    assert not bundle.ubifs


def test_a_ubifs_only_package_gives_its_ubifs_image(tmp_path):
    bundle = load_firmware_bundle(
        _nand_package(tmp_path / "p.tgz", board="hi3519dv500", with_ubi=False),
        ubi_only=True, boards={"hi3519dv500"},
    )
    assert bundle.ubifs
    assert bundle.rootfs_name == "rootfs.ubifs.hi3519dv500"
    assert bundle.rootfs == UBIFS_IMAGE


def test_a_ubifs_only_package_for_another_board_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="another board"):
        load_firmware_bundle(
            _nand_package(tmp_path / "p.tgz", board="hi3516ev300", with_ubi=False),
            ubi_only=True, boards={"hi3519dv500"},
        )


@pytest.mark.parametrize(
    ("image", "md5", "match"),
    [
        (b"\x00" * 4096, None, "not a UBIFS image"),
        (UBIFS_IMAGE, "0" * 32, "MD5 mismatch"),
    ],
)
def test_a_bad_ubifs_image_is_rejected(tmp_path, image, md5, match):
    members = {"rootfs.ubifs.hi3519dv500": image}
    if md5:
        members["rootfs.ubifs.hi3519dv500.md5sum"] = (
            f"{md5}  rootfs.ubifs.hi3519dv500\n".encode()
        )
    _write_tar(tmp_path / "p.tgz", members)
    with pytest.raises(ValueError, match=match):
        load_firmware_bundle(tmp_path / "p.tgz", ubi_only=True, boards={"hi3519dv500"})


class TestUbifsRoom:
    def test_the_released_hi3519dv500_ubifs_fits_a_128_mib_chip(self):
        from defib.install.layout import ubi_nand_plan_problem, ubifs_volume_pebs

        # rootfs.ubifs.hi3519dv500 of the 2026-12-16 nightly: 22093824 bytes,
        # its superblock giving min. I/O 2048 and LEB 126976.
        need = ubifs_volume_pebs(22093824, 0x8000000, 0x20000, 0, 126976)
        # 174 LEBs (the superblock's leb_cnt), rootfs_data 1, UBI 4, 20
        # reserved for bad blocks.
        assert need == 174 + 1 + 4 + 20
        assert ubi_nand_plan_problem(
            0x8000000, 0x20000, (), writes_boot=True, ubi_len=None,
            ubifs=_ubifs(size=22093824), page_size=2048,
        ) is None

    def test_bad_blocks_already_there_come_out_of_the_reserve(self):
        from defib.install.layout import ubifs_volume_pebs

        assert ubifs_volume_pebs(0x100000, 0x8000000, 0x20000, 5, LEB) == (
            ubifs_volume_pebs(0x100000, 0x8000000, 0x20000, 0, LEB) - 5
        )

    def test_an_image_one_block_too_big_is_refused(self):
        from defib.install.layout import ubi_nand_plan_problem, ubifs_volume_pebs

        size, erase = 0x1000000, 0x20000
        good = (size - 0x100000) // erase
        overhead = ubifs_volume_pebs(1, size, erase, 0, LEB) - 1
        fits = (good - overhead) * LEB
        assert ubi_nand_plan_problem(
            size, erase, (), writes_boot=False, ubi_len=None, ubifs=_ubifs(size=fits),
        ) is None
        problem = ubi_nand_plan_problem(
            size, erase, (), writes_boot=False, ubi_len=None,
            ubifs=_ubifs(size=fits + 1),
        )
        assert problem and "Nothing was erased" in problem

    @pytest.mark.parametrize(
        ("min_io", "leb", "erase", "page", "ok"),
        [
            (2048, 0x20000 - 4096, 0x20000, 2048, True),
            (2048, 0x20000 - 2048, 0x20000, 2048, True),  # sub-pages: one page
            (4096, 0x40000 - 8192, 0x40000, 4096, True),
            (2048, 0x20000 - 4096, 0x20000, 4096, False),  # other pages
            (2048, 0x20000 - 4096, 0x40000, 2048, False),  # other blocks
            (2048, 0x20000 - 4096, 0x20000, None, True),  # page size unknown
            (2048, 0x20000 - 8192, 0x20000, None, False),
        ],
    )
    def test_the_image_must_suit_the_chip(self, min_io, leb, erase, page, ok):
        from defib.install.layout import ubifs_geometry_problem

        problem = ubifs_geometry_problem(_ubifs(min_io, leb), erase, page)
        assert (problem is None) is ok
        if problem:
            assert "Nothing was erased" in problem

    def test_an_image_without_a_superblock_is_refused(self):
        from defib.install.layout import ubi_nand_plan_problem

        problem = ubi_nand_plan_problem(
            0x8000000, 0x20000, (), writes_boot=False, ubi_len=None,
            ubifs=b"\x31\x18\x10\x06" + b"\x00" * 4092,
        )
        assert problem and "superblock" in problem


class TestUbootUbiError:
    @pytest.mark.parametrize(
        "response",
        [
            "ubi0 error: ubi_create_volume: not enough PEBs, only 3 available",
            "Partition ubi not found!",
            "UBI init error 22",
            "No space left in UBI device!",
            "size > volume size! Aborting!",
            "Couldnt or partially wrote data",
            "Volume rootfs not found!",
        ],
    )
    def test_failures(self, response):
        from defib.install.layout import uboot_ubi_error

        assert uboot_ubi_error(f"ubi x\n{response}\nOpenIPC # ") == response

    @pytest.mark.parametrize(
        "response",
        [
            "Creating dynamic volume rootfs of size 26288128",
            "22093824 bytes written to volume rootfs",
            "Read 22093824 bytes from volume rootfs to 0000000042000000",
            "ubi0: attached mtd2 (name \"ubi\", size 127 MiB)",
            "ubi0: good PEBs: 1016, bad PEBs: 1, corrupted PEBs: 0",
            "ubi0: available PEBs: 992, total reserved PEBs: 24, "
            "PEBs reserved for bad PEB handling: 20",
            "ubi0: fixable bit-flip detected at PEB 17",
        ],
    )
    def test_success(self, response):
        from defib.install.layout import uboot_ubi_error

        assert uboot_ubi_error(f"{response}\nOpenIPC # ") is None


def test_ubi_attach_info_reads_the_fresh_attach_banner():
    from defib.install.layout import ubi_attach_info

    banner = FakeNandUBoot(ubi_avail_pebs=992).reply("ubi part ubi")
    assert ubi_attach_info(banner) == (992, LEB)
    assert ubi_attach_info("UBI partition 'ubi' already selected") is None
