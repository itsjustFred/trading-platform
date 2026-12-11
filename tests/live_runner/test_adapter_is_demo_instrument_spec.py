"""G01 part 2: typed ``is_demo``, ``InstrumentSpec`` and the fail-closed
``NotImplementedError`` rule (improvement-run proposal G01).

``_adapter_is_demo`` used to probe ``paper``/``demo`` attributes by name; it
now reads the declared ``BaseLiveAdapter.is_demo`` property, whose flag name
comes from ``shared.broker_facts``. ``InstrumentSpec`` is the declared
per-instrument grid both real adapters now report. And the four sites that
used to treat "not supported" and "an implementation raised
``NotImplementedError`` by accident" the same now check the override first:
an adapter that cannot say keeps today's answer, while a broken
implementation fails closed instead of being silently trusted.
"""

from __future__ import annotations

import asyncio

import pytest

from live_runner import daemon
from live_runner.alpaca_adapter import AlpacaLiveAdapter
from live_runner.base_adapter import (
    BaseLiveAdapter,
    InstrumentSpec,
    adapter_implements,
    read_adapter_qty_tolerance,
)
from live_runner.ctrader_adapter import CTraderLiveAdapter, SymbolScale
from live_runner.exit_signals import DEFAULT_QTY_TOLERANCE
from live_runner.pre_submit_caps import _adapter_qty_step
from shared.models import LiveDeploymentConfig
from tests.helpers.adapter import FakeLiveAdapter

# ── is_demo ────────────────────────────────────────────────────────────────
#
# The property must answer exactly what the old ``_adapter_is_demo`` probes
# answered: a literal ``True`` on the broker's declared flag, fail closed on
# every uncertainty.


class _DemoFlagAdapter(FakeLiveAdapter):
    """Unknown broker (``broker_name=""``): the documented flag fallback."""

    demo = True


class _PaperFlagAdapter(FakeLiveAdapter):
    paper = True


class _NotDemoAdapter(FakeLiveAdapter):
    demo = False
    paper = False


class _AlpacaPaperAdapter(FakeLiveAdapter):
    broker_name = "alpaca"
    paper = True


class _AlpacaDemoClaimAdapter(FakeLiveAdapter):
    """An alpaca-named adapter claiming ``demo``: the broker's declared flag
    is ``paper`` (``shared.broker_facts``), so the claim does not count."""

    broker_name = "alpaca"
    demo = True


class _CTraderDemoAdapter(FakeLiveAdapter):
    broker_name = "ctrader"
    demo = True


def test_is_demo_fails_closed_when_the_adapter_cannot_say() -> None:
    assert FakeLiveAdapter().is_demo is False
    assert daemon._adapter_is_demo(FakeLiveAdapter()) is False
    assert daemon._adapter_is_demo(_NotDemoAdapter()) is False


def test_is_demo_accepts_a_literal_true_on_either_documented_flag() -> None:
    # Unknown broker: same fallback the old probe used.
    assert daemon._adapter_is_demo(_DemoFlagAdapter()) is True
    assert daemon._adapter_is_demo(_PaperFlagAdapter()) is True


def test_is_demo_uses_the_brokers_declared_flag_name() -> None:
    assert daemon._adapter_is_demo(_AlpacaPaperAdapter()) is True
    assert daemon._adapter_is_demo(_AlpacaDemoClaimAdapter()) is False
    assert daemon._adapter_is_demo(_CTraderDemoAdapter()) is True


def test_is_demo_rejects_non_boolean_flag_values() -> None:
    # Only a literal ``True`` proves demo: a truthy string or number on the
    # flag is a misconfiguration, not proof (fail closed).
    class _TruthyDemo(FakeLiveAdapter):
        demo = "true"

    class _IntPaper(FakeLiveAdapter):
        paper = 1

    assert _TruthyDemo().is_demo is False
    assert _IntPaper().is_demo is False
    assert daemon._adapter_is_demo(_TruthyDemo()) is False
    assert daemon._adapter_is_demo(_IntPaper()) is False


def test_adapter_is_demo_requires_a_literal_true() -> None:
    # ``_adapter_is_demo`` re-checks the property's answer literally: a
    # misbehaving adapter returning a truthy non-bool is still "not demo".
    class _TruthyIsDemo(FakeLiveAdapter):
        is_demo = "yes"

    assert daemon._adapter_is_demo(_TruthyIsDemo()) is False


def test_is_demo_on_the_real_adapters() -> None:
    assert (
        AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True).is_demo is True
    )
    assert (
        AlpacaLiveAdapter(api_key="k", secret_key="s", paper=False).is_demo
        is False
    )

    ctrader = CTraderLiveAdapter.__new__(CTraderLiveAdapter)
    ctrader.demo = True
    assert ctrader.is_demo is True
    ctrader.demo = False
    assert ctrader.is_demo is False


# ── InstrumentSpec ─────────────────────────────────────────────────────────


def test_base_instrument_spec_raises_not_implemented() -> None:
    adapter = FakeLiveAdapter()
    with pytest.raises(NotImplementedError):
        adapter.instrument_spec("AAPL")


def test_alpaca_instrument_spec_reports_the_fractional_share_grid() -> None:
    adapter = AlpacaLiveAdapter(api_key="k", secret_key="s")

    spec = adapter.instrument_spec("AAPL")

    assert spec == InstrumentSpec(qty_step=1e-9, qty_tolerance=0.5e-9)
    # The spec's qty fields are the existing readers' answers, identical by
    # construction.
    assert spec.qty_step == adapter.exit_qty_step("AAPL")
    assert spec.qty_tolerance == adapter.position_qty_tolerance("AAPL")


def _ctrader_adapter_with_scale() -> CTraderLiveAdapter:
    adapter = CTraderLiveAdapter.__new__(CTraderLiveAdapter)
    adapter._symbol_props = {
        "EURUSD": SymbolScale(
            volume_per_qty=1000.0,
            price_digits=5,
            min_volume=1000,
            lot_size=100_000.0,
            step_volume=1,
        )
    }
    return adapter


def test_ctrader_instrument_spec_reports_the_symbol_scale() -> None:
    adapter = _ctrader_adapter_with_scale()

    spec = adapter.instrument_spec("EURUSD")

    assert spec.qty_step == pytest.approx(0.001)
    assert spec.qty_tolerance == pytest.approx(0.0005)
    assert spec.price_tick == pytest.approx(1e-5)
    assert spec.min_qty == pytest.approx(1.0)
    # The spec's qty fields are the existing readers' answers.
    assert spec.qty_step == adapter.exit_qty_step("EURUSD")
    assert spec.qty_tolerance == adapter.position_qty_tolerance("EURUSD")


# ── read_adapter_qty_tolerance: the one shared reader ──────────────────────


def test_read_adapter_qty_tolerance_classifies_the_three_outcomes() -> None:
    unsupported = read_adapter_qty_tolerance(FakeLiveAdapter(), "AAPL")
    assert unsupported.status == "unsupported"

    class _Reporting(FakeLiveAdapter):
        def position_qty_tolerance(self, symbol: str) -> float:
            return 0.25

    reported = read_adapter_qty_tolerance(_Reporting(), "AAPL")
    assert reported.status == "reported"
    assert reported.raw == 0.25

    class _Broken(FakeLiveAdapter):
        def position_qty_tolerance(self, symbol: str) -> float:
            raise RuntimeError("scale unreadable")

    errored = read_adapter_qty_tolerance(_Broken(), "AAPL")
    assert errored.status == "error"
    assert isinstance(errored.error, RuntimeError)


# ── adapter_implements takes the base function ────────────────────────────


def test_adapter_implements_takes_the_base_function() -> None:
    assert adapter_implements(FakeLiveAdapter(), BaseLiveAdapter.get_positions) is False

    class _Positions(FakeLiveAdapter):
        async def get_positions(self):
            return []

    assert adapter_implements(_Positions(), BaseLiveAdapter.get_positions) is True

    # ``disconnect`` is required surface: the fake implements it, so the probe
    # must say so (it used to pin the old "missing means unsupported" answer).
    assert adapter_implements(FakeLiveAdapter(), BaseLiveAdapter.disconnect) is True


def test_adapter_implements_rejects_a_non_function_member() -> None:
    with pytest.raises(TypeError, match="expects a BaseLiveAdapter method"):
        adapter_implements(FakeLiveAdapter(), BaseLiveAdapter.is_demo)  # type: ignore[arg-type]


# ── N1: an implementation raising NotImplementedError fails closed ────────
#
# Each of these pins BOTH paths: the base default ("cannot say", today's
# answer) and a real override that raises ``NotImplementedError`` anyway
# (a contract violation that must not be read as "unsupported").


def _deployment() -> LiveDeploymentConfig:
    return LiveDeploymentConfig(
        strategy_name="ramjet-live",
        account_id="acct-1",
        symbols=["AAPL"],
        timeframe="5m",
    )


def test_round_exit_qty_leaves_qty_unrounded_when_the_adapter_cannot_say() -> None:
    # Base default: no step known -> the adapter's own submit conversion
    # floors, exactly as before.
    assert (
        daemon._round_exit_qty_to_adapter_step(FakeLiveAdapter(), "AAPL", 1.5)
        == 1.5
    )


def test_round_exit_qty_floors_to_a_reported_step() -> None:
    class _StepAdapter(FakeLiveAdapter):
        def exit_qty_step(self, symbol: str) -> float:
            return 1.0

    assert (
        daemon._round_exit_qty_to_adapter_step(_StepAdapter(), "AAPL", 1.5)
        == 1.0
    )


def test_round_exit_qty_refuses_a_boolean_step() -> None:
    # ``float(True)`` is ``1.0`` — a boolean step would floor every exit to
    # whole units. The exit side refuses (unlike the entry side, which
    # degrades to "no pre-floor"): this floor IS the step application, so
    # there is no safe degradation (pre-mortem on #601).
    class _BoolStepAdapter(FakeLiveAdapter):
        def exit_qty_step(self, symbol: str) -> float:
            return True  # type: ignore[return-value]

    with pytest.raises(ValueError, match="quantity step"):
        daemon._round_exit_qty_to_adapter_step(_BoolStepAdapter(), "AAPL", 1.5)


def test_round_exit_qty_refuses_a_step_reader_that_raises_not_implemented() -> None:
    class _BrokenStepAdapter(FakeLiveAdapter):
        def exit_qty_step(self, symbol: str) -> float:
            raise NotImplementedError("scale lookup is broken")

    adapter = _BrokenStepAdapter()
    # Before the fix this returned the UNROUNDED qty, submitting an exit the
    # instrument grid cannot represent.
    with pytest.raises(NotImplementedError):
        daemon._round_exit_qty_to_adapter_step(adapter, "AAPL", 1.5)


def test_position_qty_tolerance_uses_the_strict_default_when_unsupported() -> None:
    # An unknown precision must never widen a position match: the strict
    # default, not 0.0, is the fail-closed answer.
    assert (
        daemon._position_qty_tolerance(FakeLiveAdapter(), "AAPL")
        == DEFAULT_QTY_TOLERANCE
    )


def test_position_qty_tolerance_uses_the_strict_default_on_adapter_error() -> None:
    class _BrokenTolerance(FakeLiveAdapter):
        def position_qty_tolerance(self, symbol: str) -> float:
            raise RuntimeError("scale unreadable")

    adapter = _BrokenTolerance()
    assert (
        daemon._position_qty_tolerance(adapter, "AAPL") == DEFAULT_QTY_TOLERANCE
    )


def test_position_qty_tolerance_returns_a_reported_value() -> None:
    class _Reporting(FakeLiveAdapter):
        def position_qty_tolerance(self, symbol: str) -> float:
            return 0.25

    adapter = _Reporting()
    assert daemon._position_qty_tolerance(adapter, "AAPL") == 0.25


def test_position_qty_tolerance_sanitizes_unusable_raw_values() -> None:
    # NaN, infinity and negative precisions are unusable: they must fall back
    # to the strict default, never widen a position match.
    class _BadTolerance(FakeLiveAdapter):
        raw: float = 0.0

        def position_qty_tolerance(self, symbol: str) -> float:
            return self.raw

    for bad in (float("nan"), float("inf"), -1.0):
        adapter = _BadTolerance()
        adapter.raw = bad
        assert (
            daemon._position_qty_tolerance(adapter, "AAPL")
            == DEFAULT_QTY_TOLERANCE
        )


def test_adapter_qty_step_is_none_when_the_adapter_cannot_say() -> None:
    assert _adapter_qty_step(FakeLiveAdapter(), "AAPL") is None


def test_adapter_qty_step_returns_a_reported_step() -> None:
    class _StepAdapter(FakeLiveAdapter):
        def exit_qty_step(self, symbol: str) -> float:
            return 0.5

    assert _adapter_qty_step(_StepAdapter(), "AAPL") == 0.5


def test_adapter_qty_step_refuses_a_step_reader_that_raises_not_implemented() -> None:
    class _BrokenStepAdapter(FakeLiveAdapter):
        def exit_qty_step(self, symbol: str) -> float:
            raise NotImplementedError("scale lookup is broken")

    adapter = _BrokenStepAdapter()
    # Before the fix this returned None, silently skipping the step floor.
    with pytest.raises(NotImplementedError):
        _adapter_qty_step(adapter, "AAPL")


def test_disconnect_adapter_without_disconnect_is_a_failed_phase() -> None:
    # ``disconnect`` is abstract on ``BaseLiveAdapter``, so only a duck-typed
    # adapter can reach this branch - and a session that cannot be closed is
    # not a clean stop: before the fix this returned True.
    class _NoDisconnect:
        pass

    assert (
        asyncio.run(
            daemon.disconnect_adapter(
                _NoDisconnect(),  # type: ignore[arg-type]
                account_id="acct-1",
                reason="test",
            )
        )
        is False
    )


def test_disconnect_adapter_reports_a_real_disconnect_success() -> None:
    assert (
        asyncio.run(
            daemon.disconnect_adapter(
                FakeLiveAdapter(), account_id="acct-1", reason="test"
            )
        )
        is True
    )


def test_disconnect_adapter_counts_a_raising_implementation_as_failed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _BrokenDisconnectAdapter(FakeLiveAdapter):
        async def disconnect(self) -> None:
            raise NotImplementedError("socket close is broken")

    # Before the fix this returned True - a failed disconnect counted as a
    # clean one. It must report the failed phase instead, and a
    # NotImplementedError is a contract violation, so it alerts at ERROR like
    # the missing-method branch - not the WARNING a transient failure gets.
    import logging

    with caplog.at_level(logging.DEBUG):
        assert (
            asyncio.run(
                daemon.disconnect_adapter(
                    _BrokenDisconnectAdapter(), account_id="acct-1", reason="test"
                )
            )
            is False
        )
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors
    assert "cannot be verified closed" in errors[0].getMessage()


def test_disconnect_adapter_keeps_a_transient_failure_at_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _FlakyDisconnectAdapter(FakeLiveAdapter):
        async def disconnect(self) -> None:
            raise RuntimeError("socket reset")

    import logging

    with caplog.at_level(logging.DEBUG):
        assert (
            asyncio.run(
                daemon.disconnect_adapter(
                    _FlakyDisconnectAdapter(), account_id="acct-1", reason="test"
                )
            )
            is False
        )
    warnings = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and "disconnect failed" in r.getMessage()
    ]
    assert warnings, "a transient disconnect failure stays a WARNING"


def test_broker_exposure_estimate_leaves_caps_unbound_when_unsupported() -> None:
    count, exposure = asyncio.run(
        daemon._broker_exposure_estimate(FakeLiveAdapter(), _deployment())
    )
    assert count is None
    assert exposure == 0.0


def test_broker_exposure_estimate_refuses_a_positions_reader_that_raises() -> None:
    class _BrokenPositionsAdapter(FakeLiveAdapter):
        async def get_positions(self):
            raise NotImplementedError("position read is broken")

    adapter = _BrokenPositionsAdapter()
    deployment = _deployment()
    # Before the fix this returned (None, 0.0), unbinding max_positions and
    # max_total_exposure for an adapter that claimed the capability.
    with pytest.raises(NotImplementedError):
        asyncio.run(daemon._broker_exposure_estimate(adapter, deployment))
