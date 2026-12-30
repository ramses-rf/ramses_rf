import json
import warnings
from datetime import datetime as dt
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ramses_rf.address import Address
from ramses_rf.config import strip_and_map_traits
from ramses_rf.devices.dev_registry import DeviceRegistry
from ramses_rf.devices.hvac_ventilators import FilterChange
from ramses_rf.gateway import Gateway, GatewayConfig
from ramses_rf.messages import Message
from ramses_rf.models import DeviceTraits
from ramses_rf.pipeline.polling import PollingManager
from ramses_rf.schemas import SZ_MAIN_TCS
from ramses_tx import I_, RP, RQ, CommandDTO, Priority
from ramses_tx.config import EngineConfig
from ramses_tx.const import SZ_ACTIVE_HGI, SZ_IS_EVOFW3, Code
from ramses_tx.packet import Packet
from ramses_tx.protocol import RamsesProtocolT, create_stack
from ramses_tx.schemas import SZ_KNOWN_LIST
from ramses_tx.transport import RamsesTransportT, TransportConfig
from ramses_tx.transport.port import PortTransport
from ramses_tx.typing import PktLogConfigT
from tests_rf.virtual_rf import HgiFwTypes, VirtualRf


@pytest.mark.asyncio
async def test_gateway_positional_port_name() -> None:
    """
    Test that initializing Gateway with a positional port_name succeeds.

    This ensures standard initialization does not trigger deprecation warnings.

    :returns: None
    """
    with warnings.catch_warnings(record=True) as recorded_warnings:
        warnings.simplefilter("always")
        Gateway("/dev/null")

    deprecation_warnings = [
        w
        for w in recorded_warnings
        if issubclass(w.category, DeprecationWarning)
    ]
    assert len(deprecation_warnings) == 0


@pytest.mark.asyncio
async def test_gateway_keyword_port_name() -> None:
    """
    Test that port_name can be passed as a keyword argument.

    This specifically tests the fix for Issue #501 where the positional-only
    marker ('/') caused a TypeError for legacy integrations like ramses_cc.

    :returns: None
    """
    with warnings.catch_warnings(record=True) as recorded_warnings:
        warnings.simplefilter("always")
        Gateway(port_name="/dev/null")

    deprecation_warnings = [
        w
        for w in recorded_warnings
        if issubclass(w.category, DeprecationWarning)
    ]
    assert len(deprecation_warnings) == 0


@pytest.mark.asyncio
async def test_gateway_legacy_kwargs_warning() -> None:
    """
    Test that passing undefined kwargs triggers a DeprecationWarning safely.

    This ensures that older versions of downstream libraries passing arbitrary
    kwargs do not crash (TypeError), but instead notify the user to upgrade
    their config.

    :returns: None
    """
    with pytest.warns(DeprecationWarning, match="deprecated"):
        # We pass a nonsensical kwarg to trigger the graceful warning
        Gateway(port_name="/dev/null", legacy_unsupported_flag=True)


@pytest.mark.asyncio
async def test_gateway_with_config() -> None:
    """
    Test initializing the Gateway using the strictly typed GatewayConfig DTO.

    :returns: None
    """
    # Added gateway_timeout=15 to the initialization
    config = GatewayConfig(
        gateway_timeout=15,
        engine=EngineConfig(enforce_known_list=True),
    )

    with warnings.catch_warnings(record=True) as recorded_warnings:
        warnings.simplefilter("always")
        gwy = Gateway("/dev/null", config=config)

    assert gwy.config.engine.enforce_known_list is True
    # Assert that the gateway config retained the custom timeout
    assert gwy.config.gateway_timeout == 15

    deprecation_warnings = [
        w
        for w in recorded_warnings
        if issubclass(w.category, DeprecationWarning)
    ]
    assert len(deprecation_warnings) == 0


@pytest.mark.asyncio
async def test_gateway_stop_closes_listener_in_executor() -> None:
    """
    Test that stopping the Gateway shuts down the packet log listener via
    the executor.

    This ensures that blocking I/O operations (like closing file handlers)
    are offloaded to a background thread, preventing the asyncio event loop
    from blocking.

    :returns: None
    """
    config = GatewayConfig(disable_discovery=True)
    gwy = Gateway("/dev/null", config=config)

    # Mock a packet log listener
    mock_listener = MagicMock()
    gwy._packet_log_listener = mock_listener

    # Use patch.object to avoid Mypy [method-assign] errors
    with (
        patch.object(gwy._engine, "stop", new_callable=AsyncMock) as mock_stop,
        patch.object(
            gwy._engine._loop, "run_in_executor", new_callable=AsyncMock
        ) as mock_run_in_executor,
    ):
        await gwy.stop()

        # Verify the engine was stopped
        mock_stop.assert_awaited_once()

        # Verify run_in_executor was called to stop the listener
        mock_run_in_executor.assert_awaited_once()

        # Extract arguments passed to run_in_executor to ensure correct targeting
        call_args = mock_run_in_executor.call_args
        assert call_args is not None

        # Arg 0: executor (None=default), Arg 1: function, Arg 2: listener instance
        executor, func, listener_arg = call_args.args
        assert executor is None
        assert listener_arg is mock_listener


@pytest.mark.asyncio
@patch("ramses_rf.lifecycle.set_packet_logging_config", new_callable=AsyncMock)
async def test_gateway_start_initiates_periodic_flush(
    mock_set_packet_logging_config: AsyncMock,
) -> None:
    """
    Test that starting the Gateway sets up the periodic flush task if
    configured.

    :param mock_set_packet_logging_config: The patched configuration function.
    :returns: None
    """
    mock_listener = MagicMock()
    # set_packet_logging_config returns a tuple: (logger, listener)
    mock_set_packet_logging_config.return_value = (None, mock_listener)

    # Configure a flush interval to trigger the task creation
    config = GatewayConfig(
        disable_discovery=True,
        engine=EngineConfig(
            packet_log={"flush_interval": 60},
        ),
    )
    gwy = Gateway("/dev/null", config=config)

    # Track tasks added to the gateway and mock the engine start
    # Use a combined context manager to adhere to clean code standards
    with (
        patch.object(gwy._engine, "start", new_callable=AsyncMock),
        patch.object(gwy, "add_task") as mock_add_task,
    ):
        await gwy.start(start_discovery=False)

        # Verify the listener itself was started
        mock_listener.start.assert_called_once()

        # Verify a task was added to the event loop for the periodic flush
        mock_add_task.assert_called()

        # Cancel the periodic_flush task that was created but not tracked
        # (because add_task is mocked) to avoid lingering task errors.
        for call in mock_add_task.call_args_list:
            task = call.args[0] if call.args else None
            if task and hasattr(task, "cancel"):
                task.cancel()

    # Clean up the MessageStore housekeeper task that gwy.start() created.
    if gwy._message_store:
        gwy._message_store.stop()


@pytest.mark.asyncio
async def test_gateway_restore_cached_packets_dto() -> None:
    """
    Test that the Gateway seamlessly parses JSON DTOs into Packet objects
    and directly injects them into the protocol.
    """
    config = GatewayConfig(disable_discovery=True)
    gwy = Gateway("/dev/null", config=config)

    with (
        patch("ramses_rf.lifecycle.protocol_factory") as mock_pf,
        patch("ramses_rf.lifecycle.Packet.from_dict") as mock_from_dict,
    ):
        mock_protocol = MagicMock()
        mock_pf.return_value = mock_protocol

        # Mock the packet returned by from_dict to bypass strict frame regex
        mock_packet = MagicMock()
        mock_packet.__class__.__name__ = "Packet"
        mock_packet.rssi = "-45"
        mock_packet._frame = (
            "I --- 01:145038 --:------ 01:145038 1F09 003 0004B5"
        )
        mock_from_dict.return_value = mock_packet

        # Simulate the new dictionary format provided by ramses_cc
        packets = {
            "2023-01-01T12:00:00.000000Z": {
                "rssi": -45,
                "frame": "I --- 01:145038 --:------ 01:145038 1F09 003 0004B5",
            }
        }

        await gwy._restore_cached_packets(packets, _clear_state=True)

        # Verify from_dict was called with the correct args
        mock_from_dict.assert_called_once_with(
            "2023-01-01T12:00:00.000000Z",
            packets["2023-01-01T12:00:00.000000Z"],
        )

        # Verify the protocol layer was handed the parsed Packet object directly
        mock_protocol.packet_received.assert_called_once_with(mock_packet)


@pytest.mark.asyncio
async def test_gateway_restore_cached_packets_naive_dtm() -> None:
    """Restoring cached packets with naive datetime strings should not crash.

    Regression for the TypeError raised by comparing offset-naive packet dtm
    against the offset-aware cutoff (`dt.now(tz=UTC) - td(hours=1)`).
    """
    config = GatewayConfig(disable_discovery=True)
    gwy = Gateway("/dev/null", config=config)

    with (
        patch("ramses_rf.lifecycle.protocol_factory") as mock_pf,
        patch("ramses_rf.lifecycle.Packet.from_dict") as mock_from_dict,
    ):
        mock_protocol = MagicMock()
        mock_pf.return_value = mock_protocol

        mock_packet = MagicMock()
        mock_packet.__class__.__name__ = "Packet"
        mock_packet.rssi = "-45"
        mock_packet._frame = (
            "I --- 01:145038 --:------ 01:145038 1F09 003 0004B5"
        )
        mock_from_dict.return_value = mock_packet

        # Naive datetime (no Z, no offset) as written by older cache files
        packets = {
            "2023-01-01T12:00:00.000000": {
                "rssi": -45,
                "frame": "I --- 01:145038 --:------ 01:145038 1F09 003 0004B5",
            }
        }

        await gwy._restore_cached_packets(packets, _clear_state=True)

        mock_protocol.packet_received.assert_called_once_with(mock_packet)


@pytest.mark.asyncio
async def test_gateway_restore_skips_cached_2e04() -> None:
    """Cached 2E04 (system mode) packets are never replayed on restore.

    Regression for https://github.com/ramses-rf/ramses_cc/issues/1242:
    a stale cached system mode was replayed on every reload and then
    presented as authoritative, while a real refresh could be hours
    away.  Other cached packets must still be replayed normally.
    """
    config = GatewayConfig(disable_discovery=True)
    gwy = Gateway("/dev/null", config=config)

    with (
        patch("ramses_rf.lifecycle.protocol_factory") as mock_pf,
        patch("ramses_rf.lifecycle.Packet.from_dict") as mock_from_dict,
    ):
        mock_protocol = MagicMock()
        mock_pf.return_value = mock_protocol

        mock_packet = MagicMock()
        mock_packet.__class__.__name__ = "Packet"
        mock_packet.rssi = "-45"
        mock_packet._frame = (
            "I --- 01:145038 --:------ 01:145038 1F09 003 0004B5"
        )
        mock_from_dict.return_value = mock_packet

        packets = {
            # dict form with explicit code key (RawPacket.__dict__ shape)
            "2023-01-01T12:00:00.000000Z": {
                "rssi": -45,
                "code": Code._2E04,
                "raw_packet": (
                    "I --- 01:223036 18:005567 --:------ 2E04 008 "
                    "04FFFFFFFFFFFF00"
                ),
            },
            # dict form carrying only a frame string
            "2023-01-01T12:01:00.000000Z": {
                "rssi": -45,
                "frame": (
                    "I --- 01:223036 18:005567 --:------ 2E04 008 "
                    "04FFFFFFFFFFFF00"
                ),
            },
            # legacy string form
            "2023-01-01T12:02:00.000000Z": (
                "I --- 01:223036 18:005567 --:------ 2E04 008 04FFFFFFFFFFFF00"
            ),
            # a normal packet must still be replayed
            "2023-01-01T12:03:00.000000Z": {
                "rssi": -45,
                "frame": (
                    "I --- 01:145038 --:------ 01:145038 1F09 003 0004B5"
                ),
            },
        }

        await gwy._restore_cached_packets(packets, _clear_state=True)

        # Only the 1F09 packet reaches the protocol; all 2E04 are skipped
        mock_from_dict.assert_called_once_with(
            "2023-01-01T12:03:00.000000Z",
            packets["2023-01-01T12:03:00.000000Z"],
        )
        mock_protocol.packet_received.assert_called_once_with(mock_packet)


@pytest.mark.asyncio
async def test_gateway_legacy_kwargs_deprecation() -> None:
    """Test that legacy kwargs are gracefully mapped to config objects.

    This ensures backward compatibility for ramses_cc while it transitions
    to using the strict GatewayConfig/EngineConfig DTOs.
    """
    with pytest.warns(
        DeprecationWarning,
        match=r"Initializing Gateway with \*\*kwargs.*is deprecated",
    ):
        gwy = Gateway(
            port_name="/dev/null",
            disable_sending=True,  # Transport-level (EngineConfig) kwarg
            disable_discovery=True,  # RF-level (GatewayConfig) kwarg
            invalid_fake_arg="ignore",  # Unsupported kwarg
        )

    # 1. Verify EngineConfig absorbed the transport kwarg
    assert gwy.config.engine.disable_sending is True
    assert gwy.config.engine.port_name == "/dev/null"

    # 2. Verify GatewayConfig absorbed the RF kwarg
    assert gwy.config.disable_discovery is True

    # 3. Verify unsupported arguments were safely ignored
    assert not hasattr(gwy.config, "invalid_fake_arg")
    assert not hasattr(gwy.config.engine, "invalid_fake_arg")


@pytest.mark.asyncio
async def test_gateway_nested_kwargs_unpacking() -> None:
    """Test that nested kwargs from Home Assistant are correctly unpacked.

    This ensures that the recursive adapter can reach into nested dictionaries
    passed by ramses_cc to extract DTO-level configuration variables.
    """
    nested_kwargs = {
        "ramses_rf": {
            "enforce_known_list": True,
            "nested_unsupported": "ignore",
        },
        "packet_log": {
            "packet_log_retention_days": 7,
        },
    }

    with pytest.warns(DeprecationWarning, match="deprecated"):
        gwy = Gateway(port_name="/dev/null", **nested_kwargs)

    # 1. Verify EngineConfig absorbed the nested transport/filtering kwarg
    assert gwy.config.engine.enforce_known_list is True

    # 2. Verify EngineConfig absorbed the nested dictionary kwarg directly
    # Use PktLogConfigT to satisfy Mypy strict comparison check
    assert gwy.config.engine.packet_log == cast(
        PktLogConfigT, {"packet_log_retention_days": 7}
    )

    # 3. Verify nesting logic did not create phantom attributes
    assert not hasattr(gwy.config, "ramses_rf")
    assert not hasattr(gwy.config.engine, "nested_unsupported")


def _mock_addr(addr_id: str) -> MagicMock:
    """Helper to create a mocked Address object."""
    mock = MagicMock()
    mock.id = addr_id
    return mock


@pytest.mark.asyncio
async def test_get_state_parity() -> None:
    """Test get_state returns expected structure and filters verbs."""
    # Arrange
    gwy = Gateway(port_name="/dev/null")
    gwy.message_store = MagicMock()

    msg_i = MagicMock()
    msg_i.verb = I_
    msg_i.dtm = dt(2023, 1, 1, 12, 0, 0)
    msg_i.src.id = "01:123456"
    msg_i.dst.id = "01:123456"
    msg_i._addrs = (
        _mock_addr("01:123456"),
        _mock_addr("--:------"),
        _mock_addr("01:123456"),
    )
    msg_i.code = Code._1F09
    msg_i.payload = {"temp": 21.0}
    msg_i.raw_frame = " I --- 01:123456 --:------ 01:123456 1F09 003 0004B5"

    msg_rp = MagicMock()
    msg_rp.verb = RP
    msg_rp.dtm = dt(2023, 1, 1, 12, 1, 0)
    msg_rp.src.id = "04:111111"
    msg_rp.dst.id = "01:123456"
    msg_rp._addrs = (
        _mock_addr("04:111111"),
        _mock_addr("01:123456"),
        _mock_addr("01:123456"),
    )
    msg_rp.code = Code._2309
    msg_rp.payload = {"sync": True}
    msg_rp.raw_frame = "RP --- 04:111111 01:123456 04:111111 2309 003 0004B5"

    msg_rq = MagicMock()
    msg_rq.verb = RQ
    msg_rq.dtm = dt(2023, 1, 1, 12, 2, 0)
    msg_rq.src.id = "01:123456"
    msg_rq.dst.id = "04:111111"
    msg_rq._addrs = (
        _mock_addr("01:123456"),
        _mock_addr("04:111111"),
        _mock_addr("04:111111"),
    )
    msg_rq.code = Code._2309
    msg_rq.payload = {}

    gwy.message_store.state_cache = {
        "h1": msg_i,
        "h2": msg_rp,
        "h3": msg_rq,
    }

    # Act
    schema, state = await gwy.get_state()

    # Assert
    assert len(state) == 2

    dtm_i = msg_i.dtm.isoformat(timespec="microseconds")
    dtm_rp = msg_rp.dtm.isoformat(timespec="microseconds")

    assert dtm_i in state
    assert dtm_rp in state

    assert state[dtm_i] == {
        "verb": I_,
        "src": "01:123456",
        "dst": "01:123456",
        "addr1": "01:123456",
        "addr2": "--:------",
        "addr3": "01:123456",
        "code": Code._1F09,
        "payload": {"temp": 21.0},
        "frame": " I --- 01:123456 --:------ 01:123456 1F09 003 0004B5",
    }

    assert state[dtm_rp] == {
        "verb": RP,
        "src": "04:111111",
        "dst": "01:123456",
        "addr1": "04:111111",
        "addr2": "01:123456",
        "addr3": "01:123456",
        "code": Code._2309,
        "payload": {"sync": True},
        "frame": "RP --- 04:111111 01:123456 04:111111 2309 003 0004B5",
    }


@pytest.mark.asyncio
async def test_get_state_frame_key_enables_restore() -> None:
    """Test get_state includes frame key required by Packet.from_dict for warm restart."""
    # Arrange
    gwy = Gateway(port_name="/dev/null")
    gwy.message_store = MagicMock()

    msg = MagicMock()
    msg.verb = I_
    msg.dtm = dt(2023, 1, 1, 12, 0, 0)
    msg.src.id = "01:123456"
    msg.dst.id = "01:123456"
    msg._addrs = (
        _mock_addr("01:123456"),
        _mock_addr("--:------"),
        _mock_addr("01:123456"),
    )
    msg.code = Code._1F09
    msg.payload = {"temp": 21.0}
    msg.raw_frame = " I --- 01:123456 --:------ 01:123456 1F09 003 0004B5"

    gwy.message_store.state_cache = {"h1": msg}

    # Act
    _schema, state = await gwy.get_state()

    dtm_str = msg.dtm.isoformat(timespec="microseconds")
    assert "frame" in state[dtm_str]

    # Assert
    json_roundtrip = json.loads(json.dumps(state))
    packet = Packet.from_dict(dtm_str, json_roundtrip[dtm_str])
    assert packet.code == Code._1F09
    assert (
        packet._frame == " I --- 01:123456 --:------ 01:123456 1F09 003 0004B5"
    )


@pytest.mark.asyncio
async def test_issue_649_polling_schedule_populated() -> None:
    """Verify polling task schedule resolution for FAN devices (Fixes #649)."""
    # Arrange
    mock_gwy = MagicMock()
    mock_gwy.config = MagicMock()
    mock_gwy.config.disable_discovery = False
    mock_gwy.config.known_list = {}
    mock_gwy.config.hgi_id = "18:000000"

    def mock_factory(
        addr: Address, msg: MagicMock, traits: DeviceTraits
    ) -> FilterChange:
        return FilterChange(mock_gwy, addr, traits=traits)

    registry = DeviceRegistry(
        device_filter=MagicMock(),
        config=mock_gwy.config,
        device_factory_cb=mock_factory,
    )

    # Act
    dev = registry.get_device("32:111111")

    # Assert
    schedule = PollingManager.resolve_schedule_for_device(dev)
    assert Code._10D0 in schedule, (
        "10D0 filter poll not scheduled in PollingManager"
    )


# --- Stack & Transport Integration Tests ---

_STACK_GWY_ID = "18:111111"
_STACK_OTH_ID = "18:123456"

_TEST_SUITE_GOOD = {
    "00": {"include_list": {}},
    "01": {
        "enforce_include_list": True,
        "include_list": {_STACK_GWY_ID: {"class": "HGI"}},
    },
    "02": {
        "enforce_include_list": True,
        "include_list": {
            _STACK_GWY_ID: {"class": "HGI"},
            _STACK_OTH_ID: {"class": "HGI"},
        },
    },
}


async def _assert_stack_state(
    protocol: RamsesProtocolT, transport: RamsesTransportT
) -> None:
    port_transport = cast(PortTransport, transport)
    assert (
        port_transport._this_packet
        and port_transport._this_packet.code == Code._PUZZ
    )
    if hasattr(port_transport._this_packet, "addr1"):
        assert port_transport._this_packet.addr1.id == _STACK_GWY_ID
    else:
        assert port_transport._this_packet.src.id == _STACK_GWY_ID
    assert port_transport._prev_packet is None
    assert port_transport.get_extra_info(SZ_ACTIVE_HGI) == _STACK_GWY_ID
    assert port_transport.get_extra_info(SZ_IS_EVOFW3) is True


def _noop_msg_handler(msg: Message) -> None:
    pass


@pytest.mark.xdist_group(name="virt_serial")
@pytest.mark.parametrize("index", _TEST_SUITE_GOOD)
async def test_create_stack_integration(index: str) -> None:
    """Check that Transport calls Protocol.connection_made() correctly."""
    rf = VirtualRf(2, start=True)
    rf.set_gateway(rf.ports[0], _STACK_GWY_ID, fw_type=HgiFwTypes.EVOFW3)

    kwargs = {
        "port_name": rf.ports[0],
        "port_config": {},
        "extra": {"virtual_rf": rf},
    }

    try:
        protocol, transport = await create_stack(
            _noop_msg_handler,
            transport_config=TransportConfig(disable_sending=False),
            **_TEST_SUITE_GOOD[index],
            **kwargs,
        )
        await _assert_stack_state(protocol, transport)
        transport.close()
    finally:
        await rf.stop()


@pytest.mark.asyncio
async def test_gateway_get_state_in_memory() -> None:
    """Verify Gateway.get_state extracts state from in-memory state_cache with 0 disk I/O."""
    # Arrange
    gateway = Gateway("/dev/null", config=GatewayConfig(database_path=None))
    packet = Packet.from_port(
        dt.now(),
        "000  I --- 01:145038 --:------ 01:145038 1F09 003 0007D0",
    )
    msg = Message._from_packet(packet)
    gateway._state_cache[msg.state_header] = msg

    # Act
    schema, packets = await gateway.get_state()

    # Assert
    assert isinstance(schema, dict)
    assert isinstance(packets, dict)
    assert len(packets) == 1
    packet_data = next(iter(packets.values()))
    assert packet_data["code"] == Code._1F09
    assert packet_data["verb"] == I_
    assert packet_data["src"] == "01:145038"


@pytest.mark.asyncio
async def test_msg_handler_skips_topology_for_echo_packets() -> None:
    """Echo packets (our own TXs) must not feed the TopologyBuilder.

    Reproduces the live failure: parameter polls sent with a spoofed
    from_id (e.g. from_id=29:176861, a real REM) are heard back as
    echoes.  Feeding them to the topology handlers made the handler's
    Rule_HVAC_2411_Request_Source_to_DIS promote the REM to DIS
    (issue 1185).
    """
    gateway = Gateway("/dev/null", config=GatewayConfig(database_path=None))

    frame = "RQ --- 29:176861 32:153289 --:------ 2411 003 000001"
    echo_dto = Packet.from_port(
        dt.now(), f"-60 {frame}", is_echo=True
    ).to_dto()
    real_dto = Packet.from_port(dt.now(), f"-60 {frame}").to_dto()

    with patch.object(
        gateway._topology_builder, "consume", new_callable=AsyncMock
    ) as mock_consume:
        # An echo copy of our own spoofed-source request carries no
        # device evidence — the TopologyBuilder must not see it.
        await gateway._msg_handler(echo_dto)
        mock_consume.assert_not_called()

        # The identical frame received as a genuine packet still feeds
        # it.
        await gateway._msg_handler(real_dto)
        mock_consume.assert_called_once()


@pytest.mark.asyncio
async def test_gateway_async_send_raw_command() -> None:
    """Verify Gateway.async_send_raw_command forwards CommandDTO to engine."""
    # Arrange
    gateway = Gateway("/dev/null", config=GatewayConfig(database_path=None))
    mock_packet = MagicMock(spec=Packet)

    command = CommandDTO(
        verb=RQ,
        addr1="18:000730",
        addr2="01:145038",
        addr3="--:------",
        code=Code._10E0,
        payload="00",
    )

    with patch.object(
        gateway._engine, "async_send_cmd", new_callable=AsyncMock
    ) as mock_engine_send:
        mock_engine_send.return_value = mock_packet

        # Act
        result = await gateway.async_send_raw_command(
            command,
            gap_duration=0.05,
            num_repeats=2,
            priority=Priority.HIGH,
            timeout=5.0,
            max_retries=2,
        )

        # Assert
        assert result is mock_packet
        mock_engine_send.assert_awaited_once_with(
            command,
            gap_duration=0.05,
            num_repeats=2,
            priority=Priority.HIGH,
            max_retries=2,
            timeout=5.0,
        )


@pytest.mark.asyncio
async def test_gateway_diagnostics_accessors() -> None:
    """Public diagnostics accessors replace the private reads.

    ``Gateway.config_snapshot()`` and ``Gateway.transport_info`` back the
    ramses_cc diagnostics platform (ramses-rf/ramses_cc issue 1214); the
    private ``_config`` remains as a delegating alias.
    """
    gwy = Gateway("/dev/null", config=GatewayConfig(disable_discovery=True))

    # no transport bound yet
    assert gwy.transport_info == {}

    snapshot = await gwy.config_snapshot()
    assert snapshot[SZ_MAIN_TCS] is None
    assert snapshot[SZ_KNOWN_LIST] == {}
    # the private alias returns the same snapshot
    assert await gwy._config() == snapshot

    transport = cast(
        RamsesTransportT,
        MagicMock(
            get_extra_info=lambda name, default=None: {
                SZ_ACTIVE_HGI: "18:000730",
                "tx_rate": 0.5,
            }.get(name, default)
        ),
    )
    gwy._engine._transport = transport

    info = gwy.transport_info
    assert info["type"] == "MagicMock"
    assert info[SZ_ACTIVE_HGI] == "18:000730"
    assert info["pool_hgi_ids"] is None
    assert info["tx_rate"] == 0.5


async def test_gateway_engine_accessors() -> None:
    """Public engine/device-filter accessors replace private reads.

    ``Gateway.engine`` and ``Gateway.device_filter`` plus the Engine
    properties back the ramses_cc call sites that previously reached
    into ``_engine._transport``/``_include``/``_hgi_id`` and friends.
    """
    gwy = Gateway("/dev/null", config=GatewayConfig(disable_discovery=True))

    assert gwy.engine is gwy._engine
    assert gwy.device_filter is gwy._device_filter

    engine = gwy.engine
    assert engine.transport is None  # not started
    assert engine.hgi_id is None
    assert engine.include_list == []
    assert engine.enforce_known_list is False
    assert engine.packet_log == {}

    assert gwy.device_filter.include_list == []


async def test_include_list_mutators() -> None:
    """add_to_include/remove_from_include mutate the live lists idempotently."""
    gwy = Gateway("/dev/null", config=GatewayConfig(disable_discovery=True))

    for owner in (gwy.engine, gwy.device_filter):
        owner.add_to_include("01:000001")
        owner.add_to_include("01:000001")  # no duplicate
        assert owner.include_list == ["01:000001"]

        owner.remove_from_include("01:000001")
        owner.remove_from_include("01:000001")  # no error
        assert owner.include_list == []


@pytest.mark.asyncio
@pytest.mark.parametrize("locked", [True, False])
async def test_gateway_locked_trait_reaches_topology(locked: bool) -> None:
    """
    Test that the _locked trait is seen by the topology handlers.

    The key is renamed to its native name before it reaches the Gateway.

    :param locked: The value of the _locked trait.
    :returns: None
    """
    # Arrange
    device_id = "37:169161"
    traits = strip_and_map_traits({"_class": "FAN", "_locked": locked})
    gwy = Gateway(
        "/dev/null", config=GatewayConfig(known_list={device_id: traits})
    )
    gwy.device_registry.get_device(device_id)

    # Act
    result = gwy._lookup_device_class(device_id)

    # Assert
    assert result is not None
    assert result["locked"] is locked
