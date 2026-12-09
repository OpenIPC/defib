"""Tests for flash dump via U-Boot serial console."""

import asyncio
import os
import tempfile

import pytest

from defib.flashdump import detect_flash_from_text, get_ram_staging_addr, parse_md_line, parse_md_output


class TestParseMdLine:
    def test_standard_line(self):
        line = "82000000: ff ff ff ff ff ff ff ff ff ff ff ff ff ff ff ff    ................"
        result = parse_md_line(line)
        assert result is not None
        addr, data = result
        assert addr == 0x82000000
        assert data == b"\xff" * 16

    def test_mixed_data(self):
        line = "82000010: 48 69 53 69 6c 69 63 6f 6e 00 00 00 00 00 00 00    HiSilico........"
        result = parse_md_line(line)
        assert result is not None
        addr, data = result
        assert addr == 0x82000010
        assert data[:8] == b"HiSilico"

    def test_partial_line(self):
        """Last line of a dump may have fewer than 16 bytes."""
        line = "82000ff0: 01 02 03 04"
        result = parse_md_line(line)
        assert result is not None
        addr, data = result
        assert addr == 0x82000FF0
        assert data == b"\x01\x02\x03\x04"

    def test_non_data_line(self):
        assert parse_md_line("hisilicon #") is None
        assert parse_md_line("") is None
        assert parse_md_line("SF: 3145728 bytes @ 0x50000 Read: OK") is None

    def test_uboot_prompt_not_matched(self):
        assert parse_md_line("OpenIPC # ") is None

    def test_zero_data(self):
        line = "82000000: 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00    ................"
        result = parse_md_line(line)
        assert result is not None
        assert result[1] == b"\x00" * 16


class TestParseMdOutput:
    def test_multiline(self):
        text = (
            "82000000: ff ff ff ff ff ff ff ff ff ff ff ff ff ff ff ff    ................\n"
            "82000010: 48 69 53 69 6c 69 63 6f 6e 00 00 00 00 00 00 00    HiSilico........\n"
            "hisilicon # \n"
        )
        data = parse_md_output(text)
        assert len(data) == 32
        assert data[:16] == b"\xff" * 16
        assert data[16:24] == b"HiSilico"

    def test_with_command_echo(self):
        """md.b output typically starts with the command echo."""
        text = (
            "md.b 0x82000000 0x20\n"
            "82000000: 01 02 03 04 05 06 07 08 09 0a 0b 0c 0d 0e 0f 10    ................\n"
            "82000010: 11 12 13 14 15 16 17 18 19 1a 1b 1c 1d 1e 1f 20    ............... \n"
            "hisilicon # \n"
        )
        data = parse_md_output(text)
        assert len(data) == 32
        assert data[0] == 0x01
        assert data[31] == 0x20

    def test_empty_output(self):
        assert parse_md_output("") == b""
        assert parse_md_output("hisilicon #\n") == b""

    def test_gap_in_addresses(self):
        """If there's a gap, it should be filled with the data we have."""
        text = (
            "82000000: aa bb cc dd 00 00 00 00 00 00 00 00 00 00 00 00    ................\n"
            "82000020: ee ff 00 00 00 00 00 00 00 00 00 00 00 00 00 00    ................\n"
        )
        data = parse_md_output(text)
        # Gap from 0x10 to 0x1f should be zeros
        assert len(data) == 0x30
        assert data[0] == 0xAA
        assert data[0x10:0x20] == b"\x00" * 16  # Gap filled with zeros
        assert data[0x20] == 0xEE

    def test_real_flash_header(self):
        """Test with realistic U-Boot flash content."""
        text = (
            "82000000: d1 00 00 10 00 00 00 00 00 00 00 00 00 00 00 00    ................\n"
            "82000010: 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00    ................\n"
            "82000020: 55 2d 42 6f 6f 74 00 00 00 00 00 00 00 00 00 00    U-Boot..........\n"
        )
        data = parse_md_output(text)
        assert len(data) == 48
        assert data[0] == 0xD1
        assert data[0x20:0x26] == b"U-Boot"


class TestDetectFlashFromText:
    """Regression: defib_hi3516ev300_20260330_165630.log — size not detected."""

    def test_openipc_boot_log(self):
        """Real boot output: 'Chip:16MB' and 'SPI Nor total size: 16MB'."""
        boot_log = (
            "hifmc_spi_nor_probe(1892): Block:64KB "
            "hifmc_spi_nor_probe(1893): Chip:16MB "
            "hifmc_spi_nor_probe(1894): Name:\"W25Q128(B/F)V\"\n"
            "hifmc100_spi_nor_probe(147): SPI Nor total size: 16MB\n"
        )
        assert detect_flash_from_text(boot_log) == 0x1000000  # 16MB

    def test_xm_boot_log(self):
        """XM U-Boot: 'Flash Name: XM_W25Q128FV, 0x1000000'."""
        boot_log = "Flash Name: XM_W25Q128FV, W25Q128JV{0xEF4018), 0x1000000.\n"
        assert detect_flash_from_text(boot_log) == 0x1000000

    def test_8mb_flash(self):
        assert detect_flash_from_text("Chip:8MB Name:W25Q64") == 0x800000

    def test_32mb_flash(self):
        assert detect_flash_from_text("total size: 32MB") == 0x2000000

    def test_no_flash_info(self):
        assert detect_flash_from_text("U-Boot starting...\nReady\n") is None

    def test_empty(self):
        assert detect_flash_from_text("") is None

    def test_sf_probe_response(self):
        """sf probe 0 minimal response with size."""
        resp = "SF: Detected W25Q128 with page size 256, total 16MB\n"
        assert detect_flash_from_text(resp) == 0x1000000

    def test_128mb_ram_not_matched_as_8mb(self):
        """Regression: 'RAM size: 128MB' must NOT match as 8MB flash.

        The substring '8mb' appears in '128mb'. The old code used
        plain 'in' check which caused false detection.
        From: defib_hi3516ev300_20260330_170543.log
        """
        boot_log = (
            "Chip:16MB Name:\"W25Q128(B/F)V\"\n"
            "SPI Nor total size: 16MB\n"
            "RAM size: 128MB\n"
        )
        assert detect_flash_from_text(boot_log) == 0x1000000  # 16MB, not 8MB

    def test_ram_128mb_alone_no_match(self):
        """RAM size alone should not be detected as flash size."""
        assert detect_flash_from_text("RAM size: 128MB\n") is None


class TestGetRamStagingAddr:
    """Regression: md.b 0x82000000 caused data abort on hi3516ev300.

    The RAM base is 0x40000000 on ev200/ev300 chips, not 0x80000000.
    Using 0x82000000 crashes the CPU.
    """

    def test_hi3516ev300_ram_at_0x40(self):
        addr = get_ram_staging_addr("hi3516ev300")
        assert addr >= 0x40000000
        assert addr < 0x50000000

    def test_hi3516cv300_ram_at_0x80(self):
        addr = get_ram_staging_addr("hi3516cv300")
        assert addr >= 0x80000000
        assert addr < 0x90000000

    def test_gk7205v200_ram_at_0x40(self):
        addr = get_ram_staging_addr("gk7205v200")
        assert addr >= 0x40000000
        assert addr < 0x50000000

    def test_hi3518ev200_ram_at_0x80(self):
        addr = get_ram_staging_addr("hi3518ev200")
        assert addr >= 0x80000000
        assert addr < 0x90000000

    def test_hi3518ev100_ram_at_0x80_without_prefix_fallback(self):
        assert get_ram_staging_addr("hi3518ev100") == 0x82000000
        assert get_ram_staging_addr("hi3518ev100:hiwatch-ds-i203") == 0x82000000

    def test_hi3516cv610_ram_at_0x40(self):
        addr = get_ram_staging_addr("hi3516cv610")
        assert addr >= 0x40000000
        assert addr < 0x50000000


class TestCrc32Detection:
    """Test CRC32 command detection and parsing."""

    @pytest.mark.asyncio
    async def test_an_unclear_crc32_probe_stops_the_dump(self):
        """firmware#3101: a garbled answer is not "no crc32". Carrying on
        unverified on a line that loses bytes would keep a corrupt image."""
        from defib.flashdump import _detect_crc32

        transport = MockTransport({"crc32": "OpenIPC # \n"})
        with pytest.raises(RuntimeError, match="no clear answer"):
            await _detect_crc32(transport)
        assert sum(b.startswith(b"crc32") for b in transport._tx_log) == 3

    @pytest.mark.asyncio
    async def test_a_lost_crc32_probe_answer_is_asked_again(self):
        from defib.flashdump import _detect_crc32

        class LosesFirstAnswer(MockTransport):
            lost = False

            async def handle(self, data: bytes) -> None:
                if data.startswith(b"crc32") and not self.lost:
                    self.lost = True
                    self._rx.extend(b"CRC3\xff\xfe")
                    return
                await super().handle(data)

        transport = LosesFirstAnswer(
            {"crc32": "CRC32 for 00000000 ... ffffffff ==> 00000000\nOpenIPC # "}
        )
        assert await _detect_crc32(transport) is True

    @pytest.mark.asyncio
    async def test_unknown_crc32_still_means_an_unverified_dump(self):
        from defib.flashdump import _detect_crc32

        transport = MockTransport({"crc32": "Unknown command 'crc32' - try 'help'\nOpenIPC # "})
        assert await _detect_crc32(transport) is False


    def test_parse_crc32_response(self):
        """U-Boot crc32 output: '... ==> abcd1234'."""
        import re
        resp = "CRC32 for 42000000 ... 42000fff ==> 1a2b3c4d\nOpenIPC # "
        m = re.search(r"==>\s*([0-9a-fA-F]{8})", resp)
        assert m is not None
        assert int(m.group(1), 16) == 0x1A2B3C4D

    def test_parse_crc32_no_match(self):
        """Unknown command response has no ==> pattern."""
        import re
        resp = "Unknown command 'crc32'\nOpenIPC # "
        m = re.search(r"==>\s*([0-9a-fA-F]{8})", resp)
        assert m is None

    def test_detect_unknown_command(self):
        """'Unknown command' in response means crc32 not available."""
        resp = "Unknown command 'crc32' - try 'help'\nOpenIPC # "
        assert "unknown command" in resp.lower()


# ---------------------------------------------------------------------------
# Mock transport for dump_flash integration tests
# ---------------------------------------------------------------------------

class MockTransport:
    """Fake transport that simulates U-Boot responses."""

    def __init__(self, responses: dict[str, str] | None = None):
        self._responses = responses or {}
        self._default = "OpenIPC # \n"
        self._rx = bytearray()
        self._tx_log: list[bytes] = []
        self._line = bytearray()

    async def write(self, data: bytes) -> None:
        """U-Boot's line editor: echo each key, run the line on Enter."""
        for b in data:
            if b == 0x03:
                self._line.clear()
                self._rx.extend(b"<INTERRUPT>\nOpenIPC # ")
            elif b in (0x0D, 0x0A):
                line = bytes(self._line) + b"\r"
                self._line.clear()
                self._rx.extend(b"\r\n")
                self._tx_log.append(line)
                await self.handle(line)
            else:
                self._line.append(b)
                self._rx.append(b)

    async def handle(self, data: bytes) -> None:
        cmd = data.decode("ascii", errors="replace").strip()
        # Match command prefix
        for prefix, response in self._responses.items():
            if cmd.startswith(prefix):
                self._rx.extend(response.encode())
                return
        self._rx.extend(self._default.encode())

    async def read(self, size: int, timeout: float | None = None) -> bytes:
        if not self._rx:
            await asyncio.sleep(0.01)
            if not self._rx:
                return b""
        n = min(size, len(self._rx))
        data = bytes(self._rx[:n])
        del self._rx[:n]
        return data

    async def bytes_waiting(self) -> int:
        return len(self._rx)

    async def close(self) -> None:
        pass

    async def flush_input(self) -> None:
        self._rx.clear()

    async def flush_output(self) -> None:
        pass


class TestDumpFlashSanityCheck:
    """Test the sanity check that detects garbage after sf read."""

    @pytest.mark.asyncio
    async def test_sanity_check_catches_all_0x55(self):
        """If first 16 bytes are all 0x55, dump should fail early."""
        from defib.flashdump import dump_flash

        # Simulate: sf probe OK, sf read OK, but md.b returns all 0x55
        hex_55 = " ".join(["55"] * 16)
        responses = {
            "sf probe": "SF: Detected W25Q128\nOpenIPC # \n",
            "sf read": "SF: 4096 bytes @ 0x0 Read: OK\nOpenIPC # \n",
            "md.b 0x42000000 10": f"42000000: {hex_55}    UUUUUUUUUUUUUUUU\nOpenIPC # \n",
        }
        transport = MockTransport(responses)

        with pytest.raises(RuntimeError, match="sanity check failed.*0x55"):
            await dump_flash(
                transport, os.path.join(tempfile.gettempdir(), "test_sanity.bin"),
                flash_size=4096, ram_addr=0x42000000,
            )

    @pytest.mark.asyncio
    async def test_sanity_check_catches_all_0xff(self):
        """All 0xFF = erased flash or uninitialized RAM."""
        from defib.flashdump import dump_flash

        hex_ff = " ".join(["ff"] * 16)
        responses = {
            "sf probe": "OpenIPC # \n",
            "sf read": "SF: 4096 bytes @ 0x0 Read: OK\nOpenIPC # \n",
            "md.b 0x42000000 10": f"42000000: {hex_ff}    ................\nOpenIPC # \n",
        }
        transport = MockTransport(responses)

        with pytest.raises(RuntimeError, match="sanity check failed.*0xff"):
            await dump_flash(
                transport, os.path.join(tempfile.gettempdir(), "test_sanity.bin"),
                flash_size=4096, ram_addr=0x42000000,
            )

    @pytest.mark.asyncio
    async def test_sanity_check_passes_valid_data(self):
        """Valid flash header passes sanity check."""
        from defib.flashdump import dump_flash
        import os

        # ARM vector table start
        valid_hex = "15 05 00 ea fe ff ff ea fe ff ff ea fe ff ff ea"
        responses = {
            "sf probe": "OpenIPC # \n",
            "sf read": "SF: 16 bytes @ 0x0 Read: OK\nOpenIPC # \n",
            "md.b 0x42000000 10": f"42000000: {valid_hex}    ................\nOpenIPC # \n",
            "crc32": "Unknown command\nOpenIPC # \n",
            "md.b 0x42000000 0x10": f"42000000: {valid_hex}    ................\nOpenIPC # \n",
        }
        transport = MockTransport(responses)
        outpath = os.path.join(tempfile.gettempdir(), "test_sanity_ok.bin")

        try:
            await dump_flash(
                transport, outpath,
                flash_size=16, ram_addr=0x42000000,
            )
            assert os.path.exists(outpath)
            data = open(outpath, "rb").read()
            assert len(data) == 16
        finally:
            if os.path.exists(outpath):
                os.unlink(outpath)


class TestDumpFlashSfProbe:
    """Test that sf probe always runs before sf read."""

    @pytest.mark.asyncio
    async def test_sf_probe_error_raises(self):
        """If sf probe fails, dump should raise RuntimeError."""
        from defib.flashdump import dump_flash

        responses = {
            "sf probe": "Error: SPI flash probe failed\nOpenIPC # \n",
        }
        transport = MockTransport(responses)

        with pytest.raises(RuntimeError, match="sf probe failed"):
            await dump_flash(
                transport, os.path.join(tempfile.gettempdir(), "test_probe.bin"),
                flash_size=4096, ram_addr=0x42000000,
            )

    @pytest.mark.asyncio
    async def test_sf_read_no_ok_raises(self):
        """If sf read doesn't return 'Read: OK', should raise."""
        from defib.flashdump import dump_flash

        responses = {
            "sf probe": "OpenIPC # \n",
            "sf read": "device 0 offset 0x0, size 0x1000\nOpenIPC # \n",  # No "Read: OK"
        }
        transport = MockTransport(responses)

        with pytest.raises(RuntimeError, match="sf read failed"):
            await dump_flash(
                transport, os.path.join(tempfile.gettempdir(), "test_sfread.bin"),
                flash_size=4096, ram_addr=0x42000000,
            )


class TestSfReadOk:
    """Old U-Boot 2010.06 says nothing on a successful sf read."""

    def test_mainline_ok(self):
        from defib.flashdump import sf_read_ok
        assert sf_read_ok("sf read 0x82000000 0x0 0x1000000\r\n"
                          "SF: 16777216 bytes @ 0x0 Read: OK\r\nOpenIPC # ")

    def test_silent_2010_06_ok(self):
        from defib.flashdump import sf_read_ok
        assert sf_read_ok("sf read 0x82000000 0x0 0x1000000\r\nOpenIPC # ")

    def test_failures(self):
        from defib.flashdump import sf_read_ok
        for resp in (
            "sf read 0x82000000 0x0 0x1000000\r\nSF: Read: ERROR\r\nOpenIPC # ",
            "sf read 0x82000000 0x0 0x1000000\r\nUsage:\r\nsf - SPI flash\r\nOpenIPC # ",
            "device 0 offset 0x0, size 0x1000\nOpenIPC # \n",
            "sf read 0x82000000 0x0 0x1000000\r\n",
            "",
        ):
            assert not sf_read_ok(resp), resp


class RamDevice(MockTransport):
    """U-Boot with a RAM image: answers crc32 and md.b from ``ram``.

    ``flaky`` is a set of offsets whose first md.b answer is corrupted.
    """

    def __init__(self, base: int, ram: bytes, flaky: set[int] | None = None):
        super().__init__()
        self.base, self.ram, self.flaky = base, ram, set(flaky or ())

    async def handle(self, data: bytes) -> None:
        import zlib
        parts = data.decode().split()
        if parts[:1] == ["crc32"]:
            a, n = int(parts[1], 16) - self.base, int(parts[2], 16)
            crc = zlib.crc32(self.ram[a:a + n])
            self._rx.extend(f"CRC32 for {parts[1]} ==> {crc:08x}\nOpenIPC # ".encode())
        elif parts[:1] == ["md.b"]:
            a, n = int(parts[1], 16) - self.base, int(parts[2], 16)
            chunk = bytearray(self.ram[a:a + n])
            if a in self.flaky:
                self.flaky.discard(a)
                chunk[0] ^= 0xFF
            lines = [
                f"{self.base + a + i:08x}: " + " ".join(f"{b:02x}" for b in chunk[i:i + 16])
                for i in range(0, n, 16)
            ]
            self._rx.extend(("\n".join(lines) + "\nOpenIPC # ").encode())
        else:
            self._rx.extend(b"OpenIPC # ")


class TestVerifyAndRepair:
    """The whole-image check after a dump, which also covers resumed runs."""

    BASE = 0x82000000

    def _setup(self, tmp_path, ram: bytes, file: bytes):
        path = tmp_path / "dump.bin"
        path.write_bytes(file)
        return str(path)

    @pytest.mark.asyncio
    async def test_match_reads_nothing(self, tmp_path):
        from defib.flashdump import verify_and_repair
        ram = os.urandom(0x4000)
        path = self._setup(tmp_path, ram, ram)
        dev = RamDevice(self.BASE, ram)
        assert await verify_and_repair(dev, path, self.BASE, len(ram), block=0x2000) == 0
        assert not any(b.startswith(b"md.b") for b in dev._tx_log)

    @pytest.mark.asyncio
    async def test_rereads_only_the_bad_chunks(self, tmp_path):
        from defib.flashdump import verify_and_repair
        ram = os.urandom(0x4000)
        bad = bytearray(ram)
        bad[0x1000:0x2000] = bytes(0x1000)  # a run that wrote zeros
        bad[0x3abc] ^= 1                    # one flipped byte
        path = self._setup(tmp_path, ram, bytes(bad))
        dev = RamDevice(self.BASE, ram, flaky={0x3000})
        assert await verify_and_repair(dev, path, self.BASE, len(ram), block=0x2000) == 2
        assert open(path, "rb").read() == ram
        reads = [b for b in dev._tx_log if b.startswith(b"md.b")]
        assert len(reads) == 3  # 0x1000 once, 0x3000 twice (first answer corrupt)

    @pytest.mark.asyncio
    async def test_unreadable_chunk_raises(self, tmp_path):
        from defib.flashdump import verify_and_repair
        ram = os.urandom(0x2000)
        bad = bytearray(ram)
        bad[0] ^= 1
        path = self._setup(tmp_path, ram, bytes(bad))

        class Broken(RamDevice):
            async def handle(self, data: bytes) -> None:
                if data.startswith(b"md.b"):
                    self._rx.extend(b"OpenIPC # ")
                else:
                    await super().handle(data)

        with pytest.raises(RuntimeError, match="0x0"):
            await verify_and_repair(Broken(self.BASE, ram), path, self.BASE, len(ram))


class TestVerifyAndRepairFailures:
    BASE = 0x82000000

    @pytest.mark.asyncio
    async def test_later_failure_keeps_earlier_repairs(self, tmp_path):
        from defib.flashdump import verify_and_repair
        ram = os.urandom(0x4000)
        bad = bytearray(ram)
        bad[0x10] ^= 1
        bad[0x3010] ^= 1
        path = tmp_path / "dump.bin"
        path.write_bytes(bytes(bad))

        class LastChunkUnreadable(RamDevice):
            async def handle(self, data: bytes) -> None:
                if data.startswith(b"md.b 0x82003000"):
                    self._rx.extend(b"OpenIPC # ")
                else:
                    await super().handle(data)

        with pytest.raises(RuntimeError, match="0x3000"):
            await verify_and_repair(
                LastChunkUnreadable(self.BASE, ram), str(path), self.BASE, len(ram),
                block=0x2000,
            )
        assert path.read_bytes()[:0x1000] == ram[:0x1000]

    @pytest.mark.asyncio
    async def test_no_crc_answer_is_unverified_not_bad(self, tmp_path):
        from defib.flashdump import verify_and_repair
        ram = os.urandom(0x2000)
        path = tmp_path / "dump.bin"
        path.write_bytes(ram)

        class Mute(RamDevice):
            async def handle(self, data: bytes) -> None:
                if data.startswith(b"crc32"):
                    self._rx.extend(b"OpenIPC # ")
                else:
                    await super().handle(data)

        dev = Mute(self.BASE, ram)
        with pytest.raises(RuntimeError, match="could not be verified"):
            await verify_and_repair(dev, str(path), self.BASE, len(ram))
        assert not any(b.startswith(b"md.b") for b in dev._tx_log)

    @pytest.mark.asyncio
    async def test_complete_file_is_verified_not_dumped_again(self, tmp_path):
        from defib.flashdump import dump_flash
        ram = bytes([0xEA, 0x00, 0x04, 0x17]) * 4 + os.urandom(0x4000 - 16)
        bad = bytearray(ram)
        bad[0x2345] ^= 1
        path = tmp_path / "dump.bin"
        path.write_bytes(bytes(bad))
        dev = RamDevice(self.BASE, ram)
        n = await dump_flash(dev, str(path), flash_size=len(ram), ram_addr=self.BASE)
        assert n == len(ram)
        assert path.read_bytes() == ram
        chunk_reads = [b for b in dev._tx_log if b.startswith(b"md.b") and b"0x1000" in b]
        assert len(chunk_reads) == 1


class TestDumpFlashResume:
    """Test resume from partial file."""

    @pytest.mark.asyncio
    async def test_resume_skips_completed_blocks(self):
        """If output file exists with 8KB, should resume from 8KB."""
        from defib.flashdump import dump_flash
        import os

        outpath = os.path.join(tempfile.gettempdir(), "test_resume.bin")
        # Create partial file with 8KB of data
        with open(outpath, "wb") as f:
            f.write(b"\xAA" * 8192)

        valid_hex = "15 05 00 ea fe ff ff ea fe ff ff ea fe ff ff ea"
        block_hex = " ".join(["bb"] * 16)
        responses = {
            "sf probe": "OpenIPC # \n",
            "sf read": "SF: 12288 bytes @ 0x0 Read: OK\nOpenIPC # \n",
            "md.b 0x42000000 10": f"42000000: {valid_hex}    ................\nOpenIPC # \n",
            "crc32": "Unknown command\nOpenIPC # \n",
            # Block at 0x2000 (8KB offset): all 256 rows of the window
            "md.b 0x42002000": "".join(
                f"{0x42002000 + i:08x}: {block_hex}    ................\n"
                for i in range(0, 0x1000, 16)
            ) + "OpenIPC # \n",
        }
        transport = MockTransport(responses)

        logs: list[str] = []
        try:
            await dump_flash(
                transport, outpath,
                flash_size=12288, ram_addr=0x42000000,
                on_log=logs.append,
            )
            assert any("Resuming" in msg for msg in logs)
            with open(outpath, "rb") as f:
                assert f.read() == b"\xAA" * 8192 + b"\xBB" * 4096
        finally:
            if os.path.exists(outpath):
                os.unlink(outpath)


class TestDumpFlashRamDetection:
    """Regression: with no chip, dump-flash staged at 0x82000000 regardless of
    the board. On a gk7201v200 (DRAM at 0x40000000) that sf read wedged U-Boot.
    """

    VALID_HEX = "15 05 00 ea fe ff ff ea fe ff ff ea fe ff ff ea"

    def _responses(self, extra: dict[str, str]) -> dict[str, str]:
        responses = {
            "sf probe": "# \n",
            "sf read": "SF: 16 bytes @ 0x0 Read: OK\n# \n",
            "md.b 0x42000000 10": f"42000000: {self.VALID_HEX}    ................\n# \n",
            "crc32": "Unknown command\n# \n",
            "md.b 0x42000000 0x10": f"42000000: {self.VALID_HEX}    ................\n# \n",
        }
        responses.update(extra)
        return responses

    async def _dump(self, transport: "MockTransport", **kwargs: object) -> None:
        from defib.flashdump import dump_flash

        outpath = os.path.join(tempfile.gettempdir(), "test_ram_detect.bin")
        try:
            await dump_flash(transport, outpath, flash_size=16, **kwargs)  # type: ignore[arg-type]
        finally:
            if os.path.exists(outpath):
                os.unlink(outpath)

    @staticmethod
    def _sent(transport: "MockTransport") -> list[str]:
        return [d.decode("ascii", errors="replace").strip() for d in transport._tx_log]

    @pytest.mark.asyncio
    async def test_bdinfo_dram_start_picks_staging(self):
        transport = MockTransport(self._responses({
            "bdinfo": (
                "arch_number = 0x00000000\n"
                "DRAM bank   = 0x00000000\n"
                "-> start    = 0x40000000\n"
                "-> size     = 0x04000000\n"
                "# \n"
            ),
        }))
        await self._dump(transport)
        assert "sf read 0x42000000 0x0 0x10" in self._sent(transport)

    @pytest.mark.asyncio
    async def test_xm_uboot_without_bdinfo_uses_env_soc(self):
        # XM U-Boot 2020.01 (xm72010200) on gk7201v200: no bdinfo, soc= in env.
        transport = MockTransport(self._responses({
            "bdinfo": "Unknown command 'bdinfo' - try 'help'\n# \n",
            "printenv soc": "soc=gk7201v200\n# \n",
        }))
        await self._dump(transport)
        sent = self._sent(transport)
        assert "sf read 0x42000000 0x0 0x10" in sent
        assert not any(cmd.startswith("sf read 0x82") for cmd in sent)

    @pytest.mark.asyncio
    async def test_unknown_board_refuses_instead_of_guessing(self):
        transport = MockTransport(self._responses({
            "bdinfo": "Unknown command 'bdinfo' - try 'help'\n# \n",
            "printenv soc": "## Error: \"soc\" not defined\n# \n",
        }))
        with pytest.raises(RuntimeError, match="-c"):
            await self._dump(transport)
        assert not any(cmd.startswith("sf read") for cmd in self._sent(transport))

    @pytest.mark.asyncio
    async def test_unrecognised_env_soc_refuses(self):
        # A soc= the profiles do not know must not fall into the prefix guess.
        transport = MockTransport(self._responses({
            "bdinfo": "Unknown command 'bdinfo' - try 'help'\n# \n",
            "printenv soc": "soc=hi3516zz900\n# \n",
        }))
        with pytest.raises(RuntimeError, match="-c"):
            await self._dump(transport)

    @pytest.mark.asyncio
    async def test_mistyped_chip_falls_back_to_uboot(self):
        transport = MockTransport(self._responses({
            "bdinfo": "Unknown command 'bdinfo' - try 'help'\n# \n",
            "printenv soc": "soc=gk7201v200\n# \n",
        }))
        await self._dump(transport, chip="gk7201v201")
        sent = self._sent(transport)
        assert "sf read 0x42000000 0x0 0x10" in sent
        assert not any(cmd.startswith("sf read 0x82") for cmd in sent)

    @pytest.mark.asyncio
    async def test_mistyped_chip_on_unknown_board_refuses(self):
        transport = MockTransport(self._responses({
            "bdinfo": "Unknown command 'bdinfo' - try 'help'\n# \n",
            "printenv soc": "## Error: \"soc\" not defined\n# \n",
        }))
        with pytest.raises(RuntimeError, match="-c"):
            await self._dump(transport, chip="gk7201v201")
        assert not any(cmd.startswith("sf read") for cmd in self._sent(transport))

    @pytest.mark.asyncio
    async def test_chip_skips_detection(self):
        transport = MockTransport(self._responses({}))
        await self._dump(transport, chip="gk7201v200")
        sent = self._sent(transport)
        assert "sf read 0x42000000 0x0 0x10" in sent
        assert "bdinfo" not in sent


def test_cli_dump_flash_passes_chip_to_uart_dump(monkeypatch):
    from typer.testing import CliRunner

    import defib.flashdump
    import defib.transport.serial_platform
    from defib.cli.app import app

    seen: dict[str, object] = {}

    async def fake_create_transport(port: str) -> MockTransport:
        return MockTransport()

    async def fake_dump_flash(transport: object, output_path: str, **kwargs: object) -> int:
        seen.update(kwargs)
        return 0

    monkeypatch.setattr(defib.transport.serial_platform, "create_transport", fake_create_transport)
    monkeypatch.setattr(defib.flashdump, "dump_flash", fake_dump_flash)

    result = CliRunner().invoke(app, [
        "dump-flash", "-p", "/dev/null", "-c", "gk7201v200", "--size", "8MB",
        "-o", os.path.join(tempfile.gettempdir(), "test_cli_chip.bin"),
    ])
    assert result.exit_code == 0, result.output
    assert seen["chip"] == "gk7201v200"


class TestDumpOnACorruptingLine:
    """firmware#3101: a link that flips the odd bit, both ways."""

    BASE = 0x82000000
    RAM = bytes([0xEA, 0x00, 0x04, 0x17]) * 4 + os.urandom(0x3000 - 16)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("skip", [0, 1, 3])  # the sanity check, windows 0 and 2
    async def test_a_mistyped_md_b_is_never_run(self, tmp_path, skip):
        """A digit flipped on the way in would read another address; one
        U-Boot may not touch aborts and resets the board."""
        from defib.flashdump import dump_flash

        class Typo(RamDevice):
            flipped = False
            seen = 0

            async def write(self, data: bytes) -> None:
                for b in data:
                    if (not self.flipped and bytes(self._line) == b"md.b 0x"
                            and b == ord("8")):
                        if self.seen == skip:
                            b, self.flipped = ord("0"), True
                        self.seen += 1
                    await super().write(bytes((b,)))

        dev = Typo(self.BASE, self.RAM)
        path = tmp_path / "dump.bin"
        await dump_flash(dev, str(path), flash_size=len(self.RAM), ram_addr=self.BASE)
        assert dev.flipped
        for line in dev._tx_log:
            if line.startswith(b"md.b"):
                assert int(line.split()[1], 16) >= self.BASE, line
        assert path.read_bytes() == self.RAM

    @pytest.mark.asyncio
    async def test_a_chunk_crc32_never_confirms_is_not_kept(self, tmp_path):
        from defib.flashdump import dump_flash

        class NoCrcFor0x1000(RamDevice):
            async def handle(self, data: bytes) -> None:
                if data.startswith(b"crc32 0x82001000 "):
                    self._rx.extend(b"OpenIPC # ")
                else:
                    await super().handle(data)

        path = tmp_path / "dump.bin"
        with pytest.raises(RuntimeError, match="0x1000 never matched"):
            await dump_flash(
                NoCrcFor0x1000(self.BASE, self.RAM), str(path),
                flash_size=len(self.RAM), ram_addr=self.BASE,
            )
        assert path.read_bytes() == self.RAM[:0x1000]


class TestVerifyAndRepairOnACorruptingLine:
    BASE = 0x82000000

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cmd", [b"crc32", b"md.b"])
    async def test_a_command_whose_echo_fails_once_is_retried(self, tmp_path, cmd):
        from defib.flashdump import verify_and_repair

        ram = os.urandom(0x2000)
        bad = bytearray(ram)
        bad[0x1010] ^= 1
        path = tmp_path / "dump.bin"
        path.write_bytes(bytes(bad))

        class GarblesOnce(RamDevice):
            """Echoes the first ``cmd`` wrong on every one of the echo
            writer's attempts, so the writer itself gives up once."""
            attempts = 0

            @property
            def done(self) -> bool:
                return self.attempts > 8

            async def write(self, data: bytes) -> None:
                for b in data:
                    if not self._line and b == cmd[0]:
                        self.attempts += 1
                    if (not self.done and bytes(self._line + bytes((b,))).startswith(cmd[:1])
                            and b not in (3, 13)):
                        self._line.append(b)
                        self._rx.append(ord("?"))  # typed in, echoed wrong
                        continue
                    await super().write(bytes((b,)))

        dev = GarblesOnce(self.BASE, ram)
        fixed = await verify_and_repair(dev, str(path), self.BASE, len(ram))
        assert dev.done
        assert fixed == 1
        assert path.read_bytes() == ram
