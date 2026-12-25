"""Flash operations on a SigmaStar camera, with its CPU out of the way.

``park`` comes before every write (see the package text). Block 0, which holds
the first-stage loader, is erased first and written last, after everything else
has been read back: a run cut short leaves a camera that starts nothing, and the
bridge answers on it as before.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Sequence

from defib.recovery.events import ProgressEvent, Stage
from defib.recovery.nor_image import (
    ERASE_SIZE,
    ProgressCallback,
    Segment,
    check_segments,
)
from defib.sigmastar.bridge import (
    NOT_FOUND,
    REGISTER_SLAVE,
    SDA_LOW,
    UNUSED_ADDRESS,
    I2cMaster,
    SigmaStarBridge,
)
from defib.sigmastar.ch347 import Ch347Error, SigmaStarError
from defib.sigmastar.nor import SpiNor

READ_SIZE = 0x2000
#: The SoC answers again within 0.1 s of a reset.
RESET_SECONDS = 0.5
#: RouterOS returns from a power cycle before it has cut the power, and the
#: camera then runs on for a moment.
POWER_CUT_SECONDS = 3.0
#: The bus flickers for some 50 ms as the supply comes up: look for 0.5 s.
PROBE_SECONDS = 0.02
ATTACH_PROBES = 25
#: This many missed in a row are a power cut and not console output.
GONE_PROBES = 5
#: The first messages of ``park`` still share the wire with the console.
PARK_ATTEMPTS = 3


class SigmaStarRecovery:
    def __init__(self, bus: I2cMaster) -> None:
        self._bridge = SigmaStarBridge(bus)
        self._nor = SpiNor(self._bridge)
        self.parked = False
        #: Set before the first erase: the flash may no longer be bootable.
        self.touched = False
        self.flash_size = 0

    def close(self) -> None:
        self._bridge.close()

    async def attach(self, timeout: float) -> None:
        """Wait until the camera answers most probes of a short window.

        Not all of them: a running system prints on the same wire, and each
        line it prints spoils a probe or two.
        """
        deadline = time.monotonic() + timeout
        while True:
            hits = [await self._probe() for _ in range(ATTACH_PROBES)]
            if sum(hits) >= ATTACH_PROBES * 0.8:
                return
            if time.monotonic() >= deadline:
                held = await asyncio.to_thread(self._bridge.answers, UNUSED_ADDRESS)
                raise SigmaStarError(SDA_LOW if held else NOT_FOUND)

    async def _probe(self) -> bool:
        await asyncio.sleep(PROBE_SECONDS)
        return await asyncio.to_thread(self._bridge.present)

    async def wait_power_cut(self) -> None:
        """After a power cycle: let the camera go away, if it has not been already.

        Controllers that block until power is back leave nothing to see here.
        """
        deadline = time.monotonic() + POWER_CUT_SECONDS
        missing = 0
        while time.monotonic() < deadline and missing < GONE_PROBES:
            missing = 0 if await self._probe() else missing + 1

    def _park(self) -> None:
        bridge = self._bridge
        if not bridge.answers(REGISTER_SLAVE):
            raise SigmaStarError(f"no register slave at {REGISTER_SLAVE:#04x}")
        # The receiver doubles as the reset's witness: a reset turns it on.
        bridge.disable_console_rx()
        bridge.start()
        bridge.reset()
        time.sleep(RESET_SECONDS)
        if not bridge.console_rx():
            raise SigmaStarError("the SoC did not reset")
        if bridge.start():
            raise SigmaStarError("the flash bridge did not stay on across the reset")
        bridge.disable_console_rx()

    async def park(self) -> None:
        """Reset the SoC with the bridge on, so that nothing runs on it."""
        for attempt in range(1, PARK_ATTEMPTS + 1):
            try:
                await asyncio.to_thread(self._park)
                break
            except Ch347Error:
                raise
            except SigmaStarError:
                if attempt == PARK_ATTEMPTS:
                    raise
        self.parked = True

    async def identify(self) -> str:
        """Start the bridge, check the flash chip, learn its size."""
        def run() -> bytes:
            self._bridge.start()
            chip = self._nor.read_id()
            self.flash_size = self._nor.size(chip)
            return chip

        return (await asyncio.to_thread(run)).hex()

    def _start_camera(self) -> None:
        self._bridge.stop()
        self._bridge.reset()

    async def start_camera(self) -> None:
        """Turn the bridge off and reset: the camera boots from its flash."""
        await asyncio.to_thread(self._start_camera)
        self.parked = False

    async def release(self) -> None:
        """Turn the bridge off without a reset."""
        await asyncio.to_thread(self._bridge.stop)

    async def read(
        self,
        offset: int,
        length: int,
        on_chunk: Callable[[bytes], object] | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> bytes:
        """Read flash. With ``on_chunk`` the data goes there, not to the result."""
        if offset < 0 or length < 0 or offset + length > self.flash_size:
            raise ValueError("read outside the flash")
        out = bytearray()
        done = 0
        while done < length:
            size = min(READ_SIZE, length - done)
            chunk = await asyncio.to_thread(self._nor.read, offset + done, size)
            if on_chunk is not None:
                on_chunk(chunk)
            else:
                out += chunk
            done += size
            if on_progress is not None:
                on_progress(ProgressEvent(Stage.FLASH_READ, done, length))
        return bytes(out)

    async def probe_read(self) -> None:
        """Read block 0 twice: the same bytes must come back."""
        if await self.read(0, ERASE_SIZE) != await self.read(0, ERASE_SIZE):
            raise SigmaStarError(
                "two reads of block 0 differ: not a link to write flash over. "
                "Shorten the wires or use --i2c-speed 100"
            )

    async def dump(
        self,
        offset: int,
        length: int,
        write: Callable[[bytes], object],
        on_progress: ProgressCallback | None = None,
    ) -> int:
        await self.read(offset, length, write, on_progress)
        return length

    async def _write_block(self, name: str, at: int, data: bytes) -> None:
        await asyncio.to_thread(self._nor.erase, at)
        await asyncio.to_thread(self._nor.program, at, data)
        got = await self.read(at, len(data))
        if got != data:
            bad = next(i for i in range(len(data)) if got[i] != data[i])
            raise SigmaStarError(
                f"{name}: flash differs at {at + bad:#x} "
                f"(read {got[bad]:02x}, want {data[bad]:02x})"
            )

    async def write(
        self,
        segments: Sequence[Segment],
        flash_size: int,
        on_progress: ProgressCallback | None = None,
    ) -> int:
        """Erase, program and read back every block, block 0 last.

        Returns the bytes of flash rewritten.
        """
        ordered = check_segments(segments, flash_size)
        if flash_size != self.flash_size:
            raise SigmaStarError(f"the flash has {self.flash_size:#x} bytes, not {flash_size:#x}")
        if not self.parked:
            raise SigmaStarError("the camera's CPU is not parked: it could write the flash too")
        blocks = [
            (s.name, s.offset + at, s.data[at:at + ERASE_SIZE].ljust(ERASE_SIZE, b"\xff"))
            for s in ordered
            for at in range(0, s.end - s.offset, ERASE_SIZE)
        ]
        self.touched = True
        await asyncio.to_thread(self._nor.unprotect)
        if blocks and blocks[0][1] == 0:
            await asyncio.to_thread(self._nor.erase, 0)
            blocks.append(blocks.pop(0))
        total = len(blocks) * ERASE_SIZE
        for number, (name, at, data) in enumerate(blocks, 1):
            await self._write_block(name, at, data)
            if on_progress is not None:
                on_progress(ProgressEvent(Stage.FLASH_WRITE, number * ERASE_SIZE, total))
        return total
