"""Focused tests for local serial transport TX-drain semantics."""

from __future__ import annotations

import time
from unittest.mock import MagicMock, PropertyMock

import pytest

from defib.transport.base import TransportTimeout
from defib.transport.serial import SerialTransport


@pytest.mark.asyncio
async def test_flush_output_waits_until_tx_queue_is_empty() -> None:
    port = MagicMock()
    values = iter((3, 1, 0))
    type(port).out_waiting = PropertyMock(side_effect=lambda: next(values))
    transport = SerialTransport(port)
    transport._OUTPUT_DRAIN_POLL = 0

    await transport.flush_output()

    port.reset_output_buffer.assert_not_called()
    port.flush.assert_not_called()


@pytest.mark.asyncio
async def test_flush_output_times_out_without_purging_tx_queue() -> None:
    port = MagicMock()
    type(port).out_waiting = PropertyMock(return_value=7)
    transport = SerialTransport(port)
    transport._OUTPUT_DRAIN_TIMEOUT = 0
    transport._OUTPUT_DRAIN_POLL = 0

    with pytest.raises(TransportTimeout, match="7 byte"):
        await transport.flush_output()

    port.reset_output_buffer.assert_not_called()
    port.flush.assert_not_called()


class _CountingPort:
    """A pyserial stand-in counting timeout assignments: each is a port
    reconfiguration, a full SetCommState on Windows. ``feed`` lists
    (seconds from now, bytes) arrivals."""

    def __init__(self, feed: list[tuple[float, bytes]] | None = None) -> None:
        self._timeout: float | None = None
        self._write_timeout: float | None = None
        self.reconfigures = 0
        now = time.monotonic()
        self.feed = [(now + at, data) for at, data in feed or []]
        self.rx = bytearray()

    def _arrive(self) -> None:
        now = time.monotonic()
        while self.feed and self.feed[0][0] <= now:
            self.rx += self.feed.pop(0)[1]

    @property
    def in_waiting(self) -> int:
        self._arrive()
        return len(self.rx)

    @property
    def timeout(self) -> float | None:
        return self._timeout

    @timeout.setter
    def timeout(self, value: float | None) -> None:
        self._timeout = value
        self.reconfigures += 1

    @property
    def write_timeout(self) -> float | None:
        return self._write_timeout

    @write_timeout.setter
    def write_timeout(self, value: float | None) -> None:
        self._write_timeout = value
        self.reconfigures += 1

    def read(self, size: int) -> bytes:
        assert size <= len(self.rx), "read past what the driver holds would block"
        out = bytes(self.rx[:size])
        del self.rx[:size]
        return out

    def write(self, data: bytes) -> int:
        return len(data)


@pytest.mark.asyncio
async def test_reads_leave_the_port_settings_alone() -> None:
    """firmware#3101: setting and restoring the timeout reconfigured a
    Windows port twice per read while U-Boot streamed an md.b dump. The
    agent's direct reads also rely on the port's timeout staying None."""
    port = _CountingPort([(0.0, b"abc"), (0.05, b"def")])
    transport = SerialTransport(port)  # type: ignore[arg-type]

    # Up to size or the timeout, like pyserial's read with a timeout set.
    assert await transport.read(4096, timeout=0.2) == b"abcdef"
    port.feed = [(time.monotonic(), b"0123456789")]
    assert await transport.read(4, timeout=0.2) == b"0123"
    assert await transport.read(4096, timeout=0) == b"456789"
    with pytest.raises(TransportTimeout):
        await transport.read(1, timeout=0.05)
    assert port.reconfigures == 0
    assert port.timeout is None


@pytest.mark.asyncio
async def test_write_restores_the_ports_write_timeout() -> None:
    """send_packet writes to the raw port: it must not inherit 5 s."""
    port = _CountingPort()
    transport = SerialTransport(port)  # type: ignore[arg-type]
    await transport.write(b"\x03")
    assert port.write_timeout is None
