"""Focused tests for local serial transport TX-drain semantics."""

from __future__ import annotations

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
    reconfiguration, a full SetCommState on Windows."""

    def __init__(self) -> None:
        self._timeout: float | None = None
        self._write_timeout: float | None = None
        self.reconfigures = 0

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
        return b"x"

    def write(self, data: bytes) -> int:
        return len(data)


@pytest.mark.asyncio
async def test_repeated_calls_do_not_reconfigure_the_port() -> None:
    """firmware#3101: set-and-restore reconfigured a Windows port twice per
    read while U-Boot was streaming an md.b dump."""
    port = _CountingPort()
    transport = SerialTransport(port)  # type: ignore[arg-type]

    for _ in range(10):
        assert await transport.read(4096, timeout=0.1) == b"x"
        await transport.write(b"\x03")
    assert port.reconfigures == 2  # once for each timeout, the first time
    assert port.timeout == 0.1
    assert port.write_timeout == 5.0

    await transport.read(1, timeout=None)
    assert port.timeout is None
    assert port.reconfigures == 3
