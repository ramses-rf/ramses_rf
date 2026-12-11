#!/usr/bin/env python3
"""Test the Packet class and its exposed attributes, including lifespan and parsing."""

from datetime import datetime as dt, timedelta as td

import pytest

from ramses_rf.pipeline.lifespan import packet_lifespan
from ramses_tx.const import Code, Verb
from ramses_tx.exceptions import PacketInvalid
from ramses_tx.packet import Packet

# Constants for testing frames
DTM = dt(2023, 1, 1, 12, 0, 0)
VALID_FRAME_I = "045  I --- 01:145038 --:------ 01:145038 1F09 003 0004B5"
VALID_FRAME_RQ = "095 RQ --- 18:006402 13:049798 --:------ 1FC9 001 00"


class MockCommand:
    """A mock command to test the Packet._from_cmd constructor."""

    def __init__(self) -> None:
        """Initialize the mock command."""
        self.verb = Verb.I_
        self.addr1 = "01:145038"
        self.addr2 = "--:------"
        self.addr3 = "01:145038"
        self.code = Code._1F09
        self.payload = "0004B5"
        self._frame = " I --- 01:145038 --:------ 01:145038 1F09 003 0004B5"


def test_packet_properties() -> None:
    """Test that Packet initializes correctly and exposes properties.

    :return: None
    """
    packet = Packet(DTM, VALID_FRAME_I, comment="A test comment")

    assert packet.dtm == DTM
    assert packet.rssi == "-45"
    assert packet.comment == "A test comment"
    assert packet.error_text == ""
    assert packet.verb == Verb.I_
    assert packet.code == Code._1F09


def test_packet_partitioning() -> None:
    """Test the static _partition method for log line splitting.

    :return: None
    """
    raw_line = (
        "045  I --- 01:145038 --:------ 01:145038 1F09 003 0004B5 "
        "< hint * error # comment"
    )

    # _partition returns a map object, so we convert to a tuple to assert
    fragment, err_msg, comment = tuple(Packet._partition(raw_line))

    assert (
        fragment == "045  I --- 01:145038 --:------ 01:145038 1F09 003 0004B5"
    )
    assert err_msg == "error"
    assert comment == "comment"


def test_packet_validation_errors() -> None:
    """Test that invalid packets raise PacketInvalid.

    :return: None
    """
    with pytest.raises(PacketInvalid, match="Custom error"):
        Packet(DTM, VALID_FRAME_I, error_message="Custom error")

    with pytest.raises(PacketInvalid, match="Null packet"):
        # Frame is sliced by 4:, so a frame of length < 4 is effectively empty.
        # This will now successfully trigger our newly added intercept in packet.py.
        Packet(DTM, "   ", comment="Should fail")


def test_packet_constructors() -> None:
    """Test the alternate classmethod constructors.

    :return: None
    """
    dtm_str = DTM.isoformat()

    # Test from_dict with legacy string (backward compatibility)
    packet_dict = Packet.from_dict(dtm_str, f"{VALID_FRAME_I} # my comment")
    assert packet_dict.dtm == DTM
    assert packet_dict.rssi == "-45"
    assert packet_dict.comment == "my comment"

    # Test canonical from_raw_line factory
    packet_line = Packet.from_raw_line(DTM, VALID_FRAME_I)
    assert packet_line.rssi == "-45"
    assert packet_line.verb == Verb.I_

    # Test from_file (delegates to from_raw_line)
    packet_file_valid = Packet.from_file(dtm_str, VALID_FRAME_I)
    assert packet_file_valid.rssi == "-45"
    assert packet_file_valid.verb == Verb.I_

    # Test from_port (delegates to from_raw_line)
    packet_port = Packet.from_port(DTM, VALID_FRAME_I)
    assert packet_port.rssi == "-45"

    # Test _from_cmd
    cmd = MockCommand()
    packet_cmd = Packet._from_cmd(cmd, DTM)

    # _from_cmd prepends "... " to the frame, simulating a blank RSSI from a command
    assert packet_cmd.rssi == "..."
    assert packet_cmd.verb == Verb.I_


def test_packet_dto_serialization() -> None:
    """Test Packet DTO serialization and structured dictionary ingestion.

    :return: None
    """
    packet = Packet(DTM, VALID_FRAME_I, comment="1060| I|01:145038")

    # 1. Test to_dict (Serialization)
    packet_dict = packet.to_dict()

    # Calculate the expected timezone-aware string dynamically to pass on any system
    expected_dtm = DTM.astimezone().isoformat(timespec="microseconds")
    assert packet_dict["dtm"] == expected_dtm

    assert packet_dict["verb"] == Verb.I_
    assert packet_dict["code"] == Code._1F09
    assert (
        packet_dict["rssi"] == -45
    )  # Signed dBm (normalised from unsigned 045)
    assert (
        packet_dict["frame"]
        == " I --- 01:145038 --:------ 01:145038 1F09 003 0004B5"
    )

    # Check Address resolution strictly maps to the primitive DTO strings
    assert packet_dict["addr1"] == "01:145038"
    assert packet_dict["addr2"] == "--:------"
    assert packet_dict["addr3"] == "01:145038"

    # 2. Test from_dict with a structured dictionary (Deserialization)
    restored_packet = Packet.from_dict(packet_dict["dtm"], packet_dict)

    assert restored_packet.dtm == DTM.astimezone()
    assert (
        restored_packet.rssi == "-45"
    )  # Automatically padded back to 3 chars
    assert restored_packet.verb == Verb.I_
    assert restored_packet._frame == packet._frame


def test_to_json_from_json_parity() -> None:
    """Test serializing a Packet to JSON via meteorjson and deserializing it back."""
    packet = Packet.from_raw_line(DTM, VALID_FRAME_I)

    # 1. Test to_json (Serialization to bytes)
    json_bytes = packet.to_json()
    assert isinstance(json_bytes, bytes)

    # 2. Test from_json (Deserialization back to Packet)
    restored_packet = Packet.from_json(json_bytes)
    assert restored_packet.dtm == DTM.astimezone()
    assert restored_packet.rssi == "-45"
    assert restored_packet.verb == Verb.I_
    assert restored_packet._frame == packet._frame


def test_from_dict_raw_packet_dict_format() -> None:
    """Test from_dict with a RawPacket.__dict__ (as used by lifecycle.get_state).

    Regression test for ramses_cc issue 812: cache restore produced
    'Bad frame: Invalid structure: >>><<<' because RawPacket.__dict__ has
    'raw_packet' (not 'frame') and rssi can be a non-numeric string like '...'.
    """
    dtm_str = DTM.isoformat()

    # Simulate what lifecycle.get_state saves: msg.dto.source_packets[0].__dict__
    raw_packet_dict: dict[str, object] = {
        "raw_packet": " I --- 01:145038 --:------ 01:145038 1F09 003 0004B5",
        "rssi": "-45",
        "verb": Verb.I_,
        "seq": "---",
        "device_id_1": "01:145038",
        "device_id_2": "--:------",
        "device_id_3": "01:145038",
        "code": Code._1F09,
        "payload_len": "003",
        "payload": "0004B5",
    }

    packet = Packet.from_dict(dtm_str, raw_packet_dict)
    assert packet.rssi == "-45"
    assert packet.verb == Verb.I_
    assert packet.code == Code._1F09
    assert (
        packet._frame == " I --- 01:145038 --:------ 01:145038 1F09 003 0004B5"
    )

    # Also test with non-numeric rssi (e.g. "..." from file-based packets)
    raw_packet_dict["rssi"] = "..."
    packet2 = Packet.from_dict(dtm_str, raw_packet_dict)
    assert packet2.rssi == "..."
    assert packet2.code == Code._1F09


def test_packet_lifespan(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test the packet lifespan calculation logic.

    :param monkeypatch: The pytest monkeypatch fixture.
    :return: None
    """
    # RQ packets should have 0 lifespan
    packet_rq = Packet(DTM, VALID_FRAME_RQ)
    assert packet_lifespan(packet_rq) == td(seconds=0)

    # 1F09 ' I' packet has 360 seconds
    packet_1f09 = Packet(DTM, VALID_FRAME_I)
    assert packet_lifespan(packet_1f09) == td(seconds=360)

    # Force an array scenario for 000A logic paths
    valid_000a = (
        "045  I --- 01:145038 --:------ 01:145038 000A 006 001122334455"
    )
    packet_000a = Packet(DTM, valid_000a)

    # The internal property cache was removed in Phase 3.1; length logic applies natively
    assert packet_lifespan(packet_000a) == td(minutes=60)


def test_packet_representations() -> None:
    """Test the string and repr outputs of the Packet class.

    :return: None
    """
    packet = Packet(DTM, VALID_FRAME_I)

    # The repr should output the time, the original frame components and the header context
    repr_str = repr(packet)
    assert "2023-01-01T12:00:00.000000" in repr_str
    assert Code._1F09 in repr_str

    # __str__ simply delegates to super().__repr__() which outputs just the formatted frame
    assert (
        str(packet) == " I --- 01:145038 --:------ 01:145038 1F09 003 0004B5"
    )


def test_packet_heartbeat_payload_bypass() -> None:
    """Test that 1-byte '00' heartbeat payloads bypass strict validation.

    :return: None
    """
    # A 3150 heat demand packet normally requires a 2-byte payload.
    # We pass a 1-byte "00" payload, which should be intercepted and allowed.
    heartbeat_frame = "045  I --- 04:123456 --:------ 04:123456 3150 001 00"

    # This should instantiate successfully without throwing PacketPayloadInvalid!
    packet = Packet(DTM, heartbeat_frame)

    assert getattr(packet, "_len", 0) == 1
    assert packet.raw_payload == "00"

    # As explicitly designed to preserve legacy test suite behavior, _has_payload remains
    # False (as it fails the strict regex), but the packet instantiation survives.
    assert packet._has_payload is False


def test_rssi_normalisation() -> None:
    """Test that RSSI values are normalised to signed dBm.

    Covers three input formats (issue ramses-rf/ramses_cc#1046):

    - Unsigned positive (evofw3/ramses_esp/HGI80): ``074`` → ``-74``
    - Signed-as-unsigned (custom firmware): ``202`` → ``-54``
    - Already signed dBm: ``-54`` → ``-54``

    :return: None
    """
    from ramses_tx.packet import _normalise_rssi

    # Sentinels pass through
    assert _normalise_rssi("...") == "..."
    assert _normalise_rssi("---") == "---"
    assert _normalise_rssi("///") == "///"
    assert _normalise_rssi("") == ""

    # Unsigned positive (evofw3/HGI80): 074 → -74
    assert _normalise_rssi("074") == "-74"
    assert _normalise_rssi("045") == "-45"
    assert _normalise_rssi("095") == "-95"
    assert _normalise_rssi("138") == "-138"

    # Signed-as-unsigned (custom firmware): 202 → -54
    assert _normalise_rssi("202") == "-54"
    assert _normalise_rssi("200") == "-56"
    assert _normalise_rssi("256") == "0"

    # Already signed dBm: -54 → -54
    assert _normalise_rssi("-54") == "-54"
    assert _normalise_rssi("-72") == "-72"

    # Zero → no signal sentinel
    assert _normalise_rssi("000") == "..."


def test_rssi_signed_in_raw_line() -> None:
    """Test that signed RSSI values are accepted in raw packet lines.

    Custom firmware may output ``-54`` (with minus sign) instead of
    the standard unsigned ``074``.  The parser must accept both.

    :return: None
    """
    # Signed RSSI in raw line
    frame = "-54  I --- 01:145038 --:------ 01:145038 1F09 003 0004B5"
    packet = Packet(DTM, frame)
    assert packet.rssi == "-54"

    # Unsigned positive in raw line (normalised to signed)
    frame2 = "074  I --- 01:145038 --:------ 01:145038 1F09 003 0004B5"
    packet2 = Packet(DTM, frame2)
    assert packet2.rssi == "-74"

    # Signed-as-unsigned in raw line (normalised to signed)
    frame3 = "202  I --- 01:145038 --:------ 01:145038 1F09 003 0004B5"
    packet3 = Packet(DTM, frame3)
    assert packet3.rssi == "-54"
