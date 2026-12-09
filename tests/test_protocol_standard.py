"""Tests for the standard HiSilicon boot protocol."""

import asyncio

import pytest

from defib.protocol.crc import ACK_BYTE
from defib.protocol.hisilicon_standard import HiSiliconStandard
from defib.profiles.loader import load_profile
from defib.recovery.events import Stage
from defib.transport.base import TransportTimeout
from defib.transport.mock import MockTransport

PROFILES_DIR = __import__("pathlib").Path(__file__).parent.parent / "src" / "defib" / "profiles" / "data"


class TestHiSiliconStandardMatches:
    def test_matches_known_chip(self):
        assert HiSiliconStandard.matches("hi3516cv300")

    def test_matches_case_insensitive(self):
        assert HiSiliconStandard.matches("HI3516CV300")

    def test_no_match_v500(self):
        assert not HiSiliconStandard.matches("gk7205v500")

    def test_no_match_cv6xx(self):
        assert not HiSiliconStandard.matches("hi3516cv610")


class TestStandardHandshake:
    @pytest.mark.asyncio
    async def test_successful_handshake(self):
        transport = MockTransport()
        # Simulate bootrom sending 5x 0x20
        transport.enqueue_rx(b"\x20\x20\x20\x20\x20")
        # After we send 0xAA, there's nothing more to read during handshake

        protocol = HiSiliconStandard()
        result = await protocol.handshake(transport)

        assert result.success
        assert "Boot mode" in result.message
        # Verify we sent the ACK
        assert ACK_BYTE in transport.all_tx_data

    @pytest.mark.asyncio
    async def test_handshake_with_noise(self):
        transport = MockTransport()
        # Some noise bytes, then 5x 0x20
        transport.enqueue_rx(b"\x00\x00\x15\x20\x20\x20\x20\x20")

        protocol = HiSiliconStandard()
        result = await protocol.handshake(transport)
        assert result.success

    # No timeout test — handshake waits forever for user to power-cycle.
    # User cancels via Ctrl-C, not a timeout.


class TestFastBootRecovery:
    """Regression tests for fast-booting devices where bootrom window is <100ms.

    Real-world observation (hi3516cv300, hi3516ev300):
    The bootrom sends ~25x 0x20 bytes immediately followed by "System startup"
    text in the same serial burst. The entire bootrom-to-SPI-boot transition
    happens in a single serial read (~0.5s after power-on). If the host doesn't
    respond with 0xAA fast enough, the device boots from flash and the handshake
    "succeeds" (it saw 5x 0x20) but the DDR step fails because the device is
    now in U-Boot shell, not download mode.
    """

    # Captured from real IVGHP203Y-AF (hi3516cv300) at T+0.520s:
    # 25x 0x20 immediately followed by \n\r\n\r\nSystem startup\r\n\nUncompress...
    BOOTROM_BURST_CV300 = (
        b"\x20" * 25
        + b"\x0a\x0d\x0a\x0d\x0a"
        + b"System startup\x0d\x0a\x0a"
        + b"Uncompress........Ok\x0d\x0a"
    )

    # What the device echoes back when receiving a HEAD frame while in U-Boot:
    # 0x65='e', then 0xfe (first byte of HEAD frame) echoed with 0x08 (backspace)
    UBOOT_ECHO = b"\x65" + b"\xfe" * 15 + b"\x08" * 200

    @pytest.mark.asyncio
    async def test_fast_boot_handshake_succeeds_but_ddr_fails(self):
        """Current behavior: handshake detects 0x20 but device already left bootrom.

        The 0xAA response arrives too late — device has moved to SPI boot.
        DDR step then fails because device echoes frames instead of ACKing.
        """
        transport = MockTransport(flush_clears_buffer=True)

        # Bootrom burst: 0x20 * 25 + boot text (all in one read)
        transport.enqueue_rx(self.BOOTROM_BURST_CV300)

        protocol = HiSiliconStandard()
        result = await protocol.handshake(transport)

        # Handshake "succeeds" — it saw 5x 0x20 and sent 0xAA
        assert result.success

        # But the remaining boot text was flushed by flush_input().
        # Now when DDR step tries to talk to the bootrom, the device
        # is actually in U-Boot and echoes back frame data instead of ACKing.
        profile = load_profile("hi3516cv300", PROFILES_DIR)
        protocol.set_profile(profile)

        # Enqueue what the U-Boot shell sends back when it receives frame data
        transport.enqueue_rx(self.UBOOT_ECHO)

        firmware_result = await protocol.send_firmware(transport, b"\x00" * 1024)

        # DDR step fails — the echoed bytes don't match ACK_BYTE
        assert not firmware_result.success
        assert "DDR" in (firmware_result.error or "")

    @pytest.mark.asyncio
    async def test_power_off_detection_triggers_flood(self):
        """Manual mode: device sends data, goes silent, handshake floods 0xAA.

        Regression test for TUI hang: continuous 0xAA to a running device
        generates 0x07 (BEL) echoes that break 0x20 detection. Fix: only
        start flooding after detecting power-off (timeout after data).
        """
        transport = MockTransport(flush_clears_buffer=True)

        # Phase 1: Running device sends non-0x20 data (e.g. shell output)
        transport.enqueue_rx(b"\x07\x07\x07")

        protocol = HiSiliconStandard()
        # Default: continuous_ack=False (manual/TUI mode)
        assert not protocol._continuous_ack

        # Phase 2+3 will be fed after the running-device data is consumed
        # and a timeout triggers the power-off detection.
        # We use a background task to simulate the reboot delay.
        async def simulate_reboot():
            # Wait for the handshake to consume the 0x07 bytes and hit timeouts
            await asyncio.sleep(0.15)
            # Device reboots: bootrom sends 0x20 pattern + ACKs for frames
            transport.enqueue_rx(b"\x20" * 5)

        reboot_task = asyncio.create_task(simulate_reboot())

        result = await protocol.handshake(transport)
        await reboot_task

        assert result.success
        # Verify 0xAA was sent (flooding started after power-off detection)
        assert b"\xaa" in transport.all_tx_data

    @pytest.mark.asyncio
    async def test_no_flood_while_device_running(self, monkeypatch):
        """Manual mode: no 0xAA sent while device is active (avoids 0x07 echo).

        If we flood 0xAA to a running Linux/U-Boot, it echoes 0x07 (BEL)
        which pollutes the buffer and prevents bootrom detection.
        """
        t = _ScriptedLine(monkeypatch)
        t.text(0.0, b"shell output\r\n")
        t.text(0.5, b"\x20" * 5)  # bootrom after a 0.5 s quiet line
        result = await HiSiliconStandard().handshake(t)
        assert result.success
        # Nothing at all went out while the device was printing; the only
        # write is the lone ACK to the markers.
        assert t.writes == [(pytest.approx(0.5 + 4 * t.BYTE_S), b"\xaa")]


    @pytest.mark.asyncio
    async def test_continuous_ack_sends_aa_before_bootrom(self):
        """With continuous_ack, handshake sends 0xAA before seeing any 0x20.

        This ensures the bootrom sees 0xAA immediately on startup,
        catching the <100ms window that manual response misses.
        """
        transport = MockTransport(flush_clears_buffer=True)

        # Simulate: several timeouts (device hasn't booted yet), then bootrom
        transport.enqueue_rx(b"\x20" * 5)

        protocol = HiSiliconStandard()
        protocol.set_continuous_ack(True)
        result = await protocol.handshake(transport)

        assert result.success
        # Verify 0xAA was sent BEFORE the bootrom pattern was fully consumed
        # (continuous mode sends 0xAA on every loop iteration)
        assert b"\xaa" in transport.all_tx_data

    @pytest.mark.asyncio
    async def test_fast_boot_full_recovery_cv300(self):
        """Full automated recovery must succeed on a fast-booting hi3516cv300.

        This is the target behavior: power-cycle + continuous_ack + recovery
        should work end-to-end even when the bootrom window is very short.
        """
        transport = MockTransport(flush_clears_buffer=False)
        profile = load_profile("hi3516cv300", PROFILES_DIR)

        # Simulate successful bootrom entry: 5x 0x20, then ACKs for all frames
        transport.enqueue_rx(b"\x20" * 5)
        transport.enqueue_rx(ACK_BYTE * 200)

        protocol = HiSiliconStandard()
        protocol.set_profile(profile)
        protocol.set_continuous_ack(True)

        hs = await protocol.handshake(transport)
        assert hs.success

        firmware = bytes(range(256)) * 100  # 25600 bytes
        result = await protocol.send_firmware(transport, firmware)

        assert result.success
        assert Stage.DDR_INIT in result.stages_completed
        assert Stage.SPL in result.stages_completed
        assert Stage.UBOOT in result.stages_completed

    @pytest.mark.asyncio
    async def test_fast_boot_full_recovery_ev300(self):
        """Full automated recovery must succeed on a fast-booting hi3516ev300."""
        transport = MockTransport(flush_clears_buffer=False)
        profile = load_profile("hi3516ev300", PROFILES_DIR)

        transport.enqueue_rx(b"\x20" * 5)
        transport.enqueue_rx(ACK_BYTE * 200)

        protocol = HiSiliconStandard()
        protocol.set_profile(profile)
        protocol.set_continuous_ack(True)

        hs = await protocol.handshake(transport)
        assert hs.success

        firmware = bytes(range(256)) * 100
        result = await protocol.send_firmware(transport, firmware)

        assert result.success
        assert Stage.DDR_INIT in result.stages_completed
        assert Stage.SPL in result.stages_completed
        assert Stage.UBOOT in result.stages_completed


class _LineDone(Exception):
    """The scripted line has nothing more to say."""


class _ScriptedLine:
    """A serial line on a scripted clock: bytes arrive at given times, and a
    read times out only if nothing arrives within its timeout. Ends the
    handshake (which otherwise waits forever) once the script runs out."""

    BYTE_S = 1 / 11520  # one byte at 115200 8N1

    def __init__(self, monkeypatch, tail_s: float = 3.0) -> None:
        import defib.protocol.hisilicon_standard as hs

        self.now = 0.0
        self.rx: list[tuple[float, bytes]] = []
        self.writes: list[tuple[float, bytes]] = []
        self.tail_s = tail_s
        monkeypatch.setattr(hs, "_monotonic", lambda: self.now)

    def text(self, at: float, data: bytes) -> None:
        for i, b in enumerate(data):
            self.rx.append((at + i * self.BYTE_S, bytes([b])))

    async def read(self, size: int, timeout: float | None = None) -> bytes:
        await asyncio.sleep(0)
        if not self.rx:
            self.now += timeout or 0
            if self.now > self.tail_s:
                raise _LineDone
            raise TransportTimeout("quiet")
        at, b = self.rx[0]
        if timeout is not None and at > self.now + timeout:
            self.now += timeout
            raise TransportTimeout("quiet")
        self.rx.pop(0)
        self.now = max(self.now, at)
        return b

    async def write(self, data: bytes) -> None:
        self.writes.append((self.now, bytes(data)))

    async def flush_input(self) -> None:
        self.rx = [(at, b) for at, b in self.rx if at > self.now]


BANNER_190 = (
    b"mmcblk0: p1\r\n\r\n"
    b"            _ _ _ _ _ _ _ _ _ _ _ _\r\n"
    b"            \\  _  _   _  _ _ ___\r\n"
)


class TestConsoleSpacesAreNotMarkers:
    """#190: the stock Linux banner on a Hi3518EV300 has runs of twelve
    spaces, which the handshake used to take for bootrom markers."""

    @pytest.mark.asyncio
    async def test_banner_is_not_a_handshake(self, monkeypatch):
        t = _ScriptedLine(monkeypatch)
        t.text(0.0, BANNER_190)
        with pytest.raises(_LineDone):
            await HiSiliconStandard().handshake(t)
        # No lone ACK. The 64-byte flood may start, but only after the line
        # has been quiet for the 1 s manual-mode read timeout.
        assert all(len(w) == 64 for _, w in t.writes)
        assert all(at >= 1.0 for at, _ in t.writes)

    @pytest.mark.asyncio
    async def test_spaces_after_a_short_pause_in_console_output(self, monkeypatch):
        t = _ScriptedLine(monkeypatch)
        t.text(0.0, b"Linux\r\n")
        t.text(0.05, b" " * 12 + b"_ _\r\n")  # 50 ms pause: still console output
        with pytest.raises(_LineDone):
            await HiSiliconStandard().handshake(t)
        assert not any(w == b"\xaa" for _, w in t.writes)

    @pytest.mark.asyncio
    async def test_markers_after_a_quiet_line_count(self, monkeypatch):
        t = _ScriptedLine(monkeypatch)
        t.text(0.0, b"login: ")
        t.text(0.2, b"\x20" * 5)
        result = await HiSiliconStandard().handshake(t)
        assert result.success
        assert [w for _, w in t.writes] == [b"\xaa"]

    @pytest.mark.asyncio
    async def test_after_a_250ms_reset_pulse_in_flood_mode(self, monkeypatch):
        """Automated power control (Vectis pulses 250 ms): text just before
        power-off, a short marker burst right after power-on."""
        t = _ScriptedLine(monkeypatch)
        t.text(0.0, b"# reboot\r\n")
        t.text(0.25, b"\x20" * 6 + b"\r\nSystem startup\r\n")
        protocol = HiSiliconStandard()
        protocol.set_continuous_ack(True)
        result = await protocol.handshake(t)
        assert result.success

    @pytest.mark.asyncio
    async def test_long_run_counts_when_queued_behind_text(self, monkeypatch):
        """A bridge that delivers queued bytes together hides the quiet gap
        before the markers; their length still gives them away."""
        t = _ScriptedLine(monkeypatch)
        t.text(0.0, b"login:" + b"\x20" * 40)
        result = await HiSiliconStandard().handshake(t)
        assert result.success
        assert [w for _, w in t.writes] == [b"\xaa"]


class TestStandardFirmwareTransfer:
    @pytest.mark.asyncio
    async def test_send_firmware_no_profile(self):
        transport = MockTransport()
        protocol = HiSiliconStandard()
        result = await protocol.send_firmware(transport, b"\x00" * 1024)
        assert not result.success
        assert "No profile" in (result.error or "")

    @pytest.mark.asyncio
    async def test_send_ddr_step(self):
        """Test DDR step transfer with ACK responses."""
        transport = MockTransport(flush_clears_buffer=False)
        profile = load_profile("hi3516cv300", PROFILES_DIR)

        protocol = HiSiliconStandard()
        protocol.set_profile(profile)

        # Enqueue ACKs: head + data + tail for DDR step
        # Then head + data chunks + tail for SPL
        # Then head + data chunks + tail for U-Boot
        # Each frame send needs one ACK
        ack_count = 200  # Enough ACKs for all frames
        transport.enqueue_rx(ACK_BYTE * ack_count)

        progress_events: list[object] = []
        firmware = bytes(range(256)) * 100  # 25600 bytes

        result = await protocol.send_firmware(
            transport, firmware,
            on_progress=lambda e: progress_events.append(e),
        )

        assert result.success
        assert Stage.DDR_INIT in result.stages_completed
        assert Stage.SPL in result.stages_completed
        assert Stage.UBOOT in result.stages_completed
        assert Stage.COMPLETE in result.stages_completed
        assert len(progress_events) > 0


class TestDetectSplSize:
    """Regression tests for _detect_spl_size — see PR #55 + gzip-detection fix.

    Bug history:
      - PR #55 added LZMA-header detection so SVB-enabled av200 SPL (>profile_max)
        wasn't truncated. Used max(detected, profile_max).
      - hi3516av300 OpenIPC builds use gzip (not LZMA) for the embedded U-Boot
        and the SPL is more compact than HiTool's reference. With max(), defib
        sent profile_max (24KB) which overshoots the 21KB code into bootrom RAM
        and hangs the SPL transfer mid-chunk.
      - Fix: also detect gzip; trust the detected boundary regardless of
        profile_max; round DOWN to 1KB so we never spill into compressed bytes.
    """

    @staticmethod
    def _detect(firmware: bytes, profile_max: int = 0x6000) -> int:
        return HiSiliconStandard._detect_spl_size(firmware, profile_max)

    def test_gzip_header_detected_below_profile_max(self):
        # Real av300 layout: gzip at 0x52F0 inside a profile_max=0x6000 window.
        firmware = bytes(0x52F0) + b"\x1f\x8b\x08" + b"\x00" * 100
        # Round DOWN to 1 KB — never include any byte of the gzip payload.
        assert self._detect(firmware, profile_max=0x6000) == 0x5000

    def test_gzip_header_above_profile_max(self):
        firmware = bytes(0x6800) + b"\x1f\x8b\x08" + b"\x00" * 100
        assert self._detect(firmware, profile_max=0x6000) == 0x6800

    def test_lzma_header_detected_below_profile_max(self):
        # 0x5D + dict_size 0x10000 (64K) is a valid LZMA header.
        firmware = bytes(0x5400) + b"\x5d\x00\x00\x01\x00" + b"\x00" * 100
        assert self._detect(firmware, profile_max=0x6000) == 0x5400

    def test_lzma_header_rounds_down(self):
        # Header at 0x53F0 rounds DOWN to 0x5000 (not up to 0x5400).
        firmware = bytes(0x53F0) + b"\x5d\x00\x00\x01\x00" + b"\x00" * 100
        assert self._detect(firmware, profile_max=0x6000) == 0x5000

    def test_lzma_invalid_dict_size_ignored(self):
        # 0x5D followed by garbage dict size is not a real LZMA header.
        firmware = bytes(0x5400) + b"\x5d\xff\xff\xff\xff" + b"\x00" * 100
        # Falls through to profile_max because no valid marker found.
        assert self._detect(firmware, profile_max=0x6000) == 0x6000

    def test_no_marker_falls_back_to_profile_max(self):
        firmware = b"\xa5" * 0x10000
        assert self._detect(firmware, profile_max=0x6000) == 0x6000

    def test_marker_before_search_window_ignored(self):
        # The scan starts at 0x4000 — markers in the .reg region don't count.
        firmware = bytes(0x100) + b"\x1f\x8b\x08" + bytes(0x6000)
        assert self._detect(firmware, profile_max=0x6000) == 0x6000

    def test_sram_limit_caps_detected_above_ceiling(self):
        # Real hi3520dv200 OpenIPC scenario: single-blob mini-boot self-extractor
        # with LZMA payload at file offset 0x4400 (well past the chip's ~0x3B00
        # SRAM window from spl_address 0x04010500). Without the cap defib uploads
        # past the SRAM ceiling and the bootrom faults mid-SPL (returns 0x20
        # instead of 0xAA, re-enters boot mode). With sram_limit set the SPL
        # upload stays within the SRAM window.
        firmware = bytes(0x4400) + b"\x5d\x00\x00\x01\x00" + b"\x00" * 100
        assert HiSiliconStandard._detect_spl_size(
            firmware, profile_max=0x2300, sram_limit=0x3B00,
        ) == 0x3B00

    def test_sram_limit_unchanged_when_detected_below_ceiling(self):
        # Detection below sram_limit returns detected value, not the limit.
        firmware = bytes(0x5400) + b"\x5d\x00\x00\x01\x00" + b"\x00" * 100
        assert HiSiliconStandard._detect_spl_size(
            firmware, profile_max=0x6000, sram_limit=0x8000,
        ) == 0x5400

    def test_sram_limit_none_preserves_legacy_above_profile_max(self):
        # Existing PR #55 semantic: with sram_limit=None, detected may exceed
        # profile_max (SVB-enabled av200/av300 SPLs are larger than HiTool's
        # reference). The new sram_limit field is opt-in per profile and MUST
        # NOT alter behavior for chips that don't set it.
        firmware = bytes(0x6800) + b"\x1f\x8b\x08" + b"\x00" * 100
        assert HiSiliconStandard._detect_spl_size(
            firmware, profile_max=0x6000, sram_limit=None,
        ) == 0x6800

    def test_sram_limit_does_not_extend_below_profile_max_fallback(self):
        # When no marker is detected at all, fall back to profile_max — the
        # sram_limit cap only applies to detected boundaries. profile_max is
        # already known to be a safe upload size in the no-detection path.
        firmware = b"\xa5" * 0x10000
        assert HiSiliconStandard._detect_spl_size(
            firmware, profile_max=0x2300, sram_limit=0x3B00,
        ) == 0x2300

    def test_hi3520dv200_profile_wires_sram_limit(self):
        # End-to-end profile load: the hi3520dv200.json SRAMLIMIT field parses
        # into spl_sram_limit and is the expected 0x3B00. Catches accidental
        # field removal / schema rename.
        profile = load_profile("hi3520dv200", PROFILES_DIR)
        assert profile.spl_sram_limit == 0x3B00

    def test_hi3518ev200_profile_wires_sram_limit(self):
        # OpenIPC/firmware#2299: u-boot-hi3518ev200-universal.bin (135452 B)
        # carries its LZMA payload at file offset 0x4BB0, so detection returns
        # 0x4800 (18 chunks) — 3328 B past the chip's SRAM ceiling. The upload
        # ACKed chunks 1-14 (up to 0x04013D00) and the bootrom faulted on chunk
        # 15, which crosses 0x04014000; the reporter saw "Failed to send SPL" at
        # 78% (14/18). ev200's SRAM window from spl_address 0x04010500 ends at
        # 0x04014000, i.e. 0x3B00 — the same ceiling already confirmed on the
        # sibling hi3520dv200 (PR #78), and exactly what HiTool's own FILELEN
        # for this chip uploads.
        profile = load_profile("hi3518ev200", PROFILES_DIR)
        assert profile.spl_sram_limit == 0x3B00
        assert profile.spl_address + profile.spl_sram_limit == 0x04014000

    def test_hi3518ev200_openipc_layout_is_capped(self):
        # The real file's boundary (LZMA at 0x4BB0 -> 0x4800) capped to 0x3B00.
        firmware = bytes(0x4BB0) + b"\x5d\x00\x00\x00\x01" + b"\x00" * 100
        assert HiSiliconStandard._detect_spl_size(
            firmware, profile_max=0x3B00, sram_limit=None,
        ) == 0x4800
        assert HiSiliconStandard._detect_spl_size(
            firmware, profile_max=0x3B00, sram_limit=0x3B00,
        ) == 0x3B00

    def test_hi3516cv200_profile_wires_sram_limit(self):
        # Same silicon window as its hi3518ev200 sibling: identical ADDRESS and
        # FILELEN (only PRESTEP0 differs), so spl_address 0x04010500 + 0x3B00
        # lands on the same 0x04014000 ceiling. u-boot-hi3516cv200-universal.bin
        # carries its LZMA payload at 0x4BB0 too, so detection returns the same
        # 0x4800 and would overrun by the same 3328 B. See OpenIPC/firmware#2299
        # for the ev200 hardware trace this is derived from.
        profile = load_profile("hi3516cv200", PROFILES_DIR)
        assert profile.spl_sram_limit == 0x3B00
        assert profile.spl_address + profile.spl_sram_limit == 0x04014000

    def test_aliased_chips_share_the_sram_window_of_the_uboot_they_boot(self):
        # hi3518ev201 boots hi3518ev200's U-Boot (CHIP_TO_FIRMWARE), whose
        # -nor build puts its payload at 0x4C00: a profile at the same SPL
        # address without the same SRAMLIMIT would send all of it into the
        # 0x3B00 window (OpenIPC/firmware#2299).
        from defib.firmware import CHIP_TO_FIRMWARE

        checked = 0
        for chip, fw in CHIP_TO_FIRMWARE.items():
            if chip == fw:
                continue
            try:
                own = load_profile(chip, PROFILES_DIR)
                donor = load_profile(fw, PROFILES_DIR)
            except Exception:
                continue
            if own.spl_address != donor.spl_address:
                continue
            checked += 1
            assert own.spl_sram_limit == donor.spl_sram_limit, chip
        assert checked > 0

    def test_profile_without_sram_limit_returns_none(self):
        # Chips without the optional SRAMLIMIT field continue to return None.
        profile = load_profile("hi3516ev300", PROFILES_DIR)
        assert profile.spl_sram_limit is None


class TestZeroLongFfRuns:
    """Regression tests for _zero_long_ff_runs.

    The hi3516cv500-family bootrom hangs mid-DATA frame when payload contains
    >=12 consecutive 0xFF bytes (likely a UART RX-path quirk in the bootrom).
    These runs only appear as inert padding between SPL code and the
    compressed U-Boot payload, so zeroing them is safe.
    """

    @staticmethod
    def _zero(firmware: bytes, threshold: int = 12) -> bytes:
        return HiSiliconStandard._zero_long_ff_runs(firmware, threshold)

    def test_run_at_threshold_is_zeroed(self):
        firmware = b"\xaa" + b"\xff" * 12 + b"\xbb"
        out = self._zero(firmware)
        assert out == b"\xaa" + b"\x00" * 12 + b"\xbb"

    def test_run_below_threshold_preserved(self):
        firmware = b"\xaa" + b"\xff" * 11 + b"\xbb"
        assert self._zero(firmware) == firmware

    def test_run_at_end_of_buffer_zeroed(self):
        firmware = b"\xaa" + b"\xff" * 16
        out = self._zero(firmware)
        assert out == b"\xaa" + b"\x00" * 16

    def test_no_runs_returns_unchanged(self):
        firmware = bytes(range(256)) * 4
        assert self._zero(firmware) is firmware  # short-circuits, no copy

    def test_multiple_runs_all_zeroed(self):
        firmware = b"\xff" * 12 + b"\xaa" + b"\xff" * 13 + b"\xbb"
        out = self._zero(firmware)
        assert out == b"\x00" * 12 + b"\xaa" + b"\x00" * 13 + b"\xbb"

    def test_av300_padding_pattern(self):
        # The exact pattern from hi3516av300 u-boot.bin at offset 0x52E0:
        # 4 SPL bytes, 12 0xFF padding, gzip header.
        firmware = bytes([0x04, 0x00, 0x02, 0x12]) + b"\xff" * 12 + b"\x1f\x8b\x08"
        out = self._zero(firmware)
        assert out == bytes([0x04, 0x00, 0x02, 0x12]) + b"\x00" * 12 + b"\x1f\x8b\x08"


class TestSplTailNonFatalForFrameBlast:
    """Regression test for av200/av300 SPL TAIL handling.

    On chips with PRESTEP0 (frame-blast handshake), the SPL detaches the
    bootrom protocol handler as soon as it has received all declared bytes,
    so the TAIL frame is never ACKed. Treating that as fatal stalls the
    install at SPL completion. (Mirrors the existing U-Boot TAIL behavior.)
    """

    @pytest.mark.asyncio
    async def test_spl_tail_no_ack_succeeds_for_av300(self):
        transport = MockTransport(flush_clears_buffer=False)
        profile = load_profile("hi3516av300", PROFILES_DIR)
        protocol = HiSiliconStandard()
        protocol.set_profile(profile)

        # av300 profile_max is 0x6000 = 24576 bytes = 24 chunks of 1024.
        # No marker in zeros, so _detect_spl_size falls back to profile_max.
        firmware = b"\x00" * profile.spl_max_size
        spl_chunks = (profile.spl_max_size + 1023) // 1024

        # ACKs for SPL HEAD + chunks. Deliberately NO ACK for TAIL —
        # TAIL retries time out, then fall through (because prestep_data is set).
        transport.enqueue_rx(ACK_BYTE * (1 + spl_chunks))

        ok = await protocol._send_spl(transport, firmware, profile)
        assert ok, "av300 SPL must succeed even without TAIL ACK"

    @pytest.mark.asyncio
    async def test_spl_tail_no_ack_fails_for_chip_without_prestep(self):
        # On chips WITHOUT prestep_data, TAIL ACK is required — verify the
        # legacy strict behavior is preserved.
        transport = MockTransport(flush_clears_buffer=False)
        profile = load_profile("gk7201v300", PROFILES_DIR)  # no PRESTEP0
        assert profile.prestep_data is None
        protocol = HiSiliconStandard()
        protocol.set_profile(profile)

        firmware = b"\x00" * profile.spl_max_size
        spl_chunks = (profile.spl_max_size + 1023) // 1024
        # ACKs for HEAD + chunks, no TAIL ACK.
        transport.enqueue_rx(ACK_BYTE * (1 + spl_chunks))

        ok = await protocol._send_spl(transport, firmware, profile)
        assert not ok, "chips without prestep_data must still treat SPL TAIL as fatal"


class TestWriteTimeoutRetry:
    """Regression test for write-timeout handling in _send_frame_with_retry.

    Previously, transport.write() blocked outside the try/except, so a hung
    write (e.g. PL2303 TX buffer not draining) would propagate a raw
    TransportTimeout up to the caller — bypassing the retry loop entirely.
    Now the write is inside the try block: a transient write failure is
    treated like an ACK timeout and retried.
    """

    @pytest.mark.asyncio
    async def test_transient_write_timeout_is_retried(self):
        class FlakeyTransport(MockTransport):
            """Times out the first N writes, then behaves normally."""
            def __init__(self, fail_writes: int) -> None:
                super().__init__(flush_clears_buffer=False)
                self._remaining_failures = fail_writes

            async def write(self, data: bytes) -> None:
                if self._remaining_failures > 0:
                    self._remaining_failures -= 1
                    raise TransportTimeout("simulated write hang")
                await super().write(data)

        transport = FlakeyTransport(fail_writes=2)
        transport.enqueue_rx(ACK_BYTE)

        protocol = HiSiliconStandard()
        # _send_head goes through _send_frame_with_retry.
        ok = await protocol._send_head(transport, length=64, address=0x04017000)
        assert ok, "retry loop must recover from transient write timeouts"

    @pytest.mark.asyncio
    async def test_transient_output_drain_timeout_is_retried(self):
        """A stalled TX queue must be retried, not raised past the caller.

        SerialTransport.flush_output() waits for queued bytes to drain and
        raises TransportTimeout when they do not. The flush runs before every
        retransmission, so if it sits outside the try block a hung adapter
        aborts the whole burn instead of costing one attempt.
        """
        class StalledDrainTransport(MockTransport):
            """Fails flush_output() the first N times, then drains normally."""
            def __init__(self, fail_flushes: int) -> None:
                super().__init__(flush_clears_buffer=False)
                self._remaining_failures = fail_flushes

            async def flush_output(self) -> None:
                if self._remaining_failures > 0:
                    self._remaining_failures -= 1
                    raise TransportTimeout("simulated TX queue stall")

        transport = StalledDrainTransport(fail_flushes=2)
        transport.enqueue_rx(ACK_BYTE)

        protocol = HiSiliconStandard()
        ok = await protocol._send_head(transport, length=64, address=0x04017000)
        assert ok, "retry loop must recover from a transient output-drain stall"


class TestFrameAckSkipsLeadingGarbage:
    """Regression for the rack-pod TCP-bridge failure mode.

    Symptom: the bridge buffers camera UART output while no client is
    connected, then dumps it as the first bytes the host reads. The old
    `_send_frame_with_retry` bailed on the first non-ACK byte, so each
    of 16 retries chewed one buffered garbage byte in <1 ms — frame
    "FAILED after 16 retries" without ever waiting for the real ACK.

    The fix reads bytes within the per-attempt timeout until ACK_BYTE
    is found (or the timeout fires on a silent line). One attempt is
    enough to skim past any pre-existing chatter and pick up the ACK.
    """

    @pytest.mark.asyncio
    async def test_ack_after_leading_garbage_is_accepted(self):
        transport = MockTransport(flush_clears_buffer=False)
        # 16 bytes of bridge-buffered junk followed by a real ACK.
        transport.enqueue_rx(b"\xfe\x5e\x40\xff\x5e\x41\x5e\x40"
                             b"\x5e\x40\x5e\x40\x40\x5e\x41\x30")
        transport.enqueue_rx(ACK_BYTE)

        protocol = HiSiliconStandard()
        ok = await protocol._send_head(transport, length=64, address=0x04017000)
        assert ok, "must skim past leading garbage and find the ACK"

    @pytest.mark.asyncio
    async def test_silent_line_still_times_out(self):
        """If the device never ACKs, the retry budget must still expire."""
        transport = MockTransport(flush_clears_buffer=False)
        # No data ever enqueued — read() will TransportTimeout immediately.

        protocol = HiSiliconStandard()
        ok = await protocol._send_head(transport, length=64, address=0x04017000)
        assert not ok, "silent line must fail after retries"

    @pytest.mark.asyncio
    async def test_pure_ack_still_accepted_on_first_byte(self):
        """No garbage: ACK as the very first byte should still work."""
        transport = MockTransport(flush_clears_buffer=False)
        transport.enqueue_rx(ACK_BYTE)

        protocol = HiSiliconStandard()
        ok = await protocol._send_head(transport, length=64, address=0x04017000)
        assert ok
