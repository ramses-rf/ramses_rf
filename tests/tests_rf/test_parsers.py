import asyncio
from datetime import datetime as dt
from unittest.mock import MagicMock

import pytest
import serialx as serial

from ramses_rf import Gateway
from ramses_rf.config import GatewayConfig
from ramses_rf.const import (
    SZ_BINDINGS,
    SZ_DOMAIN_INDEX,
    SZ_HVAC_ID,
    SZ_NAME,
    SZ_OTHER_INDEX,
    SZ_PHASE,
    SZ_TEMPERATURE,
    SZ_ZONE_INDEX,
)
from ramses_rf.messages import Message
from ramses_rf.models import TopologyChangedEvent
from ramses_rf.parsers.decoder import (
    _build_index_dict,
    _LegacyMessage,
    decode_packet,
)
from ramses_rf.payloads import PayloadBase, get_payload_class
from ramses_rf.pipeline.topology_builder import TopologyBuilder
from ramses_tx import Packet
from ramses_tx.address import Address
from ramses_tx.config import EngineConfig
from ramses_tx.const import I_, W_, Code
from ramses_tx.schemas import SZ_INBOUND
from tests_rf.virtual_rf import VirtualRf

# --- Parser 0004 Tests ---


def test_parser_0004_includes_zone_index() -> None:
    """Verify that parser_0004 returns both zone_index and name."""
    # Arrange
    # zone 0B, name "Bedroom 5"
    payload = "0B00426564726F6F6D20350000000000000000000000"
    # Act
    cls_0004 = get_payload_class(Code._0004)
    assert cls_0004 is not None
    p_obj = cls_0004.from_bytes(bytes.fromhex(payload))
    assert isinstance(p_obj, PayloadBase)
    result = p_obj.to_dict()

    # Assert
    assert result[SZ_ZONE_INDEX] == "0B"
    assert result[SZ_NAME] == "Bedroom 5"


def test_parser_0004_zone_index_is_first_byte() -> None:
    """Verify zone_index extraction across multiple zone indices."""
    # Arrange & Act & Assert
    cls_0004 = get_payload_class(Code._0004)
    assert cls_0004 is not None
    for zone_index in ("00", "01", "05", "0A", "0B"):
        payload = f"{zone_index}00436F756E67650000000000000000000000000000"
        p_obj = cls_0004.from_bytes(bytes.fromhex(payload))
        assert isinstance(p_obj, PayloadBase)
        result = p_obj.to_dict()
        assert result[SZ_ZONE_INDEX] == zone_index


def test_parser_0004_null_name_returns_empty_dict() -> None:
    """Verify empty dict returned when name payload is null sentinel."""
    # Arrange
    payload = "08007F7F7F7F7F7F7F7F7F7F7F7F7F7F7F7F7F7F7F7F"
    cls_0004 = get_payload_class(Code._0004)
    assert cls_0004 is not None

    # Act
    p_obj = cls_0004.from_bytes(bytes.fromhex(payload))
    assert isinstance(p_obj, PayloadBase)
    result = p_obj.to_dict()

    # Assert
    assert result == {}


def test_parser_0004_all_zero_name() -> None:
    """Verify empty string returned when name payload is all zeros."""
    # Arrange
    payload = "06000000000000000000000000000000000000000000"
    cls_0004 = get_payload_class(Code._0004)
    assert cls_0004 is not None

    # Act
    p_obj = cls_0004.from_bytes(bytes.fromhex(payload))
    assert isinstance(p_obj, PayloadBase)
    result = p_obj.to_dict()

    # Assert
    assert result[SZ_ZONE_INDEX] == "06"
    assert result[SZ_NAME] == ""


# --- Parser 12C0 Tests ---


def test_parser_12c0_parses_celsius_correctly() -> None:
    """Verify parsing of temperature in Celsius."""
    # Arrange
    payload = "002801"
    cls_12c0 = get_payload_class(Code._12C0)
    assert cls_12c0 is not None

    # Act
    p_obj = cls_12c0.from_bytes(bytes.fromhex(payload))
    assert isinstance(p_obj, PayloadBase)
    result = p_obj.to_dict()

    # Assert
    assert result[SZ_TEMPERATURE] == 20.0
    assert result.get("units") == "Celsius"


def test_parser_12c0_normalises_fahrenheit_to_celsius() -> None:
    """Verify temperature in Fahrenheit normalises to Celsius."""
    # Arrange
    payload = "004400"
    cls_12c0 = get_payload_class(Code._12C0)
    assert cls_12c0 is not None

    # Act
    p_obj = cls_12c0.from_bytes(bytes.fromhex(payload))
    assert isinstance(p_obj, PayloadBase)
    result = p_obj.to_dict()

    # Assert
    assert result[SZ_TEMPERATURE] == 20.0
    assert result.get("units") == "Celsius"


def test_parser_12c0_handles_null_temperature() -> None:
    """Verify null temperature sentinel returns None."""
    # Arrange
    payload = "008001"
    cls_12c0 = get_payload_class(Code._12C0)
    assert cls_12c0 is not None

    # Act
    p_obj = cls_12c0.from_bytes(bytes.fromhex(payload))
    assert isinstance(p_obj, PayloadBase)
    result = p_obj.to_dict()

    # Assert
    assert result[SZ_TEMPERATURE] is None


# --- Parser 1FC9 Tests ---


def test_1fc9_binary_parsing_parity_with_legacy_parser() -> None:
    """Verify binary parser parity with legacy string-slicing parser."""
    # Arrange
    test_cases = [
        (
            "FC0008053376FC3150053376FB3150053376FC1FC9053376",
            I_,
            "01:078710",
            "01:078710",
            "offer",
        ),
        (
            "003EF0290693",
            W_,
            "10:067219",
            "01:078710",
            "accept",
        ),
        (
            "00FFFF053376",
            I_,
            "01:078710",
            "10:067219",
            "confirm",
        ),
        (
            "FA000806368EFC3B0006368EFA1FC906368E",
            I_,
            "01:145038",
            "63:262142",
            "offer",
        ),
    ]

    cls_1fc9 = get_payload_class(Code._1FC9)
    assert cls_1fc9 is not None

    for payload_hex, verb, src_id, dst_id, expected_phase in test_cases:
        # Act 1: Payload dataclass execution
        mock_msg = MagicMock(spec=Message)
        mock_msg.verb = verb
        mock_msg.src = Address(src_id)
        mock_msg.dst = Address(dst_id)
        payload_obj = cls_1fc9.from_bytes(bytes.fromhex(payload_hex))
        assert isinstance(payload_obj, PayloadBase)
        legacy_result = payload_obj.to_dict(mock_msg)

        # Act 2: New Binary Parser execution in TopologyBuilder
        events: list[TopologyChangedEvent] = []
        builder = TopologyBuilder(
            emit_event_cb=events.append, enable_eavesdrop=True
        )

        mock_packet = MagicMock()
        mock_packet.payload = payload_hex

        mock_header = MagicMock()
        mock_header.code = Code._1FC9
        mock_header.verb = verb

        topology_msg = MagicMock(spec=Message)
        topology_msg.header = mock_header
        topology_msg.src = Address(src_id)
        topology_msg.dst = Address(dst_id)
        topology_msg._dto = mock_packet

        asyncio.run(builder.consume(topology_msg))

        # Assert
        assert legacy_result[SZ_PHASE] == expected_phase

        legacy_bindings = legacy_result[SZ_BINDINGS]
        bind_events = [e for e in events if e.action.name == "BIND_DEVICE"]

        assert len(bind_events) == len(legacy_bindings)

        for legacy_b, event in zip(legacy_bindings, bind_events, strict=True):
            exp_domain, exp_opcode, exp_dev_id = legacy_b
            assert event.metadata["domain_id"] == exp_domain
            assert event.metadata["opcode"] == exp_opcode
            assert event.metadata["phase"] == expected_phase
            assert (
                event.child_id == exp_dev_id or event.parent_id == exp_dev_id
            )


# --- Inbound Regex Parser Tests ---

RULES_INBOUND = {
    "63:262143": "04:262143",
    "(W.*) 1FC9 (...) 21": "\\g<1> 1FC9 \\g<2> 00",
    "--:------ --:------ 12:215819": "01:215819 --:------ 01:215819",
    "000C 006 02(04|08)00FFFFFF": "000C 006 02\\g<1>0013FFFF",
}

TESTS_INBOUND = {
    " I --- --:------ --:------ 12:215819 0009 003 0000FF": "000  I --- 01:215819 --:------ 01:215819 0009 003 0000FF",
    " I --- 63:262143 --:------ 63:262143 30C9 003 000713": "000  I --- 04:262143 --:------ 04:262143 30C9 003 000713",
}


@pytest.mark.xdist_group(name="virt_serial")
async def test_regex_inbound_parsing() -> None:
    """Check the inbound regex transformation filters work as expected."""
    rf = VirtualRf(2)

    gwy_0 = Gateway(
        rf.ports[0],
        config=GatewayConfig(
            disable_discovery=True,
            engine=EngineConfig(
                disable_qos=False,
                enforce_known_list=False,
                use_regex={SZ_INBOUND: RULES_INBOUND},
            ),
        ),
    )
    ser_1 = serial.serial_for_url(rf.ports[1])
    ser_1.open()

    try:
        await gwy_0.start()
        assert gwy_0._engine._protocol._transport

        for cmd, packet in TESTS_INBOUND.items():
            ser_1.write(bytes(cmd.encode("ascii")) + b"\r\n")

            expected = Packet.from_port(dt.now(), packet)
            for _ in range(100):
                await asyncio.sleep(0.001)
                if (
                    gwy_0._this_msg
                    and gwy_0._this_msg.raw_frame == expected._frame
                ):
                    break
            assert (
                gwy_0._this_msg
                and gwy_0._this_msg.raw_frame == expected._frame
            )

    finally:
        ser_1.close()
        await gwy_0.stop()
        await rf.stop()


# --- Opcode 22D9 & Index Resolution Tests ---


def test_22d9_index_extraction_resolves_to_domain_index() -> None:
    """Verify that opcode 22D9 extracts domain_index rather than zone_index."""
    # Arrange
    pkt_line = "...  I --- 01:216136 --:------ 01:216136 22D9 003 0003E8"
    pkt = Packet(dt.now(), pkt_line)

    # Act
    msg = Message(pkt.to_dto())
    index_dict = _build_index_dict(_LegacyMessage(pkt.to_dto()))
    decoded = decode_packet(pkt.to_dto())

    # Assert
    assert SZ_DOMAIN_INDEX in index_dict
    assert index_dict[SZ_DOMAIN_INDEX] == "00"
    assert SZ_ZONE_INDEX not in index_dict
    assert msg._index == {SZ_DOMAIN_INDEX: "00"}
    assert isinstance(decoded, dict)
    assert decoded.get(SZ_DOMAIN_INDEX) == "00"
    assert SZ_ZONE_INDEX not in decoded


def test_22d9_fc_domain_extraction() -> None:
    """Verify that opcode 22D9 with FC domain extracts domain_index correctly."""
    # Arrange
    pkt_line = "...  I --- 01:216136 --:------ 01:216136 22D9 003 FC1964"
    pkt = Packet(dt.now(), pkt_line)

    # Act
    msg = Message(pkt.to_dto())
    index_dict = _build_index_dict(_LegacyMessage(pkt.to_dto()))
    decoded = decode_packet(pkt.to_dto())

    # Assert
    assert SZ_DOMAIN_INDEX in index_dict
    assert index_dict[SZ_DOMAIN_INDEX] == "FC"
    assert SZ_ZONE_INDEX not in index_dict
    assert msg._index == {SZ_DOMAIN_INDEX: "FC"}
    assert isinstance(decoded, dict)
    assert decoded.get(SZ_DOMAIN_INDEX) == "FC"
    assert SZ_ZONE_INDEX not in decoded


def test_decoder_and_message_index_dict_parity() -> None:
    """Verify parity between decoder._build_index_dict and Message._index."""
    # Arrange
    sample_packets = [
        "...  I --- 01:216136 --:------ 01:216136 22D9 003 0003E8",
        "...  I --- 01:216136 --:------ 01:216136 2309 003 0001F4",
        "...  I --- 01:216136 --:------ 01:216136 2309 003 010708",
        "...  I --- 01:216136 --:------ 01:216136 10A0 006 00157C0003E8",
        "...  I --- 01:216136 --:------ 01:216136 1260 003 000FA0",
        "...  I --- 01:216136 --:------ 01:216136 1F41 006 000000FFFFFF",
        "...  I --- 01:216136 --:------ 01:216136 0002 004 04180A04",
        "...  I --- 32:208628 --:------ 32:208628 31DA 003 000102",
    ]

    for pkt_line in sample_packets:
        # Act
        pkt = Packet(dt.now(), pkt_line)
        msg = Message(pkt.to_dto())
        dict_from_decoder = _build_index_dict(_LegacyMessage(pkt.to_dto()))
        dict_from_msg = msg._index

        # Assert
        assert dict_from_decoder == dict_from_msg


def test_hvac_and_other_index_extraction() -> None:
    """Verify that 0002 extracts other_index and 31DA extracts hvac_id."""
    # Arrange
    pkt_0002 = Packet(
        dt.now(), "...  I --- 01:216136 --:------ 01:216136 0002 004 04180A04"
    )
    pkt_31da = Packet(
        dt.now(), "...  I --- 32:208628 --:------ 32:208628 31DA 003 000102"
    )

    # Act
    msg_0002 = Message(pkt_0002.to_dto())
    msg_31da = Message(pkt_31da.to_dto())

    # Assert
    assert msg_0002._index == {SZ_OTHER_INDEX: "04"}
    assert msg_31da._index == {SZ_HVAC_ID: "00"}


@pytest.mark.parametrize(
    "frame",
    [
        "...  I --- 20:255710 20:233890 --:------ 4401 020 10A61B3F7E06001B3F7E06282D83000000000006",
        "...  W --- 20:233890 20:255710 --:------ 4401 020 10A61B3F7E06001B3F7E06282DA61B3F7E060006",
    ],
)
def test_4401_with_non_zero_first_byte_is_accepted(frame: str) -> None:
    """Verify that a 4401 packet does not have to start with 00."""
    # Arrange
    pkt = Packet(dt.now(), frame)

    # Act
    msg = Message(pkt.to_dto())

    # Assert
    assert msg.payload
