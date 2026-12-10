from __future__ import annotations

import pytest

from defib.flashdump import changes_flash, send_command
from defib.transport.base import TransportTimeout
from defib.transport.mock import MockTransport


class EchoingPromptTransport(MockTransport):
    """Echo input bytes, then return a U-Boot prompt when Enter is sent."""

    def __init__(self, *, corrupt_once_at: int | None = None) -> None:
        super().__init__(flush_clears_buffer=False)
        self.corrupt_once_at = corrupt_once_at
        self._position = 0
        self._corrupted = False

    async def write(self, data: bytes) -> None:
        await super().write(data)
        for byte in data:
            if byte == 0x03:
                # U-Boot drops the line and prints a fresh prompt.
                self.enqueue_rx(b"<INTERRUPT>\r\nOpenIPC # ")
                self._position = 0
                continue
            if byte == 0x0D:
                self.enqueue_rx(b"\r\nOpenIPC # ")
                self._position = 0
                continue
            if (
                self.corrupt_once_at is not None
                and not self._corrupted
                and self._position == self.corrupt_once_at
            ):
                self.enqueue_rx(b"?")
                self._corrupted = True
            else:
                self.enqueue_rx(bytes((byte,)))
            self._position += 1


@pytest.mark.asyncio
async def test_echo_verified_command_executes_only_after_full_match() -> None:
    transport = EchoingPromptTransport()
    command = "sf erase 0x50000 0x300000"

    response = await send_command(
        transport, command, timeout=1.0, wait_for="# ", verify_echo=True
    )

    assert "OpenIPC # " in response
    assert transport.all_tx_data.endswith(command.encode("ascii") + b"\r")


@pytest.mark.asyncio
async def test_echo_mismatch_cancels_line_and_retypes_before_enter() -> None:
    transport = EchoingPromptTransport(corrupt_once_at=5)
    command = "sf write 0x82000000 0x50000 0x1c6f58"

    response = await send_command(
        transport, command, timeout=1.0, wait_for="# ", verify_echo=True
    )

    assert "OpenIPC # " in response
    # The first corrupted attempt must be cancelled before any Enter executes it.
    first_cr = transport.all_tx_data.find(b"\r")
    first_ctrl_c = transport.all_tx_data.find(b"\x03")
    assert first_ctrl_c != -1
    assert first_ctrl_c < first_cr
    assert transport.all_tx_data.endswith(command.encode("ascii") + b"\r")
    # Cancelled with Ctrl-C alone: an Enter would run the line if the
    # Ctrl-C were lost. Only the verified line is ever entered.
    assert transport.all_tx_data.count(b"\r") == 1


class HighBitOnceTransport(EchoingPromptTransport):
    """The #148 fault: one byte reaches U-Boot with its high bit set."""

    def __init__(self, *, corrupt_once_at: int) -> None:
        super().__init__()
        self.flip_at = corrupt_once_at
        self.flipped = False
        self.ran: list[bytes] = []
        self._line = bytearray()

    async def write(self, data: bytes) -> None:
        for byte in data:
            if byte == 0x03:
                self._line.clear()
            elif byte == 0x0D:
                self.ran.append(bytes(self._line))
                self._line.clear()
            else:
                if not self.flipped and len(self._line) == self.flip_at:
                    self.flipped = True
                    byte |= 0x80
                self._line.append(byte)
            await MockTransport.write(self, bytes((byte,)))
            if byte == 0x03:
                self.enqueue_rx(b"<INTERRUPT>\r\nOpenIPC # ")
            elif byte == 0x0D:
                self.enqueue_rx(b"\r\nOpenIPC # ")
            else:
                self.enqueue_rx(bytes((byte,)))


@pytest.mark.asyncio
async def test_flash_write_is_echo_verified_even_when_not_requested() -> None:
    # "sf write" arrived as "sf wri\xf4e" on an H5SVX-50PSD-V2 (#148). Had
    # the byte been in the offset instead, the line would have run.
    transport = HighBitOnceTransport(corrupt_once_at=6)
    command = "sf write 0x42000000 0x0 0x40000"

    response = await send_command(transport, command, timeout=1.0, wait_for="# ")

    assert "OpenIPC # " in response
    # U-Boot ran exactly one line, and it was the intended one.
    assert transport.ran == [command.encode("ascii")]


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("sf erase 0x0 0x40000", True),
        ("sf write 0x42000000 0x0 0x40000", True),
        ("sf update 0x42000000 0x0 0x40000", True),
        ("nand erase 0x0 0x100000", True),
        ("nand write 0x42000000 0x0 0x800", True),
        ("  sf write 0x42000000 0x0 0x40000", True),
        ("sf read 0x42000000 0x0 0x40000", False),
        ("sf probe 0", False),
        ("nand read 0x42000000 0x0 0x800", False),
        ("tftpboot 0x42000000 firmware.bin", False),
        ("setenv sf_write 1", False),
        ("nand erase.part ubi", True),
        ("ubi create rootfs", True),
        ("ubi write 0x42000000 rootfs 0x800000", True),
        ("ubi remove rootfs", True),
        ("ubi part ubi", False),
        ("mmc erase 0x800 0x1000", True),
        ("mmc write 0x42000000 0x800 0x1000", True),
        ("mmc read 0x42000000 0x800 0x1000", False),
    ],
)
def test_changes_flash(command: str, expected: bool) -> None:
    assert changes_flash(command) is expected


def _one_bit_from(target: int) -> set[int]:
    return {target ^ (1 << bit) for bit in range(8)}


def test_flash_command_bytes_cannot_flip_to_enter() -> None:
    # Echo verification sees a corrupted byte only after U-Boot has it. One
    # that arrived as CR or LF would run the line so far -- "nand erase"
    # alone erases the whole chip -- so no byte defib types in a flash
    # command may be a single bit flip away from either.
    enter_neighbours = _one_bit_from(0x0D) | _one_bit_from(0x0A)
    alphabet = set(b"abcdefghijklmnopqrstuvwxyz0123456789._ ")
    assert not alphabet & enter_neighbours
    for command in (
        "sf erase 0x0 0x40000",
        "sf write 0x42000000 0x0 0x40000",
        "nand erase.part ubi",
        "nand write 0x42000000 0x100000 0x800",
        "ubi write 0x42000000 rootfs_data 0x800000",
        "mmc write 0x42000000 0x800 0x1000",
    ):
        assert set(command.encode("ascii")) <= alphabet, command


class NoEchoPromptTransport(MockTransport):
    async def write(self, data: bytes) -> None:
        await super().write(data)
        if b"\r" in data:
            self.enqueue_rx(b"\r\nOpenIPC # ")
        if b"\x03" in data:
            self.enqueue_rx(b"<INTERRUPT>\r\nOpenIPC # ")


@pytest.mark.asyncio
async def test_echo_verification_refuses_unacknowledged_command() -> None:
    transport = NoEchoPromptTransport(flush_clears_buffer=False)
    with pytest.raises(TransportTimeout, match="echo verification failed"):
        await send_command(
            transport,
            "sf erase 0 0x40000",
            timeout=0.1,
            wait_for="# ",
            verify_echo=True,
        )



class PartialResponseNoPromptTransport(MockTransport):
    async def write(self, data: bytes) -> None:
        await super().write(data)
        if b"\r" in data:
            self.enqueue_rx(b"Bytes transferred = 1558411\n")


@pytest.mark.asyncio
async def test_wait_for_prompt_rejects_partial_command_response() -> None:
    transport = PartialResponseNoPromptTransport(flush_clears_buffer=False)

    with pytest.raises(TransportTimeout, match="waiting for '# '"):
        await send_command(
            transport,
            "tftpboot 0x82000000 k",
            timeout=0.05,
            wait_for="# ",
            require_prompt=True,
        )


@pytest.mark.asyncio
async def test_wait_for_prompt_keeps_legacy_partial_response_when_not_required() -> None:
    transport = PartialResponseNoPromptTransport(flush_clears_buffer=False)

    response = await send_command(
        transport,
        "tftpboot 0x82000000 k",
        timeout=0.05,
        wait_for="# ",
    )

    assert "Bytes transferred = 1558411" in response



class SilentAfterCommandTransport(MockTransport):
    async def write(self, data: bytes) -> None:
        await super().write(data)


@pytest.mark.asyncio
async def test_legacy_wait_for_allows_reset_without_returned_prompt() -> None:
    transport = SilentAfterCommandTransport(flush_clears_buffer=False)

    response = await send_command(
        transport,
        "reset",
        timeout=0.05,
        wait_for="# ",
    )

    assert response == ""


class LosesEveryCtrlC(EchoingPromptTransport):
    """Echoes typed keys but never gets a Ctrl-C."""

    async def write(self, data: bytes) -> None:
        await super().write(data.replace(b"\x03", b""))
        self.ctrl_c_sent = getattr(self, "ctrl_c_sent", 0) + data.count(b"\x03")


@pytest.mark.asyncio
async def test_an_uncleared_line_is_never_retyped_or_entered(monkeypatch) -> None:
    """If no Ctrl-C gets through, the old line is still in the editor: a
    retyped command would be appended to it, so nothing more is typed."""
    from defib import flashdump
    from defib.flashdump import ConsoleLost

    monkeypatch.setattr(flashdump, "_CANCEL_LIMIT", 0.5)
    transport = LosesEveryCtrlC(corrupt_once_at=5)
    command = "sf write 0x82000000 0x50000 0x1c6f58"
    with pytest.raises(ConsoleLost):
        await send_command(transport, command, timeout=1.0, wait_for="# ", verify_echo=True)
    typed = transport.all_tx_data.replace(b"\x03", b"")
    assert b"\r" not in typed
    assert typed == command[:6].encode()
    assert transport.ctrl_c_sent >= 1


class MainlinePromptTransport(EchoingPromptTransport):
    """A mainline-style console: "=> " instead of "# "."""

    def enqueue_rx(self, data: bytes) -> None:
        super().enqueue_rx(data.replace(b"OpenIPC # ", b"=> "))


@pytest.mark.asyncio
async def test_a_mistyped_line_is_cancelled_on_a_mainline_prompt_too() -> None:
    """Hikvision's chainload also accepts an OpenIPC U-Boot whose prompt is
    "=> "; cancelling a line there must see that prompt come back."""
    transport = MainlinePromptTransport(corrupt_once_at=5)
    command = "sf write 0x82000000 0x50000 0x1c6f58"
    response = await send_command(
        transport, command, timeout=1.0, wait_for="=> ", verify_echo=True
    )
    assert "=> " in response
    assert transport.all_tx_data.count(b"\r") == 1
