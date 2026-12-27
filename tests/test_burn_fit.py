"""Simulated BootROM, GSL and U-Boot. No serial device or flash agent."""

import struct
from unittest.mock import AsyncMock, Mock

import pytest
from typer.testing import CliRunner

from defib.cli.app import app
from defib.protocol.base import ProtocolError
from defib.protocol.crc import append_crc, verify_crc
from defib.protocol.frames import CV6XX_HANDSHAKE_MAGIC, CV6XX_BOARDID_MAGIC
from defib.protocol.hisilicon_cv6xx import HiSiliconCV6xx, parse_cv6xx_boot
from defib.recovery import fit
from defib.recovery.session import RecoverySession
from defib.transport.mock import MockTransport
from tests.test_protocol_cv6xx import _build_cv6xx_firmware


class Board(MockTransport):
    board_id = 3
    rom = b"uart ddr"
    ddr = b"DDR size: 0x00000200MB\r\n"
    banner = b"U-Boot 2022.10"
    prompt = b"OpenIPC # "
    linux = b"Booting Linux\r\n"
    bad_id_crc = False

    def __init__(self, fit: bytes) -> None:
        super().__init__()
        self.fit = fit
        self.env = {b"bootargs": b"root=ubi0:rootfs", b"verify": b"n"}
        self.stages = []
        self.commands = []
        self.received = bytearray()

    async def write(self, data: bytes) -> None:
        await super().write(data)
        if data.startswith(CV6XX_HANDSHAKE_MAGIC):
            self.enqueue_rx(self.rom)
        elif data.startswith(CV6XX_BOARDID_MAGIC):
            reply = append_crc(b"\xce\x01\x00\x04" + struct.pack(">I", self.board_id))
            if self.bad_id_crc:
                reply = reply[:-1] + bytes([reply[-1] ^ 1])
            self.enqueue_rx(reply + b"\xaa")
        elif data[:1] in (b"\xfe", b"\xda", b"\xed"):
            assert verify_crc(data)
            if data[0] == 0xfe:
                self.stages.append(struct.unpack(">II", data[4:12]))
            self.enqueue_rx(b"\xaa")
            if data[0] == 0xed and len(self.stages) == 2:
                self.enqueue_rx(self.ddr)
            if data[0] == 0xed and len(self.stages) == 3:
                self.enqueue_rx(self.banner + b"\r\n" + self.prompt)
        elif data == b"\x03":
            self.enqueue_rx(b"<INTERRUPT>\r\n" + self.prompt)
        elif data[0] == 1:  # YMODEM block zero, then the empty final header
            if data[3] != 0:
                self.enqueue_rx(b"\x06C")
            else:
                self.enqueue_rx(b"\x06" + f"## Total Size = {len(self.fit)} Bytes\r\n".encode()
                                + self.prompt)
        elif data[0] == 2:
            self.received.extend(data[3:-2])
            self.enqueue_rx(b"\x06")
        elif data == b"\x04":
            self.enqueue_rx(b"\x06C")
        else:
            self.commands.append(data)
            self.enqueue_rx(data + b"\n")
            if data == b"loady 44000000\r":
                self.enqueue_rx(b"## Ready for binary (ymodem) download to 0x44000000\r\nC")
            elif data == b"bootm 44000000\r":
                self.enqueue_rx(self.linux)
            elif data.startswith(b"setenv "):
                _, key, value = data.strip().split(maxsplit=2)
                self.env[key] = value
                self.enqueue_rx(self.prompt)
            elif data.startswith(b"printenv "):
                for key in data.split()[1:]:
                    self.enqueue_rx(key + b"=" + self.env[key] + b"\r\n")
                self.enqueue_rx(self.prompt)
            elif data == b"tftpboot 44000000 ram.itb\r":
                self.enqueue_rx(f"Bytes transferred = {len(self.fit)} (hex)".encode() + self.prompt)
            else:
                pytest.fail(f"unexpected command: {data!r}")


@pytest.fixture
def images(tmp_path):
    boot = _build_cv6xx_firmware(table_count=1, table_size=0x3000)
    parse_cv6xx_boot(boot)
    image = struct.pack(">II", 0xD00DFEED, 1536).ljust(1536, b"\0")
    loader_path = tmp_path / "boot.bin"
    fit_path = tmp_path / "my test;image.itb"
    loader_path.write_bytes(boot)
    fit_path.write_bytes(image)
    return loader_path, fit_path


@pytest.fixture
def rig(monkeypatch, images):
    board = Board(images[1].read_bytes())
    create = AsyncMock(return_value=board)
    monkeypatch.setattr("defib.transport.serial_platform.create_transport", create)
    init = HiSiliconCV6xx.__init__

    def fast(self, **kw):
        init(self, ddr_training_wait=0.01, ddr_training_timeout=0.06, **kw)

    monkeypatch.setattr(HiSiliconCV6xx, "__init__", fast)
    return board, create


def burn(images, extra, chip="hi3519dv500"):
    return CliRunner().invoke(app, [
        "burn", "-c", chip, "-f", str(images[0]), "-p", "unused", "--output", "json", *extra,
    ])


def options(images):
    return ["--fit", str(images[1]), "--fit-addr", "0x44000000"]


PREPARE = [
    b"printenv bootargs\r",
    b"setenv autostart no\r",
    b"setenv verify yes\r",
    b"setenv bootm_size 0x08000000\r",
    b"setenv bootargs console=ttyAMA0,115200 clk_ignore_unused rdinit=/init panic=0\r",
    b"printenv autostart verify bootm_size bootargs\r",
]


@pytest.mark.parametrize("chip", ["hi3516dv500", "hi3519dv500:dmeb", "hi3519dv500:dmebpro"])
def test_burn_fit_uart(rig, images, chip):
    board, create = rig
    result = burn(images, options(images), chip)
    assert result.exit_code == 0, (result.output, result.exception)
    create.assert_awaited_once()
    assert [a for _, a in board.stages] == [0x4021a00, 0x41000000, 0x41000000]
    assert board.received[:len(board.fit)] == board.fit
    prepare = PREPARE if chip.startswith("hi3519dv500") else []
    assert board.commands == prepare + [b"loady 44000000\r", b"bootm 44000000\r"]


def test_burn_fit_keeps_existing_ram_arguments(rig, images):
    board, _ = rig
    args = b"mem=384M osmem=384M rdinit=/init"
    board.env[b"bootargs"] = args
    assert burn(images, options(images)).exit_code == 0
    assert board.env[b"bootargs"] == args
    assert all(not cmd.startswith(b"saveenv") for cmd in board.commands)


def test_burn_fit_drops_persistent_root_even_with_rdinit(rig, images):
    board, _ = rig
    board.env[b"bootargs"] = b"rdinit=/init root=ubi0:rootfs"
    assert burn(images, options(images)).exit_code == 0
    assert b"root=" not in board.env[b"bootargs"]


def test_burn_fit_stops_before_transfer_on_failed_setup(rig, images, monkeypatch):
    board, _ = rig
    monkeypatch.setattr(fit, "_command", AsyncMock(return_value=fit.PROMPT))
    result = burn(images, options(images))
    assert result.exit_code == 1 and "did not apply" in result.output
    assert not board.received


def test_burn_without_fit(rig, images):
    board, _ = rig
    result = burn(images, [])
    assert result.exit_code == 0
    assert len(board.stages) == 3 and not board.commands


async def test_command_ignores_a_stale_prompt_and_waits_for_echo():
    class Fragmented(MockTransport):
        async def read(self, size, timeout=None):
            return await super().read(min(size, len(fit.PROMPT)), timeout)

    board = Fragmented()
    board.enqueue_rx(fit.PROMPT + b"printenv verify\r\nverify=yes\r\n" + fit.PROMPT)
    assert b"verify=yes" in await fit._command(board, "printenv verify", timeout=0.1)


@pytest.mark.parametrize("flags", [[], ["--break"]])
def test_burn_fit_tftp(rig, images, monkeypatch, flags):
    board, _ = rig
    board.linux = b"Test init ready\r\n"
    server = Mock()
    start = AsyncMock(return_value=(server, Mock()))
    monkeypatch.setattr(fit, "start_tftp_server", start)
    result = burn(images, options(images) + flags + [
        "--host-ip", "192.0.2.1", "--device-ip", "192.0.2.2", "--fit-ready", "Test init ready",
    ])
    assert result.exit_code == 0, (result.output, result.exception)
    assert start.await_args.kwargs["files"] == {"ram.itb": board.fit}
    assert start.await_args.kwargs["download_to"] == "192.0.2.2"
    assert board.commands == PREPARE + [
        b"setenv ipaddr 192.0.2.2\r", b"setenv serverip 192.0.2.1\r",
        b"setenv tftpdstp 1069\r", b"setenv netretry no\r",
        b"tftpboot 44000000 ram.itb\r", b"bootm 44000000\r",
    ]
    server.close.assert_called_once()


def test_burn_fit_preflight(rig, images):
    _, create = rig
    args = options(images)
    for invalid in [args[:2], args[2:], args[:-1] + ["oops"], args[:-1] + ["-1"],
                    args + ["--host-ip", "192.0.2.1"],
                    args + ["--host-ip", "192.0.2.1", "--device-ip", "192.0.2.1"]]:
        assert burn(images, invalid).exit_code != 0
    images[1].write_bytes(images[1].read_bytes()[:-1])
    assert burn(images, args).exit_code != 0
    create.assert_not_awaited()


@pytest.mark.parametrize("reply", [b"BL31: no answer to message 0xa1", fit.PROMPT, b"Kernel panic"])
def test_burn_fit_stops_without_retry(rig, images, reply):
    board, _ = rig
    board.linux = reply
    result = burn(images, options(images))
    assert result.exit_code == 1 and "RAM boot stopped" in result.output
    assert board.commands == PREPARE + [b"loady 44000000\r", b"bootm 44000000\r"]


@pytest.mark.parametrize(("field", "value", "stages", "error"), [
    ("rom", b"uart flash", 0, "uart flash"),
    ("board_id", 0, 1, "board ID"),
    ("bad_id_crc", True, 1, "CRC"),
    ("ddr", b"DDR size: 0x00000800MB", 2, "512 MiB"),
    ("ddr", b"", 2, "512 MiB"),
])
async def test_session_with_board_constraints(rig, images, field, value, stages, error):
    board, _ = rig
    setattr(board, field, value)
    protocol = HiSiliconCV6xx(require_uart_ddr=True, expected_board_id=3, expected_ddr_mib=512)
    session = RecoverySession("hi3519dv500", firmware_path=str(images[0]))
    try:
        result = await session.run(board, protocol=protocol)
    except ProtocolError as exc:
        assert error in str(exc)
    else:
        assert not result.success and error in result.error
    assert len(board.stages) == stages and not board.commands


async def test_other_prompt_is_not_accepted():
    board = MockTransport()
    board.enqueue_rx(b"U-Boot 2022.10\r\nOther # ")
    with pytest.raises(ProtocolError, match="OpenIPC"):
        await fit._until(board, fit.PROMPT, 0.02)
