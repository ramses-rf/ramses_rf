"""Tests for the unknown 2411 fan parameter discovery channel.

Covers ``quirks.report_unknown_fan_param``: unmapped parameter IDs
produce exactly one WARNING per (device, parameter) with the context
needed to extend the vendor tables; mapped IDs stay silent.
"""

import logging

import pytest

from ramses_rf import quirks
from ramses_rf.strategies.meltem import MeltemStrategy
from ramses_rf.strategies.orcon import OrconStrategy


@pytest.fixture(autouse=True)
def _clear_reported() -> None:
    quirks._reported_unknown_params.clear()


def _payload(param: str = "EE") -> dict:
    return {
        "parameter": param,
        "value": 1.0,
        "min_value": 0.0,
        "max_value": 10.0,
        "precision": 1,
    }


class TestUnknownParamReporting:
    def test_unknown_param_logs_once_with_context(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="ramses_rf.quirks"):
            quirks.report_unknown_fan_param(
                "32:000001", "VMD-15RMS64", OrconStrategy(), _payload("EE")
            )
            quirks.report_unknown_fan_param(
                "32:000001", "VMD-15RMS64", OrconStrategy(), _payload("EE")
            )
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        msg = warnings[0].getMessage()
        assert "32:000001" in msg
        assert "EE" in msg
        assert "VMD-15RMS64" in msg
        assert "orcon" in msg
        assert "ramses_cc/issues" in msg

    def test_known_param_is_silent(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        # 4E is a base-table entry (present in the orcon vendor table)
        with caplog.at_level(logging.WARNING, logger="ramses_rf.quirks"):
            quirks.report_unknown_fan_param(
                "32:000001", None, OrconStrategy(), _payload("4E")
            )
        assert not [r for r in caplog.records if r.levelno == logging.WARNING]

    def test_vendor_overlay_entry_is_silent(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Meltem Kennzahlen replace the base table wholesale — they
        # must not count as unknown for a meltem-strategy device even
        # where the ID is absent from the base table.
        from ramses_rf.models.hvac_schemas import (
            _2411_PARAMS_MELTEM,
            _2411_PARAMS_SCHEMA,
        )

        meltem_only = next(
            k for k in _2411_PARAMS_MELTEM if k not in _2411_PARAMS_SCHEMA
        )
        with caplog.at_level(logging.WARNING, logger="ramses_rf.quirks"):
            quirks.report_unknown_fan_param(
                "32:000002", "M-WRG", MeltemStrategy(), _payload(meltem_only)
            )
        assert not [r for r in caplog.records if r.levelno == logging.WARNING]

    def test_base_entry_unknown_for_vendor_reports(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The vendor table is authoritative when a strategy is carried:
        # a base-only ID absent from meltem's table is unknown *for
        # meltem* — exactly the evidence wanted for new models.  Skip
        # when meltem's overlay is pure-rename (no deletions) since then
        # every base ID remains valid.
        base_only = "75"  # orcon bypass param, not a Meltem Kennzahl
        if base_only in MeltemStrategy().fan_params:
            pytest.skip("meltem table currently admits all base IDs")
        with caplog.at_level(logging.WARNING, logger="ramses_rf.quirks"):
            quirks.report_unknown_fan_param(
                "32:000002", "M-WRG", MeltemStrategy(), _payload(base_only)
            )
        assert (
            len([r for r in caplog.records if r.levelno == logging.WARNING])
            == 1
        )

    def test_no_strategy_falls_back_to_base_table(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="ramses_rf.quirks"):
            quirks.report_unknown_fan_param(
                "32:000003", None, None, _payload("4E")
            )
            quirks.report_unknown_fan_param(
                "32:000003", None, None, _payload("EE")
            )
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "EE" in warnings[0].getMessage()
        assert "orcon (default)" in warnings[0].getMessage()

    def test_poll_request_echo_skipped(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        # 3-byte RQ payloads decode to {parameter, description} only —
        # no value to learn from, must not report.
        with caplog.at_level(logging.WARNING, logger="ramses_rf.quirks"):
            quirks.report_unknown_fan_param(
                "32:000001",
                None,
                OrconStrategy(),
                {"parameter": "EE", "description": "EE"},
            )
        assert not [r for r in caplog.records if r.levelno == logging.WARNING]

    def test_once_keyed_per_device(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="ramses_rf.quirks"):
            quirks.report_unknown_fan_param(
                "32:000001", None, None, _payload("EE")
            )
            quirks.report_unknown_fan_param(
                "32:000009", None, None, _payload("EE")
            )
        assert (
            len([r for r in caplog.records if r.levelno == logging.WARNING])
            == 2
        )
