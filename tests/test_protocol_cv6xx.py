"""Tests for the CV6xx boot protocol."""

import struct

import pytest

from defib.protocol.crc import ACK_BYTE, append_crc
from defib.protocol.frames import CV6XX_GSL_MAGIC, CV6XX_DDR_PARAMS_MAGIC, CV6XX_UBOOT_MAGIC
from defib.protocol.hisilicon_cv6xx import (
    CV6XX_SOCS,
    GSL_LOAD_ADDR,
    HiSiliconCV6xx,
    SVB_TYPE_REG,
    build_ddr_table,
    parse_cv6xx_boot,
    table_svb_type,
)
from defib.protocol.base import ProtocolError
from defib.recovery.events import Stage
from defib.transport.mock import MockTransport


class TestCV6xxMatches:
    def test_matches_cv6xx_chips(self):
        for soc in CV6XX_SOCS:
            assert HiSiliconCV6xx.matches(soc)

    def test_no_match_standard(self):
        assert not HiSiliconCV6xx.matches("hi3516cv300")

    def test_no_match_v500(self):
        assert not HiSiliconCV6xx.matches("gk7205v500")


def _build_cv6xx_firmware(
    gsl_header_offset: int = 0x800,
    gsl_structure_length: int = 0x400,
    gsl_len: int = 0x1000,
    ree_key_length: int = 0x400,
    params_structure_length: int = 0x400,
    params_area_offset: int = 0,
    table_count: int = 2,
    table_size: int = 0x400,
    uboot_structure_length: int = 0x400,
    uboot_len: int = 0x2000,
) -> bytes:
    """Build a synthetic CV6xx composite boot file for testing."""
    gsl_end = gsl_header_offset + gsl_structure_length + gsl_len
    params_start = gsl_end + ree_key_length
    first_table_offset = params_start + params_structure_length + params_area_offset
    uboot_offset = first_table_offset + table_count * table_size
    image_end = uboot_offset + uboot_structure_length + uboot_len
    data = bytearray(image_end)

    struct.pack_into(
        "<4I",
        data,
        gsl_header_offset,
        CV6XX_GSL_MAGIC,
        0x100,
        gsl_structure_length,
        0x40,
    )
    struct.pack_into("<I", data, gsl_header_offset + 36, gsl_len)

    struct.pack_into(
        "<4I",
        data,
        params_start,
        CV6XX_DDR_PARAMS_MAGIC,
        0x100,
        params_structure_length,
        0x40,
    )
    struct.pack_into("<3I", data, params_start + 32, params_area_offset, table_size, table_count)
    for i in range(8):
        data[params_start + 300 + i] = i if i < table_count else 0xFF
    for i in range(table_count):
        table_offset = first_table_offset + i * table_size
        data[table_offset:table_offset + table_size] = bytes([i + 1]) * table_size

    struct.pack_into(
        "<4I",
        data,
        uboot_offset,
        CV6XX_UBOOT_MAGIC,
        0x100,
        uboot_structure_length,
        0x40,
    )
    struct.pack_into("<I", data, uboot_offset + 36, uboot_len)

    return bytes(data)


class TestParseCv6xxBoot:
    @pytest.mark.parametrize(
        ("gsl_header_offset", "layout"),
        [
            (0x800, {}),
            (0x1200, {
                "gsl_structure_length": 0x200,
                "ree_key_length": 0x100,
                "params_structure_length": 0x200,
                "params_area_offset": 0x100,
                "uboot_structure_length": 0x200,
            }),
        ],
        ids=["0x800", "0x1200"],
    )
    def test_parse_valid_firmware(self, gsl_header_offset, layout):
        firmware = _build_cv6xx_firmware(
            gsl_header_offset=gsl_header_offset,
            **layout,
        )
        parts = parse_cv6xx_boot(firmware)

        assert len(parts.gsl_data) == gsl_header_offset + layout.get(
            "gsl_structure_length", 0x400,
        ) + 0x1000
        assert parts.table_count == 2
        assert parts.table_size == 0x400
        assert len(parts.uboot_data) == layout.get("uboot_structure_length", 0x400) + 0x2000

    def test_invalid_gsl_magic(self):
        firmware = bytearray(_build_cv6xx_firmware())
        struct.pack_into("<I", firmware, 0x800, 0xDEADBEEF)

        with pytest.raises(ProtocolError, match="No structurally valid"):
            parse_cv6xx_boot(firmware)

    def test_ignores_false_gsl_magic_before_valid_layout(self):
        firmware = bytearray(_build_cv6xx_firmware(gsl_header_offset=0x1200))
        struct.pack_into("<4I", firmware, 0x800, CV6XX_GSL_MAGIC, 0x100, 0x200, 0x40)
        struct.pack_into("<I", firmware, 0x800 + 36, 0x200)

        parts = parse_cv6xx_boot(firmware)

        assert parts.gsl_size == 0x1200 + 0x400 + 0x1000

    def test_rejects_false_magic_without_valid_layout(self):
        firmware = bytearray(0x4000)
        struct.pack_into("<4I", firmware, 0x800, CV6XX_GSL_MAGIC, 0x100, 0x200, 0x40)
        struct.pack_into("<I", firmware, 0x800 + 36, 0x200)

        with pytest.raises(ProtocolError, match="No structurally valid"):
            parse_cv6xx_boot(firmware)

    def test_rejects_truncated_ddr_tables(self):
        firmware = bytearray(_build_cv6xx_firmware())
        params_offset = firmware.find(struct.pack("<I", CV6XX_DDR_PARAMS_MAGIC))
        struct.pack_into("<I", firmware, params_offset + 36, len(firmware))

        with pytest.raises(ProtocolError, match="No structurally valid"):
            parse_cv6xx_boot(firmware)

    def test_build_ddr_table(self):
        firmware = _build_cv6xx_firmware(table_count=3, table_size=0x200)
        parts = parse_cv6xx_boot(firmware)
        ddr_table = build_ddr_table(parts, board_id=2)
        assert isinstance(ddr_table, bytes)
        assert len(ddr_table) == 0x800 + 0x200
        assert ddr_table[-0x200:] == b"\x03" * 0x200

    def test_build_ddr_table_for_0x1200_layout(self):
        firmware = _build_cv6xx_firmware(
            gsl_header_offset=0x1200,
            gsl_structure_length=0x200,
            ree_key_length=0x100,
            params_structure_length=0x200,
            params_area_offset=0x100,
            table_count=1,
            table_size=0x3000,
            uboot_structure_length=0x200,
        )
        parts = parse_cv6xx_boot(firmware)

        ddr_table = build_ddr_table(parts, board_id=7)

        assert len(ddr_table) == 0x400 + 0x3000
        assert ddr_table[-0x3000:] == b"\x01" * 0x3000


class TestCV6xxHandshake:
    @pytest.mark.parametrize("chip, interval, settle", [
        ("hi3519dv500:dmeb", 0.004, 0.030),
        ("hi3516dv500", 0.004, 0.030),
        ("hi3516cv610", 0.010, 0.500),
    ])
    async def test_rom_timing(self, monkeypatch, chip, interval, settle):
        transport = MockTransport()
        delays = []

        async def sleep(delay):
            delays.append(delay)
            if len(delays) == 1:
                transport.enqueue_rx(b"\xff" * 2048 + b"uar")
            elif len(delays) == 2:
                transport.enqueue_rx(b"t ddr\r\n")
            assert len(delays) <= 3

        monkeypatch.setattr("asyncio.sleep", sleep)
        protocol = HiSiliconCV6xx()
        protocol.set_target(chip)
        result = await protocol.handshake(transport)
        assert result.success
        assert delays == [interval, interval, settle]
        assert len(transport.tx_log) == 2

    @pytest.mark.parametrize("first, late", [
        (b"\r\nflash", b""),
        (b"uart ddr\r\nflash", b""),
        (b"uart ddr\r\nfl", b"ash"),
        (b"uart ddr", b"\r\nboot table board switch:0x00000007"),
    ])
    async def test_dv500_falls_back_to_flash(self, monkeypatch, first, late):
        transport = MockTransport()
        transport.enqueue_rx(first)

        async def sleep(delay):
            assert len(transport.tx_log) == 1
            if delay == 0.030:
                transport.enqueue_rx(late)

        monkeypatch.setattr("asyncio.sleep", sleep)
        protocol = HiSiliconCV6xx()
        protocol.set_target("hi3519dv500")
        result = await protocol.handshake(transport)
        assert not result.success
        assert "flash" in result.message

    async def test_dv500_ignores_flash_in_running_system_output(self, monkeypatch):
        transport = MockTransport()
        replies = iter([b"jffs2: flash scan done\r\n", b"uart ddr\r\n", b"flash driver ready\r\n"])

        async def sleep(delay):
            transport.enqueue_rx(next(replies))

        monkeypatch.setattr("asyncio.sleep", sleep)
        protocol = HiSiliconCV6xx()
        protocol.set_target("hi3519dv500")
        assert (await protocol.handshake(transport)).success
        assert len(transport.tx_log) == 2

    @pytest.mark.parametrize("bad", [
        b"\xce\x01\x00\x04" + bytes(6) + b"\xaa",  # bad CRC
        append_crc(b"\xce\x02\x00\x04" + bytes(4)) + b"\xaa",  # wrong type
        b"\xce" + bytes(10),  # missing ACK
    ])
    async def test_strict_board_id_resyncs_after_noise(self, bad):
        transport = MockTransport(flush_clears_buffer=False)
        valid = append_crc(b"\xce\x01\x00\x04" + struct.pack(">I", 7)) + b"\xaa"
        transport.enqueue_rx(bad + b"\xce" + valid + b"tail")
        protocol = HiSiliconCV6xx(require_uart_ddr=True)
        assert await protocol._get_board_id(transport) == 7
        assert await transport.read(4) == b"tail"

    async def test_uart_flash_is_a_valid_rom_mode(self):
        transport = MockTransport()
        transport.enqueue_rx(b"uart flash\r\n")
        protocol = HiSiliconCV6xx()
        protocol.set_target("hi3519dv500")
        assert (await protocol.handshake(transport)).success

    @pytest.mark.asyncio
    async def test_successful_handshake(self):
        transport = MockTransport()
        # Simulate device responding with "uart ddr" in the stream
        transport.enqueue_rx(b"\x00\x00uart ddr ready\r\n")

        protocol = HiSiliconCV6xx()
        result = await protocol.handshake(transport)

        assert result.success
        assert "handshake complete" in result.message.lower()


class TestCV6xxFirmwareTransfer:
    @pytest.mark.asyncio
    async def test_send_firmware(self):
        """Test CV6xx firmware transfer.

        The mock transport feeds bytes sequentially. The protocol flow is:
        1. GSL transfer (HEAD + DATA chunks + TAIL, each needs ACK)
        2. Board ID query (flush_input clears buffer, writes query, reads response)
        3. DDR table transfer (HEAD + DATA + TAIL with ACKs)
        4. DDR training (reads ASCII output)
        5. U-Boot transfer (HEAD + DATA + TAIL with ACKs)

        We use a ScriptedMockTransport that returns different data based on
        what was written, but for simplicity just ensure enough ACKs are
        available at each stage.
        """
        # Use flush_clears_buffer=False so flush_input() between stages
        # doesn't wipe the pre-loaded response buffer
        transport = MockTransport(flush_clears_buffer=False)
        firmware = _build_cv6xx_firmware()

        # Board ID response: CE + cpu_id + padding + board_id(4B) + padding + AA
        board_response = bytearray(11)
        board_response[0] = 0xCE
        board_response[1] = 0x01  # CPU ID
        struct.pack_into(">I", board_response, 4, 0)  # Board ID = 0
        board_response[10] = 0xAA

        # All data goes into one sequential buffer.
        # GSL: parse to see how many chunks
        parts = parse_cv6xx_boot(firmware)
        gsl_chunks = (len(parts.gsl_data) + 1023) // 1024
        gsl_acks = 1 + gsl_chunks + 1  # HEAD + DATA chunks + TAIL

        # Pre-load all responses. _get_board_id reads all available bytes
        # at once, so we need to ensure DDR/U-Boot ACKs survive that bulk read.
        # Solution: load all data into one big buffer. _get_board_id will
        # consume the board_response + some extra ACKs, so we pad generously.
        transport.enqueue_rx(ACK_BYTE * gsl_acks)

        # Board ID response
        transport.enqueue_rx(bytes(board_response))

        # After board_id query reads everything available, the DDR transfer
        # will need ACKs. Since board_id might consume extra, load plenty.
        transport.enqueue_rx(ACK_BYTE * 2000)

        # DDR training output (will be consumed during the 1.5s wait)
        transport.enqueue_rx(b"DDR training OK\r\n")

        # More ACKs for U-Boot transfer. The DDR training wait loop
        # also reads bytes_waiting() and may consume some ACKs, so pad generously.
        transport.enqueue_rx(ACK_BYTE * 5000)

        # Use a very short DDR training wait for fast tests
        protocol = HiSiliconCV6xx(ddr_training_wait=0.05)
        result = await protocol.send_firmware(transport, firmware)

        assert result.success
        assert Stage.GSL in result.stages_completed
        assert struct.unpack(">I", transport.tx_log[0][8:12])[0] == GSL_LOAD_ADDR


def _transport_through_ddr_table(spl_output: bytes, then_acks: int = 0) -> MockTransport:
    """A device that ACKs the GSL, answers the board-ID query, ACKs the DDR
    table, prints `spl_output` while it trains, and ACKs `then_acks` more
    frames after that. The padding is read away by the board-ID query and the
    training window, as in test_send_firmware."""
    transport = MockTransport(flush_clears_buffer=False)
    parts = parse_cv6xx_boot(_build_cv6xx_firmware())
    transport.enqueue_rx(ACK_BYTE * (1 + (len(parts.gsl_data) + 1023) // 1024 + 1))
    board_response = bytearray(11)
    board_response[0] = 0xCE
    board_response[1] = 0x01
    board_response[10] = 0xAA
    transport.enqueue_rx(bytes(board_response))
    transport.enqueue_rx(ACK_BYTE * 2000)
    transport.enqueue_rx(spl_output)
    if then_acks:
        transport.enqueue_rx(ACK_BYTE * then_acks)
    return transport


# What a CV6xx SPL printed on a CV608 over UART (#148): the header, then the
# size once the table trained.
SPL_TRAINED = (
    b"boot table version     :V0.1\r\n"
    b"boot table build time  :2026/03/01 17:22:29\r\n"
    b"boot table file name   :Hi3516CV608-DMEB_4L_DDR2_1333M_64MB_16bit-A7_950M_QFN.xlsm\r\n"
    b"DDR size: 0x00000040\r\n"
)
# A CV610 table sent to that CV608: refused, then trained from flash.
SPL_REJECTED = (
    b"boot table version     :V0.2\r\n"
    b"boot table build time  :2026/03/01 17:22:42\r\n"
    b"boot table file name   :Hi3516CV610-DMEB_4L_DDR3_2133M_128MB_16bit-A7_950M_QFN.xlsm"
    b"The table is incorrect.\r\nflash\r\n"
    b"boot table board switch:0x00000000\r\n"
    b"DDR size: 0x00000040\r\nSystem startup\r\n"
)
# What #148 reported from a CV610 module: the header, then nothing at all.
SPL_SILENT = (
    b"boot table version     :V0.2\r\n"
    b"boot table build time  :2026/03/01 17:22:42\r\n"
    b"boot table file name   :Hi3516CV610-DMEB_4L_DDR3_2133M_128MB_16bit-A7_950M_QFN.xlsm\r\n"
)


def _with_svb_entry(
    firmware: bytes, svb_type: int, name: bytes = b"Hi3516CV610-DMEB_4L_DDR3.xlsm",
) -> bytes:
    """`firmware` with table 0 named `name` and writing `svb_type` to the SVB
    register, at the offsets the published tables use."""
    parts = parse_cv6xx_boot(firmware)
    data = bytearray(firmware)
    table = parts.first_table_offset
    data[table + 56:table + 56 + len(name)] = name
    struct.pack_into("<4I", data, table + 760, SVB_TYPE_REG, svb_type, 0, 0x1025)
    return bytes(data)


class TestTableSvbType:
    """The SKU a refused table was built for comes from the table (#148)."""

    def test_reads_the_type_the_table_writes(self):
        firmware = _with_svb_entry(_build_cv6xx_firmware(), 2)
        assert table_svb_type(parse_cv6xx_boot(firmware)) == 2

    def test_reads_the_table_the_board_id_selects(self):
        firmware = _with_svb_entry(_build_cv6xx_firmware(), 2)
        # Board 1 maps to table 1, which carries no entry.
        assert table_svb_type(parse_cv6xx_boot(firmware), board_id=1) is None

    def test_a_table_without_the_entry_has_none(self):
        assert table_svb_type(parse_cv6xx_boot(_build_cv6xx_firmware())) is None

    def test_an_address_inside_another_entry_is_not_a_write(self):
        # Entry 46 (offset 744) holds the register as its value and 1 as its
        # delay; a scan of every word would take that for a type-1 write.
        firmware = bytearray(_with_svb_entry(_build_cv6xx_firmware(), 2))
        table = parse_cv6xx_boot(bytes(firmware)).first_table_offset
        struct.pack_into("<4I", firmware, table + 744, 0x11020168, SVB_TYPE_REG, 1, 0)
        assert table_svb_type(parse_cv6xx_boot(bytes(firmware))) == 2

    def test_another_chips_table_is_not_read(self):
        # Hi3519DV500 tables write the same register with another meaning.
        firmware = _with_svb_entry(_build_cv6xx_firmware(), 4, name=b"")
        assert table_svb_type(parse_cv6xx_boot(firmware)) is None


class TestCV6xxDdrTrainingVerdict:
    """The SPL says how DDR training went; send_firmware must listen (#148).

    Before, the stage slept a fixed window and sent U-Boot regardless, so a
    table that never trained and a table the SPL refused both surfaced as
    "Failed to send U-Boot" four seconds later."""

    @pytest.mark.asyncio
    async def test_a_trained_table_goes_on_to_uboot(self):
        transport = _transport_through_ddr_table(SPL_TRAINED, then_acks=5000)
        protocol = HiSiliconCV6xx(ddr_training_wait=1.0, ddr_training_timeout=0.5)
        result = await protocol.send_firmware(transport, _build_cv6xx_firmware())

        assert result.success, result.error
        assert Stage.UBOOT in result.stages_completed

    @pytest.mark.asyncio
    async def test_a_rejected_table_says_so_and_sends_no_uboot(self):
        transport = _transport_through_ddr_table(SPL_REJECTED)
        protocol = HiSiliconCV6xx(ddr_training_wait=1.0, ddr_training_timeout=0.5)
        result = await protocol.send_firmware(transport, _build_cv6xx_firmware())

        assert not result.success
        assert "rejected the DDR table" in result.error
        assert not result.retryable
        assert Stage.DDR_TABLE in result.stages_completed
        assert Stage.UBOOT not in result.stages_completed

    @pytest.mark.asyncio
    async def test_a_rejected_table_names_the_sku_it_was_for(self):
        transport = _transport_through_ddr_table(SPL_REJECTED)
        protocol = HiSiliconCV6xx(ddr_training_wait=1.0, ddr_training_timeout=0.5)
        firmware = _with_svb_entry(_build_cv6xx_firmware(), 2)
        result = await protocol.send_firmware(transport, firmware)

        assert not result.success
        assert "rejected the DDR table" in result.error
        assert "20B/20S/20G" in result.error
        assert "factory boot area" in result.error
        assert not result.retryable

    @pytest.mark.asyncio
    async def test_a_table_that_never_trains_says_so(self):
        transport = _transport_through_ddr_table(SPL_SILENT)
        protocol = HiSiliconCV6xx(ddr_training_wait=1.0, ddr_training_timeout=0.5)
        result = await protocol.send_firmware(transport, _build_cv6xx_firmware())

        assert not result.success
        assert "DDR training did not finish" in result.error
        # A marginal training could pass on another power-up, and one more
        # attempt is cheap, so this one is left to the session's retry.
        assert result.retryable
        assert Stage.UBOOT not in result.stages_completed

    @pytest.mark.asyncio
    async def test_a_quiet_spl_still_gets_uboot(self):
        """No header, no verdict: nothing to go on, so the upload happens as
        it always has."""
        transport = _transport_through_ddr_table(b"", then_acks=5000)
        protocol = HiSiliconCV6xx(ddr_training_wait=1.0, ddr_training_timeout=0.5)
        result = await protocol.send_firmware(transport, _build_cv6xx_firmware())

        assert result.success, result.error


class _SplRefusingUboot(MockTransport):
    """An SPL past DDR training that ACKs the U-Boot HEAD frame and then NAKs
    every data frame -- what a Hi3519DV500 kit's SPL did with a boot image
    built for another board variant."""

    def __init__(self, nak_first_data: bool = True, ack_copy: int = 0) -> None:
        super().__init__(flush_clears_buffer=False)
        self._heads = 0
        self._nak_first_data = nak_first_data
        # 1-based copy of data frame 1 to ACK instead of NAK (0: none).
        self._ack_copy = ack_copy
        self._first_copies = 0

    async def write(self, data: bytes) -> None:
        await super().write(data)
        if data[:4] == b"\xfe\x00\xff\x01":
            self._heads += 1
            if self._heads == 3:  # GSL, DDR table, then U-Boot
                self.enqueue_rx(ACK_BYTE)
        elif self._heads == 3 and data[:1] == b"\xda":
            idx = data[1]
            if idx == 1:
                self._first_copies += 1
            if idx == 1 and self._first_copies == self._ack_copy:
                self.enqueue_rx(ACK_BYTE)
            elif self._nak_first_data or idx > 1:
                self.enqueue_rx(b"U")
            else:
                self.enqueue_rx(ACK_BYTE)


def _refusing_transport(nak_first_data: bool = True, ack_copy: int = 0) -> _SplRefusingUboot:
    transport = _SplRefusingUboot(nak_first_data, ack_copy)
    scripted = _transport_through_ddr_table(SPL_TRAINED)
    transport.enqueue_rx(bytes(scripted._rx_buffer))
    return transport


class TestCV6xxUbootRefused:
    """A NAK on the U-Boot header frame means the wrong image, not a bad link."""

    @pytest.mark.asyncio
    async def test_refused_header_names_the_variant(self):
        transport = _refusing_transport()
        protocol = HiSiliconCV6xx(ddr_training_wait=1.0, ddr_training_timeout=0.5)
        result = await protocol.send_firmware(transport, _build_cv6xx_firmware())

        assert not result.success
        assert "refused the U-Boot image" in result.error
        assert "-c <chip>:<variant>" in result.error
        # A NAK asks for the frame again; it is not proof, so the session
        # keeps its retry.
        assert result.retryable
        assert Stage.DDR_TRAINING in result.stages_completed
        assert Stage.UBOOT not in result.stages_completed
        # The header frame went out once and was retransmitted on each NAK.
        heads = [i for i, f in enumerate(transport.tx_log) if f[:4] == b"\xfe\x00\xff\x01"]
        after_uboot_head = transport.tx_log[heads[2] + 1:]
        assert [f[:2] for f in after_uboot_head] == [b"\xda\x01"] * 11

    @pytest.mark.asyncio
    async def test_an_ack_on_the_last_copy_is_taken(self):
        """The answer to the final retransmission is read before giving up."""
        transport = _refusing_transport(nak_first_data=True, ack_copy=11)
        protocol = HiSiliconCV6xx(ddr_training_wait=1.0, ddr_training_timeout=0.5)
        result = await protocol.send_firmware(transport, _build_cv6xx_firmware())

        # Frame 1 went through; frame 2 is NAKed throughout, a later-frame
        # failure, so the verdict is the generic one.
        assert not result.success
        assert result.error == "Failed to send U-Boot"

    @pytest.mark.asyncio
    async def test_flash_agent_upload_points_at_the_f_image(self):
        """With uboot_override the header comes from the -f composite, so
        changing -c would not help."""
        firmware = _build_cv6xx_firmware()
        transport = _refusing_transport()
        protocol = HiSiliconCV6xx(ddr_training_wait=1.0, ddr_training_timeout=0.5)
        override = parse_cv6xx_boot(firmware).uboot_data
        result = await protocol.send_firmware(
            transport, firmware, uboot_override=override,
        )

        assert "refused the U-Boot image" in result.error
        assert "given with -f" in result.error
        assert "-c <chip>" not in result.error

    @pytest.mark.asyncio
    async def test_a_later_frame_refused_stays_generic(self):
        """Only the header frame says "wrong image"; a NAK run further in is
        not something we have seen explained, so it keeps the old message and
        the session's retry."""
        transport = _refusing_transport(nak_first_data=False)
        protocol = HiSiliconCV6xx(ddr_training_wait=1.0, ddr_training_timeout=0.5)
        result = await protocol.send_firmware(transport, _build_cv6xx_firmware())

        assert not result.success
        assert result.error == "Failed to send U-Boot"
        assert result.retryable

    @pytest.mark.asyncio
    async def test_a_silent_spl_stays_generic(self):
        """No answer at all is a link or timing problem, not a refusal."""
        transport = _transport_through_ddr_table(SPL_TRAINED)  # nothing after
        protocol = HiSiliconCV6xx(ddr_training_wait=1.0, ddr_training_timeout=0.5)
        result = await protocol.send_firmware(transport, _build_cv6xx_firmware())

        assert not result.success
        assert result.error == "Failed to send U-Boot"
        assert result.retryable
