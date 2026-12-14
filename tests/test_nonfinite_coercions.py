"""(#601) money-path ``float()`` fallbacks must not coerce non-finite or malformed values.

Every entry point parametrized here used to accept (or silently degrade on)
booleans, non-finite numbers, numeric strings where none were meant, or
non-positive distances — turning a malformed signal/payload/broker value into
a size, a stop or a fill instead of a refusal. Live-path refusals raise
``ValueError`` naming the field; backtest engines raise.
"""

from __future__ import annotations

import asyncio
import math
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from live_runner import daemon
from live_runner.exit_signals import ExitInstruction, resolve_exit_order
from live_runner.pre_submit_caps import _safe_used_margin, safe_max_leverage
from live_runner.trailing_stops import (
    LiveTrailingStopManager,
    _position_qty,
    _TrailingFailure,
)
from risk.engine import RiskEngine
from risk.models import TradeSignal
from runner.engine import Order, OrderType, Position
from runner.engines.contract import usable_exit_price
from runner.engines.signal_replay_adapter import ReplaySignal, SignalReplayAdapter
from shared.money import is_bool_value

NAN = float("nan")
INF = float("inf")
NINF = float("-inf")

#: Values that must never size, stop or fill anything. ``0``/``-1`` are only
#: invalid where the field requires a positive number — the parametrized
#: cases below pick the right list per field.
BAD_ANY = [NAN, INF, NINF, True, np.bool_(True), "abc"]
BAD_POSITIVE = [NAN, INF, NINF, True, np.bool_(True), "abc", 0.0, -1.0]


def test_is_bool_value_covers_arrow_backed_dtype() -> None:
    """``bool[pyarrow]`` is a boolean dtype too: the name-prefix check must
    catch it, not just the exact ``bool``/``boolean`` spellings (pre-mortem
    finding on the single money-path boolean gate)."""
    arrow_bool = pd.array([True, False], dtype="bool[pyarrow]")
    assert is_bool_value(arrow_bool)
    assert is_bool_value(pd.Series(arrow_bool))
    assert not is_bool_value(1.0)
    assert not is_bool_value("true")


def test_is_bool_value_rejects_lookalike_dtype_names() -> None:
    """The dtype-name gate is exact ``bool``/``boolean`` plus the
    ``bool[...]`` bracket form — a dtype merely *named* like a bool must
    not be swept into the money-path refusal set (pre-mortem minor)."""
    lookalike = SimpleNamespace(dtype=SimpleNamespace(name="boolish"))
    assert not is_bool_value(lookalike)
    arrow_bool = SimpleNamespace(dtype=SimpleNamespace(name="bool[pyarrow]"))
    assert is_bool_value(arrow_bool)


def _trade_signal(**metadata) -> TradeSignal:
    return TradeSignal(
        action="buy",
        symbol="EURUSD",
        entry_price=100.0,
        stop_loss=None,
        take_profit=105.0,
        timeframe="1h",
        metadata={"current_positions": 0, **metadata},
    )


# ── risk.engine: fallback stop distance / ATR / trailing market price ────────


class TestFallbackStopDistance:
    """``fallback_stop`` is the one protective-fallback computation (G03)."""

    @pytest.fixture
    def engine(self) -> RiskEngine:
        return RiskEngine()

    @pytest.mark.parametrize("bad", [INF, NINF, True, np.bool_(True), "abc"])
    def test_bad_stop_distance_is_refused_not_fallen_back(
        self, engine: RiskEngine, bad: object
    ) -> None:
        """A boolean, unparseable or infinite ``stop_distance`` must raise,
        never degrade to the ATR/percent fallback — that fallback is a
        guessed stop."""
        with pytest.raises(ValueError, match="stop_distance"):
            engine.fallback_stop(
                action="buy", entry_price=100.0, stop_distance=bad
            )

    @pytest.mark.parametrize("absent", [NAN, 0.0, -1.0])
    def test_nonpositive_or_nan_stop_distance_is_absent(
        self, engine: RiskEngine, absent: object
    ) -> None:
        """``<= 0`` and NaN keep the long-standing ``> 0``-gate "no distance"
        idiom — shipped strategies emit ``0.0`` on zero-ATR bars, and the
        ATR/percent fallback there is documented behaviour, not a guessed
        stop (pre-mortem on #601)."""
        assert engine.fallback_stop(
            action="buy", entry_price=100.0, stop_distance=absent
        ) == pytest.approx(
            engine.fallback_stop(action="buy", entry_price=100.0)
        )

    @pytest.mark.parametrize("bad", BAD_POSITIVE)
    def test_bad_atr_is_refused(
        self, engine: RiskEngine, bad: object
    ) -> None:
        """``float(True)`` is ``1.0``: a boolean ATR used to size on a
        fabricated 1.0 * multiplier distance."""
        with pytest.raises(ValueError, match=r"[Aa][Tt][Rr]"):
            engine.fallback_stop(action="buy", entry_price=100.0, atr=bad)

    @pytest.mark.parametrize("bad", BAD_POSITIVE)
    def test_bad_sizing_atr_metadata_is_refused(
        self, engine: RiskEngine, bad: object
    ) -> None:
        """The live path forwards payload ``metadata['atr']`` verbatim — a
        boolean there must refuse the order, not become distance 1.0."""
        signal = _trade_signal(atr=bad)
        with pytest.raises(ValueError):
            engine.calculate_position_size(
                signal=signal,
                account_balance=10_000.0,
                pip_value=1.0,
                current_exposure=0.0,
            )

    def test_numeric_string_distance_still_parses(
        self, engine: RiskEngine
    ) -> None:
        """``float()`` has always parsed numeric strings on this path; that
        acceptance is unchanged and pinned here."""
        stop = engine.fallback_stop(
            action="buy", entry_price=100.0, stop_distance="2.5"
        )
        assert stop == pytest.approx(97.5)

    def test_numeric_string_atr_still_parses(
        self, engine: RiskEngine
    ) -> None:
        stop = engine.fallback_stop(action="buy", entry_price=100.0, atr="1.5")
        assert stop == pytest.approx(100.0 - 1.5 * 2.0)


@pytest.mark.parametrize(
    "bad", [True, False, np.bool_(True), np.bool_(False)]
)
def test_current_positions_metadata_boolean_is_refused(bad: object) -> None:
    """``current_positions`` feeds the ``max_positions`` gate: a boolean —
    including the falsy spellings ``False or 0`` would normalise to ``0``
    before the check — must refuse, not under-count positions and size an
    order beyond the cap (pre-mortem on #601)."""
    engine = RiskEngine()
    signal = _trade_signal(current_positions=bad)
    with pytest.raises(ValueError, match="current_positions"):
        engine.calculate_position_size(
            signal=signal,
            account_balance=10_000.0,
            pip_value=1.0,
            current_exposure=0.0,
        )


class TestApplyTrailingStopPrice:
    """``market_price`` feeds the trailing arithmetic directly."""

    @pytest.fixture
    def engine(self) -> RiskEngine:
        return RiskEngine()

    def _signal(self) -> TradeSignal:
        signal = _trade_signal(
            trailing_sl_config={"mode": "percent", "percent": 0.02}
        )
        signal.stop_loss = 98.0
        return signal

    @pytest.mark.parametrize("bad", BAD_POSITIVE)
    def test_bad_market_price_is_refused(
        self, engine: RiskEngine, bad: object
    ) -> None:
        signal = self._signal()
        with pytest.raises(ValueError, match="market_price"):
            engine.apply_trailing_stop(signal, market_price=bad)

    @pytest.mark.parametrize("bad", [NAN, INF, NINF, True, np.bool_(True), "abc"])
    def test_bad_market_price_no_trailing_config(
        self, engine: RiskEngine, bad: object
    ) -> None:
        """The price is validated before the trailing config is even read:
        a malformed quote must not reach the arithmetic on any mode."""
        signal = _trade_signal()
        with pytest.raises(ValueError, match="market_price"):
            engine.apply_trailing_stop(signal, market_price=bad)


# ── signal replay: payload SL/TP/entry coercion ──────────────────────────────


def _payload(**overrides) -> dict:
    payload = {
        "timestamp": "2026-01-01T00:00:00Z",
        "symbol": "AAPL",
        "action": "buy",
        "entry_price": 100.0,
    }
    payload.update(overrides)
    return payload


@pytest.mark.parametrize("field", ["stop_loss", "take_profit"])
@pytest.mark.parametrize("bad", BAD_POSITIVE)
def test_replay_payload_level_is_refused(field: str, bad: object) -> None:
    """``_to_optional_price`` used to map NaN to "absent" (a guessed fallback
    stop) and ``float(True)`` to 1.0 — both now refuse the payload."""
    payload = _payload(**{field: bad})
    with pytest.raises(ValueError):
        ReplaySignal.from_payload(payload)


@pytest.mark.parametrize("bad", BAD_POSITIVE)
def test_replay_payload_entry_price_is_refused(bad: object) -> None:
    payload = _payload(entry_price=bad)
    with pytest.raises(ValueError):
        ReplaySignal.from_payload(payload)


def test_replay_payload_absent_levels_still_work() -> None:
    signal = ReplaySignal.from_payload(_payload(stop_loss=None, take_profit=None))
    assert signal.stop_loss is None
    assert signal.take_profit is None


# ── native engine: stop_distance, sizing hints, ATR column, exit_price ───────


def _native_engine():
    from runner.engine import TradeEngine
    from runner.engines.base import BacktestConfig

    config = BacktestConfig(
        strategy_name="test",
        symbols=["EURUSD"],
        timeframe="1m",
        start_date="2024-01-01",
        end_date="2024-01-02",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        parameters={"fees": "zero", "slippage": "none"},
    )
    return TradeEngine(config, symbol="EURUSD")


def _signal_row(**overrides) -> pd.Series:
    row = {
        "close": 100.0,
        "timestamp": pd.Timestamp("2024-01-01", tz="UTC"),
        "take_profit": 110.0,
    }
    row.update(overrides)
    return pd.Series(row)


@pytest.mark.parametrize("bad", [INF, NINF, "abc", True, np.bool_(True)])
def test_native_engine_bad_stop_distance_is_refused(bad: object) -> None:
    """inf/-inf used to act as a real distance and ``float(True)`` became a
    1.0 distance; every unreadable or non-finite distance refuses the
    order."""
    engine = _native_engine()
    row = _signal_row(stop_distance=bad)
    with pytest.raises(ValueError, match="stop_distance"):
        engine._create_order(row, 0, "LONG")


@pytest.mark.parametrize("absent", [NAN, 0.0, -1.0])
def test_native_engine_nonpositive_stop_distance_is_absent(absent: object) -> None:
    """``<= 0`` is the documented "no distance" idiom (the same ``> 0`` gate
    every sizing branch uses): shipped strategies emit ``0.0`` on
    zero-ATR bars, so the order proceeds on the signal's own levels rather
    than aborting the run (pre-mortem on #601)."""
    engine = _native_engine()
    engine._create_order(_signal_row(stop_distance=absent), 0, "LONG")
    assert len(engine.pending_orders) == 1


@pytest.mark.parametrize("nan_cell", [NAN, "nan", Decimal("NaN")])
def test_native_engine_nan_stop_distance_is_absent(nan_cell: object) -> None:
    """A NaN cell is pandas' missing marker — "no distance on this bar",
    exactly like a missing stop_loss; it must not refuse the order. Every
    spelling that ``float()`` reads as NaN counts: ``_entry_signal_raw``
    only filters ``pd.isna`` cells, so "nan"/``Decimal("NaN")`` arrive as
    raw values (pre-mortem on #601)."""
    engine = _native_engine()
    engine._create_order(_signal_row(stop_distance=nan_cell), 0, "LONG")
    assert len(engine.pending_orders) == 1


@pytest.mark.parametrize(
    "value",
    [
        None, NAN, "nan", Decimal("NaN"), pd.NA, pd.NaT,
        0.0, -1.0, 2.5, INF, NINF, True, np.bool_(True), "abc",
    ],
)
def test_stop_distance_rule_is_single_sourced_across_engines(
    value: object,
) -> None:
    """``shared.money.parse_optional_distance`` is the one absent-vs-refuse rule:
    the risk engine's ``fallback_stop`` and the native engine's
    ``_entry_signal_distance`` must reach the same verdict on the same
    input — they already drifted once inside this PR (pre-mortem BLOCK)."""
    from runner.engine import TradeEngine

    engine_raised = False
    try:
        engine_distance = TradeEngine._entry_signal_distance(
            _signal_row(stop_distance=value), "stop_distance"
        )
    except ValueError:
        engine_raised = True
        engine_distance = None

    risk_engine = RiskEngine()
    risk_raised = False
    try:
        risk_engine.fallback_stop(
            action="buy", entry_price=100.0, stop_distance=value
        )
    except ValueError:
        risk_raised = True

    assert engine_raised == risk_raised, (
        f"stop_distance={value!r}: engine raised={engine_raised}, "
        f"risk raised={risk_raised}"
    )
    if not engine_raised:
        # Every non-raising input must resolve to the same distance the
        # shared rule yields: the usable value itself, or "absent" (None)
        # for missing/NaN/non-positive cells — not just the 2.5 case.
        # ``isinstance`` keeps ``pd.NA == 2.5`` (which returns ``pd.NA``,
        # not a bool) out of the comparison; bools never reach this branch
        # (they raise above) and ``np.bool_`` is not an int/float instance.
        expected = (
            float(value)
            if isinstance(value, (int, float)) and float(value) == 2.5
            else None
        )
        assert engine_distance == expected, (
            f"stop_distance={value!r}: resolved distance "
            f"{engine_distance!r}"
        )
        # The risk side resolves the same distance through
        # ``_fallback_stop_distance`` when a distance is present; for an
        # absent cell it substitutes its documented percent fallback —
        # that substitution IS the risk engine's job, so only the
        # present-distance verdicts must match (code-review on #601).
        risk_distance = risk_engine._fallback_stop_distance(
            entry_price=100.0, stop_distance=value
        )
        if expected is not None:
            assert risk_distance == expected, (
                f"stop_distance={value!r}: risk distance {risk_distance!r}"
            )
        else:
            assert risk_distance == pytest.approx(
                100.0 * risk_engine.config.fallback_stop_pct
            )


def _engine_with_atr_column():
    engine = _native_engine()
    engine._signals_frame = pd.DataFrame({"atr": [2.0]})
    return engine


@pytest.mark.parametrize("zero_cell", [0.0, "0.0", -1.0])
def test_native_engine_nonpositive_stop_distance_does_not_arm_atr_fallback(
    zero_cell: object,
) -> None:
    """A *present* ``<= 0`` ``stop_distance`` is "no distance", not "absent":
    the ATR-column fallback must stay off exactly like the pre-#601
    ``is not None`` gate — only a missing/NaN cell arms it, and the raw and
    parsed reads must agree on every spelling (pre-mortem on #601)."""
    engine = _engine_with_atr_column()
    engine._create_order(_signal_row(stop_distance=zero_cell, atr=2.0), 0, "LONG")
    assert getattr(engine.pending_orders[0], "_atr_sizing_distance", None) is None


@pytest.mark.parametrize("absent_cell", [None, NAN, "nan", Decimal("NaN"), pd.NA, pd.NaT])
def test_native_engine_absent_stop_distance_arms_atr_fallback(
    absent_cell: object,
) -> None:
    """A truly absent ``stop_distance`` cell still arms the ``atr*``
    sizing-distance fallback (vectorbt parity, #484) — including the
    NaN spellings ``parse_optional_distance`` normalizes to absent but
    ``_entry_signal_raw`` does not (pre-mortem on #601)."""
    engine = _engine_with_atr_column()
    engine._create_order(_signal_row(stop_distance=absent_cell, atr=2.0), 0, "LONG")
    assert getattr(engine.pending_orders[0], "_atr_sizing_distance", None) == pytest.approx(2.0)


@pytest.mark.parametrize(
    "bad", ["abc", INF, NINF, 0.0, -1.0, True, np.bool_(True)]
)
def test_native_engine_unusable_sizing_stop_hint_is_refused(bad: object) -> None:
    """An unparseable sizing-only stop used to degrade to "no hint" and size
    on the fallback stop — a guessed distance."""
    engine = _native_engine()
    row = _signal_row(sizing_sl_price=bad)
    with pytest.raises(ValueError, match="sizing_sl_price"):
        engine._create_order(row, 0, "LONG")


def test_native_engine_nan_sizing_stop_hint_is_absent() -> None:
    engine = _native_engine()
    engine._create_order(_signal_row(sizing_sl_price=NAN), 0, "LONG")
    assert len(engine.pending_orders) == 1


@pytest.mark.parametrize("bad", [True, False, np.bool_(True), np.bool_(False)])
def test_native_engine_boolean_bar_close_is_refused(bad: object) -> None:
    """``entry_price = float(row["close"])`` used to turn ``True`` into a
    1.0-priced order — a valid positive float to every downstream check."""
    engine = _native_engine()
    row = _signal_row(close=bad)
    with pytest.raises(ValueError, match="close"):
        engine._create_order(row, 0, "LONG")


@pytest.mark.parametrize("bad", [True, np.bool_(True), "abc"])
def test_native_engine_boolean_atr_column_is_refused(bad: object) -> None:
    """The ``atr*`` sizing-distance column: ``float(True)`` is 1.0."""
    engine = _native_engine()
    engine._signals_frame = pd.DataFrame({"atr": [1.0]})
    row = _signal_row(atr=bad)
    with pytest.raises(ValueError, match=r"[Aa][Tt][Rr]"):
        engine._atr_sizing_distance(row)


@pytest.mark.parametrize("bad", [NAN, INF, NINF, 0.0, -1.0])
def test_native_engine_atr_column_nonpositive_or_nonfinite(bad: object) -> None:
    """NaN stays "no distance" (vectorbt parity); other unusable values raise."""
    engine = _native_engine()
    engine._signals_frame = pd.DataFrame({"atr": [1.0]})
    row = _signal_row(atr=bad)
    if math.isnan(bad):
        assert engine._atr_sizing_distance(row) is None
    else:
        with pytest.raises(ValueError, match=r"[Aa][Tt][Rr]"):
            engine._atr_sizing_distance(row)


@pytest.mark.parametrize("bad", [True, np.bool_(True)])
def test_usable_exit_price_refuses_boolean(bad: object) -> None:
    """``exit_order_type='level'`` + ``exit_price=True`` used to fill at 1.0."""
    with pytest.raises(ValueError, match="boolean"):
        usable_exit_price(bad)


@pytest.mark.parametrize("bad", [NAN, INF, NINF, "abc", 0.0, -1.0])
def test_usable_exit_price_unusable_numeric_still_absent(bad: object) -> None:
    """Unusable *numeric* readings keep the documented market-fill fallback —
    only the boolean coercion is a refusal (same asymmetry as TP levels)."""
    assert usable_exit_price(bad) is None


# ── exit sizing: broker position qty ─────────────────────────────────────────


@pytest.mark.parametrize("bad", [True, False, np.bool_(True)])
def test_exit_order_refuses_boolean_broker_qty(bad: object) -> None:
    """``float(True)`` is 1.0: a boolean broker qty used to size a real close."""
    instruction = ExitInstruction(fraction=1.0)
    with pytest.raises(ValueError, match="quantity"):
        resolve_exit_order(
            symbol="AAPL",
            ledger_qty=10.0,
            broker_positions=[{"symbol": "AAPL", "qty": bad}],
            instruction=instruction,
        )


# ── trailing stops: broker qty / bar close / entry placeholder ───────────────


@pytest.mark.parametrize("bad", [True, False, np.bool_(True)])
def test_position_qty_refuses_boolean(bad: object) -> None:
    with pytest.raises(_TrailingFailure):
        _position_qty({"qty": bad})


@pytest.mark.parametrize("bad", [True, np.bool_(True), INF, NINF, "abc"])
def test_new_closed_bars_skips_bad_close(bad: object) -> None:
    """An unusable close skips that bar and reports it — it must not fail
    the whole walk, or one corrupt bar stops the trail on every later bar
    and re-fails every pass while it stays the newest closed bar
    (pre-mortem on #601)."""
    opened = datetime(2024, 1, 1, 0, 0, tzinfo=timezone.utc)
    frame = pd.DataFrame(
        {
            "timestamp": [opened],
            "close": pd.Series([bad], dtype=object),
        }
    )
    bar_length = timedelta(minutes=1)
    moment = opened + timedelta(minutes=2)
    entered_at = opened - timedelta(minutes=1)
    bars, unusable = LiveTrailingStopManager._new_closed_bars(
        frame,
        bar_length=bar_length,
        moment=moment,
        entered_at=entered_at,
        after=None,
    )
    assert bars == []
    assert unusable == [(opened, bad)]


def test_new_closed_bars_trails_past_a_bad_close() -> None:
    """Good bars around a corrupt one still feed the trail."""
    opened = datetime(2024, 1, 1, 0, 0, tzinfo=timezone.utc)
    frame = pd.DataFrame(
        {
            "timestamp": [
                opened,
                opened + timedelta(minutes=1),
                opened + timedelta(minutes=2),
            ],
            "close": pd.Series([100.0, "abc", 102.0], dtype=object),
        }
    )
    bars, unusable = LiveTrailingStopManager._new_closed_bars(
        frame,
        bar_length=timedelta(minutes=1),
        moment=opened + timedelta(minutes=4),
        entered_at=opened - timedelta(minutes=1),
        after=None,
    )
    assert bars == [
        (opened, 100.0),
        (opened + timedelta(minutes=2), 102.0),
    ]
    assert [raw for _, raw in unusable] == ["abc"]


# ── broker reconciliation: persisted signal qty metadata ────────────────────


@pytest.mark.parametrize("bad", [True, np.bool_(True), np.bool_(False)])
def test_requested_qty_metadata_refuses_numpy_bool(bad: object) -> None:
    """``_positive_qty_metadata_value`` used ``isinstance(raw, bool)`` —
    ``np.bool_`` slipped through and ``float(np.True_)`` became a real 1.0
    qty expectation during reconciliation (code-review on #601)."""
    from live_runner.broker_reconciliation import _requested_qty

    assert _requested_qty({"qty": bad}) is None
    assert _requested_qty({"explicit_qty": bad, "qty": 2.0}) == 2.0


# ── pre-submit caps / balance: broker leverage & margin ──────────────────────


def _coro_fn(value):
    async def _call(*_args, **_kwargs):
        return value

    return _call


def _resolve_balance(adapter: object, override: object) -> float:
    return asyncio.run(daemon._resolve_account_balance(adapter, override))


@pytest.mark.parametrize("bad", [True, np.bool_(True)])
def test_safe_max_leverage_refuses_boolean(bad: object) -> None:
    """``float(True)`` is 1.0 — indistinguishable from the fail-closed 1x,
    but the bool must degrade through the unreadable path, not parse."""
    adapter = SimpleNamespace(get_max_leverage=_coro_fn(bad))
    assert asyncio.run(safe_max_leverage(adapter, "AAPL")) is None


@pytest.mark.parametrize("bad", [True, np.bool_(True)])
def test_safe_used_margin_refuses_boolean(bad: object) -> None:
    """``float(True)`` is 1.0 of used margin: understating real used margin
    overstates free margin and lifts the leverage ceiling — the unsafe
    direction, so a boolean must read as unreadable (refuse)."""
    adapter = SimpleNamespace(get_used_margin=_coro_fn(bad))
    assert asyncio.run(_safe_used_margin(adapter)) is None


# ── daemon: account balance resolution ───────────────────────────────────────


@pytest.mark.parametrize("bad", [True, np.bool_(True), NAN, INF, NINF, "abc", -1.0])
def test_resolve_account_balance_refuses_unusable_equity(
    bad: object,
) -> None:
    """Broker equity is sizing input: a boolean used to become a $1 balance
    and size a real (tiny) order on garbage."""
    adapter = SimpleNamespace(get_balance=_coro_fn((0.0, bad)))
    with pytest.raises(ValueError):
        _resolve_balance(adapter, None)


@pytest.mark.parametrize("bad", [True, np.bool_(True)])
def test_resolve_account_balance_refuses_boolean_override(
    bad: object,
) -> None:
    adapter = SimpleNamespace(get_balance=_coro_fn((0.0, 0.0)))
    with pytest.raises(ValueError):
        _resolve_balance(adapter, bad)


@pytest.mark.parametrize("bad", [NAN, INF, NINF, "abc", -1.0])
def test_resolve_account_balance_refuses_unusable_override(
    bad: object,
) -> None:
    """Non-finite/non-numeric overrides already failed inside the engine;
    the resolver now refuses them at the boundary with a named field."""
    adapter = SimpleNamespace(get_balance=_coro_fn((0.0, 0.0)))
    with pytest.raises(ValueError):
        _resolve_balance(adapter, bad)


def test_resolve_account_balance_accepts_normal_values() -> None:
    async def _go():
        adapter = SimpleNamespace(get_balance=_coro_fn((1000.0, 1050.0)))
        assert await daemon._resolve_account_balance(adapter, None) == 1050.0
        assert await daemon._resolve_account_balance(adapter, 900.0) == 900.0

    asyncio.run(_go())


def test_parse_optional_distance_callers_are_pinned() -> None:
    """``shared.money.parse_optional_distance`` encodes "present but ``<= 0`` is
    absent" — right for ``stop_distance``-style distances, wrong for a
    field where non-positive is invalid data. Every caller must be listed
    here so a new field cannot inherit the distance rule silently
    (pre-mortem on #601). Best-effort static scan: dynamic imports and
    generated code are not covered, so a clean scan is not proof of
    completeness (code-review on #601)."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    # ``parse_optional_distance\(`` also matches the ``_absence`` variant's
    # prefix only if the paren follows "distance" — it does not, so the two
    # patterns stay disjoint exactly like the old names did.
    pattern = re.compile(r"parse_optional_distance\(")
    absence_pattern = re.compile(r"parse_optional_distance_absence\(")
    callers = set()
    absence_callers = set()
    for path in root.rglob("*.py"):
        if "__pycache__" in path.parts or path.name == Path(__file__).name:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if "def parse_optional_distance" in text and "shared/money.py" in str(path):
            continue
        rel = path.relative_to(root).as_posix()
        if pattern.search(text):
            callers.add(rel)
        if absence_pattern.search(text):
            absence_callers.add(rel)
    assert callers == {
        "risk/engine.py",
        "runner/engine_pkg/trading_engine.py",
    }
    # The (distance, absent) variant exists only for the ATR-fallback gate;
    # pin its caller so the two-verdict rule cannot leak to a field that
    # only needs the distance.
    assert absence_callers == {"runner/engine_pkg/trading_engine.py"}


def test_usable_cap_number_callers_are_pinned() -> None:
    """``_usable_cap_number`` degrades every unusable broker/setting figure
    to ``None`` — safe only for callers whose own fallback is the safe
    direction. Pin the caller set so a new reader cannot inherit the
    degrade silently (pre-mortem on #601). Best-effort static scan:
    dynamic imports and generated code are not covered (code-review on
    #601)."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    pattern = re.compile(r"_usable_cap_number\(")
    callers = set()
    for path in root.rglob("*.py"):
        if "__pycache__" in path.parts or path.name == Path(__file__).name:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        rel = path.relative_to(root).as_posix()
        if pattern.search(text):
            callers.add(rel)
    # The helper is private to pre_submit_caps; every call site must live
    # in one of its three documented degrade paths.
    assert callers == {"live_runner/pre_submit_caps.py"}
    source = (root / "live_runner/pre_submit_caps.py").read_text(encoding="utf-8")
    sections = re.split(r"\n(?=(?:async )?def )", source)
    calling = {
        re.match(r"(?:async )?def (\w+)", section).group(1)
        for section in sections
        if pattern.search(section) and "def _usable_cap_number" not in section.split("\n", 1)[0]
    }
    assert calling == {"safe_max_leverage", "_safe_used_margin", "_adapter_qty_step"}


def test_caller_fraction_limit_accepts_inf_as_uncapped() -> None:
    """``_caller_fraction_limit`` deliberately keeps ``+inf`` as the
    documented "uncapped" value while ``_finite_number`` refuses it —
    pin the asymmetry so a "unify the helpers" edit cannot silently turn
    an uncapped limit into a refusal (pre-mortem on #601)."""
    assert RiskEngine._caller_fraction_limit(math.inf, "max_notional") == math.inf
    with pytest.raises(ValueError):
        RiskEngine._finite_number(math.inf, "market_price")


# ── #615: backtest exit / mark-to-market bar-price coercions ─────────────────

#: Values that must never size, stop or fill anything. NaN is NOT here: it
#: is the store's missing-bar convention, so NaN cells degrade to "unpriced"
#: (bundle32) — the NaN-specific expectations live in their own tests.
BAR_BAD = [True, np.bool_(True), INF, NINF, "abc"]
BAR_TIMESTAMP = "2024-01-01T00:00:00Z"


def _ohlcv_row(**overrides) -> pd.Series:
    row = {
        "timestamp": pd.Timestamp(BAR_TIMESTAMP),
        "open": 100.0,
        "high": 101.0,
        "low": 99.0,
        "close": 100.5,
    }
    row.update(overrides)
    return pd.Series(row)


def _native_position(direction: str = "LONG") -> Position:
    return Position(
        symbol="EURUSD",
        direction=direction,
        entry_index=0,
        entry_time=BAR_TIMESTAMP,
        entry_price=100.0,
        order_type="market",
        quantity=1.0,
        remaining_qty=1.0,
        stop_loss=None,
        take_profit_levels=[],
        exits=[],
        mae=0.0,
        mfe=0.0,
        meta={},
    )


def _assert_bar_price_refusal(exc_info: pytest.ExceptionInfo, field: str) -> None:
    message = str(exc_info.value)
    assert field in message
    assert "2024-01-01" in message


@pytest.mark.parametrize("bad", BAR_BAD)
def test_native_engine_close_and_mark_reads_refuse_bad_close(bad: object) -> None:
    """``_close_position``/``_buy_close``/``_update_equity`` used to let
    ``float(True)`` fill at 1.0 and NaN/inf mark equity silently."""
    engine = _native_engine()
    row = _ohlcv_row(close=bad)

    with pytest.raises(ValueError) as exc_info:
        engine._buy_close(row)
    _assert_bar_price_refusal(exc_info, "close")

    engine.positions = [_native_position()]
    with pytest.raises(ValueError) as exc_info:
        engine._close_position(row, 0, "signal")
    _assert_bar_price_refusal(exc_info, "close")

    with pytest.raises(ValueError) as exc_info:
        engine._update_equity(row, 0)
    _assert_bar_price_refusal(exc_info, "close")

    with pytest.raises(ValueError) as exc_info:
        engine._mark_to_market_equity(row)
    _assert_bar_price_refusal(exc_info, "close")


@pytest.mark.parametrize("field", ["high", "low"])
@pytest.mark.parametrize("bad", BAR_BAD)
def test_native_engine_excursion_equity_and_stop_reads_refuse_bad_range(
    field: str, bad: object
) -> None:
    engine = _native_engine()
    position = _native_position()
    engine.positions = [position]
    row = _ohlcv_row(**{field: bad})

    with pytest.raises(ValueError) as exc_info:
        engine._record_bar_excursion(position, row)
    _assert_bar_price_refusal(exc_info, field)

    with pytest.raises(ValueError) as exc_info:
        engine._update_equity(row, 0)
    _assert_bar_price_refusal(exc_info, field)

    with pytest.raises(ValueError) as exc_info:
        engine._check_stops(row, 0, None)
    _assert_bar_price_refusal(exc_info, field)


def _level_exit(direction: str, row: pd.Series, *, level: float = 100.8):
    """Close a position through a ``level`` exit; ``(position, exit price)``."""
    engine = _native_engine()
    position = _native_position(direction)
    engine.positions = [position]
    engine._close_position(
        row, 0, "signal", exit_order_type="level", exit_price=level
    )
    return position, position.exits[-1].price


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
@pytest.mark.parametrize("field", ["high", "low"])
@pytest.mark.parametrize("bad", [*BAR_BAD, "nan", None])
def test_close_position_level_reachability_refuses_bad_range_cell(
    direction: str, field: str, bad: object
) -> None:
    """The exit-level reachability read used a bare ``row.get`` +
    ``float()``: ``low=True`` read as a 1.0 range floor, so a 100.8 level
    classified in-range and FILLED at the level on a fabricated range
    (#682). Routed through ``bar_price`` a corrupt high/low refuses, naming
    the field and the bar, like every other high/low read of the bar."""
    row = _ohlcv_row(**{field: bad})
    with pytest.raises(ValueError) as exc_info:
        _level_exit(direction, row)
    _assert_bar_price_refusal(exc_info, field)


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
@pytest.mark.parametrize(
    "high, low",
    [
        (101.0, 99.0),
        (101, 99),
        ("101.0", "99.0"),
        (Decimal("101"), Decimal("99")),
        (np.float64(101.0), np.float64(99.0)),
    ],
)
def test_close_position_level_reachability_accepts_numeric_spellings(
    direction: str, high: object, low: object
) -> None:
    """Every spelling ``float()`` read as a price before still reads as the
    same price: the level sits inside the range and fills AT the level."""
    position, price = _level_exit(direction, _ohlcv_row(high=high, low=low))
    assert price == 100.8
    assert "exit_level_unreachable" not in position.meta


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
@pytest.mark.parametrize("field", ["high", "low"])
@pytest.mark.parametrize("nan_cell", [NAN, np.float64("nan"), Decimal("NaN"), pd.NA])
def test_close_position_level_with_unpriced_range_cell_falls_back_to_market(
    direction: str, field: str, nan_cell: object
) -> None:
    """NaN is the missing-bar convention (``bar_price``): an unpriced
    high/low makes the level unreachable — fail closed to the market fill at
    the close, flagged — exactly as before; it must not raise."""
    position, price = _level_exit(direction, _ohlcv_row(**{field: nan_cell}))
    assert price == 100.5  # the bar's close, not the level
    assert position.meta["exit_level_unreachable"] is True


def test_close_position_level_short_reads_ask_range_not_bid_cells() -> None:
    """A SHORT exit buys the ask: with ask-side data the reachability range
    is the ``ask_*`` range, so the bid cells are not read at all (A-H4/A-L5)
    — a corrupt bid high must not start refusing a level the ask range
    covers."""
    row = _ohlcv_row(high="abc", low=99.0, ask_high=101.2, ask_low=99.2)
    position, price = _level_exit("SHORT", row)
    assert price == 100.8
    assert "exit_level_unreachable" not in position.meta


def _two_sided_row() -> pd.Series:
    return _ohlcv_row(
        open=100.0,
        high=100.05,
        low=99.95,
        close=100.02,
        ask_high=100.06,
        ask_low=99.96,
    )


def test_close_position_level_long_reads_the_bid_range_not_the_ask() -> None:
    """#712 verify: the mirror of the SHORT test. A LONG exit sells the bid,
    so on a two-sided row its level is judged against the bid range. A level
    above the bid high (inside the ask high) is unreachable: it falls back to
    the market close and is flagged. A level inside the bid range but below
    the ask low fills at the level, not at the open."""
    above_bid_high, price = _level_exit("LONG", _two_sided_row(), level=100.055)
    assert "exit_level_unreachable" in above_bid_high.meta
    assert price == pytest.approx(100.02)

    inside_bid, price = _level_exit("LONG", _two_sided_row(), level=99.955)
    assert "exit_level_gapped" not in inside_bid.meta
    assert price == pytest.approx(99.955)


@pytest.mark.parametrize("bad", BAR_BAD)
def test_native_engine_open_price_reads_refuse_bad_open(bad: object) -> None:
    engine = _native_engine()
    position = _native_position()
    row = _ohlcv_row(open=bad)

    with pytest.raises(ValueError) as exc_info:
        engine._buy_open(row)
    _assert_bar_price_refusal(exc_info, "open")

    with pytest.raises(ValueError) as exc_info:
        engine._trigger_open(position, row)
    _assert_bar_price_refusal(exc_info, "open")

    with pytest.raises(ValueError) as exc_info:
        engine._close_at_open_for_signal(position, row, BAR_TIMESTAMP, 0)
    _assert_bar_price_refusal(exc_info, "open")


def test_native_engine_pending_bar_reads_refuse_bad_values() -> None:
    engine = _native_engine()
    market_order = Order(
        symbol="EURUSD",
        direction="LONG",
        order_type=OrderType.MARKET,
        created_index=0,
        created_time=BAR_TIMESTAMP,
        quantity=1.0,
    )
    engine.pending_orders = [market_order]
    bad_high_row = _ohlcv_row(high=True)
    with pytest.raises(ValueError, match="high"):
        engine._fill_pending_orders(bad_high_row, 0, None)

    limit_order = Order(
        symbol="EURUSD",
        direction="LONG",
        order_type=OrderType.LIMIT,
        created_index=0,
        created_time=BAR_TIMESTAMP,
        quantity=1.0,
        limit_price=99.0,
    )
    # Intrabar sub-bars keep the documented unpriced=>no-trigger rule: NaN
    # cannot trigger, while bool/inf/unparseable cells are corrupt and refuse.
    assert engine._pending_order_triggered(
        limit_order, _ohlcv_row(low=NAN)
    ) is False
    for bad in (True, INF, "abc"):
        bad_low_row = _ohlcv_row(low=bad)
        with pytest.raises(ValueError, match="low"):
            engine._pending_order_triggered(limit_order, bad_low_row)

    position = _native_position()
    window = pd.DataFrame([_ohlcv_row(high="abc")])
    with pytest.raises(ValueError, match="high"):
        engine._intrabar_first_trigger_in_window(position, 95.0, 105.0, window)
    unpriced = pd.DataFrame([_ohlcv_row(high=NAN, low=NAN)])
    assert (
        engine._intrabar_first_trigger_in_window(position, 95.0, 105.0, unpriced)
        is None
    )


# ── bundle32: NaN is the missing-bar convention, not corruption ──────────────


def _run_bars(closes: list[float]) -> pd.DataFrame:
    count = len(closes)
    return pd.DataFrame(
        {
            "timestamp": pd.date_range(
                "2024-01-01T00:00:00Z", periods=count, freq="1h"
            ),
            "open": [100.0] * count,
            "high": [101.0] * count,
            "low": [99.0] * count,
            "close": closes,
            "volume": [1000] * count,
        }
    )


def test_native_engine_run_survives_partial_nan_close_while_flat() -> None:
    """``shared/ohlcv_store.py::_validate_ohlc_values`` documents NaN as
    the missing-bar convention, allowed in every position — a flat run over
    a bar with a NaN close (finite open/high/low) must complete with zero
    trades instead of aborting (bundle32 blocker 1)."""
    from runner.engine import TradeEngine
    from runner.engines.base import BacktestConfig

    closes = [100.0] * 20
    closes[5] = NAN
    data = _run_bars(closes)

    def strategy_fn(df: pd.DataFrame, params: dict):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        return entries, exits, {}, []

    cfg = BacktestConfig(
        strategy_name="flat-nan",
        symbols=["TEST"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-02",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        parameters={"fees": "zero", "slippage": "none"},
    )
    result = TradeEngine(cfg, symbol="TEST").run(data, strategy_fn)
    assert result.trades == []


def test_native_engine_run_survives_partial_nan_close_in_position() -> None:
    """Same convention while a position is open: the NaN close is not an
    observation, so the run keeps going, the open position keeps its last
    valid close as the mark (no NaN equity point, #704) and the later finite
    exit still books the trade (bundle32 blocker 1)."""
    from runner.engine import TradeEngine
    from runner.engines.base import BacktestConfig

    closes = [100.0] * 20
    closes[8] = NAN
    data = _run_bars(closes)

    def strategy_fn(df: pd.DataFrame, params: dict):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[2] = True
        exits.iloc[12] = True
        return entries, exits, {}, []

    cfg = BacktestConfig(
        strategy_name="nan-mark",
        symbols=["TEST"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-02",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        parameters={"fees": "zero", "slippage": "none"},
    )
    result = TradeEngine(cfg, symbol="TEST").run(data, strategy_fn)
    assert len(result.trades) == 1
    assert all(math.isfinite(point.equity) for point in result.equity_curve)


def test_native_engine_run_refuses_absent_or_all_na_ohlcv_column() -> None:
    """``shared/ohlcv_store.py::read_frame`` fills a dataset column that is
    absent with ``pd.NA``; under the NaN-as-unpriced convention a wholly
    NA ``high``/``low`` would run the whole backtest silently — no intrabar
    stop/TP can ever fire and MFE/MAE stay NaN — where main aborted on
    ``float(pd.NA)`` the moment a position opened. A wholly-absent or
    wholly-NA OHLC column is a broken dataset, not a gap: refuse it up
    front, naming the column (Opus re-check blocker A). Gapped data — some
    NaN cells in a present column — stays tolerated."""
    from runner.engine import TradeEngine
    from runner.engines.base import BacktestConfig

    closes = [100.0 - i for i in range(30)]
    base = pd.DataFrame(
        {
            "timestamp": pd.date_range(
                "2024-01-01T00:00:00Z", periods=30, freq="1h"
            ),
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": [1000] * 30,
        }
    )

    def strategy_fn(df: pd.DataFrame, params: dict):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[2] = True
        return entries, exits, {}, []

    cfg = BacktestConfig(
        strategy_name="missing-col",
        symbols=["TEST"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-02",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        parameters={"fees": "zero", "slippage": "none"},
    )

    # Absent column: refuse up front, naming it.
    with pytest.raises(ValueError, match="low"):
        TradeEngine(cfg, symbol="TEST").run(base.drop(columns=["low"]), strategy_fn)

    # Entirely-NA column (what read_frame fabricates): same refusal.
    all_na = base.copy()
    all_na["high"] = pd.NA
    with pytest.raises(ValueError, match="high"):
        TradeEngine(cfg, symbol="TEST").run(all_na, strategy_fn)

    # Gapped data stays tolerated: some NaN cells in a present column run.
    gapped = base.copy()
    gapped.loc[3:5, "high"] = NAN
    result = TradeEngine(cfg, symbol="TEST").run(gapped, strategy_fn)
    assert result.trades


@pytest.mark.parametrize("column", ["open", "high", "low", "close"])
@pytest.mark.parametrize("fill", [NAN, None, pd.NA], ids=["nan", "none", "pd.NA"])
def test_native_engine_run_refuses_every_required_ohlc_column_entirely_unpriced(
    column: str, fill: object
) -> None:
    """Each of the four required OHLC columns refuses the run when EVERY bar
    of it is unpriced (#636, documented in
    ``docs/cross-engine-backtest-contract.md``) — not just ``high``/``low``,
    and not only for ``pd.NA``: a plain NaN column (what a CSV with an empty
    column reads as) refuses too. One priced bar is enough to run."""
    from runner.engine import TradeEngine
    from runner.engines.base import BacktestConfig

    closes = [100.0 - i for i in range(30)]
    frame = pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01T00:00:00Z", periods=30, freq="1h"),
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": [1000] * 30,
        }
    )
    cfg = BacktestConfig(
        strategy_name="all-unpriced",
        symbols=["TEST"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-02",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        parameters={"fees": "zero", "slippage": "none"},
    )

    def strategy_fn(df: pd.DataFrame, params: dict):
        flat = pd.Series(False, index=df.index)
        return flat, flat.copy(), {}, []

    broken = frame.copy()
    broken[column] = pd.Series([fill] * 30, dtype=object)
    with pytest.raises(ValueError, match="entirely NaN") as exc_info:
        TradeEngine(cfg, symbol="TEST").run(broken, strategy_fn)
    assert column in str(exc_info.value)

    if fill is NAN:
        # One priced bar is enough to run (a gap is the missing-bar
        # convention). Only the NaN spelling: a ``None`` cell is refused by
        # ``bar_price`` the moment a bar reads it, gap or not.
        one_priced = frame.copy()
        one_priced[column] = NAN
        one_priced.loc[7, column] = 99.0
        TradeEngine(cfg, symbol="TEST").run(one_priced, strategy_fn)


def test_native_engine_run_names_every_broken_ohlc_column() -> None:
    from runner.engine import TradeEngine
    from runner.engines.base import BacktestConfig

    closes = [100.0] * 5
    frame = pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01T00:00:00Z", periods=5, freq="1h"),
            "open": closes,
            "high": [NAN] * 5,
            "low": [NAN] * 5,
            "close": closes,
        }
    )
    cfg = BacktestConfig(
        strategy_name="two-broken",
        symbols=["TEST"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-02",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        parameters={"fees": "zero", "slippage": "none"},
    )
    with pytest.raises(ValueError, match="high, low"):
        TradeEngine(cfg, symbol="TEST").run(frame, lambda df, params: None)


def test_native_engine_partial_nan_close_degrades_not_aborts() -> None:
    """Direct reads: a flat ``_update_equity`` keeps finite equity and an
    in-position mark with no valid close yet stays at entry (finite, #704) —
    neither raises (bundle32 blocker 1)."""
    engine = _native_engine()
    row = _ohlcv_row(close=NAN)

    engine._update_equity(row, 0)
    assert engine.equity == 100_000.0

    engine.positions = [_native_position()]
    engine._update_equity(row, 0)
    assert engine.equity == 100_000.0
    assert engine._mark_to_market_equity(row) == 100_000.0


def test_bar_price_nan_cell_stays_unpriced_not_refused() -> None:
    """``bar_price``'s NaN carve-out is load-bearing: the store allows a
    NaN cell in every OHLC position (the missing-bar convention), so a NaN
    cell returns NaN — unpriced — while bool/±inf/unparseable stay corrupt
    and refuse. Guards the deliberate divergence from
    ``intrabar_price``'s ``None`` convention against a future "collapse
    ``bar_price`` into ``parse_money``" cleanup (pre-mortem
    load-bearing-default)."""
    from runner.engines._shared import bar_price

    assert math.isnan(bar_price(_ohlcv_row(close=NAN), "close"))
    assert math.isnan(bar_price(_ohlcv_row(high=NAN), "high"))
    for bad in (True, np.bool_(True), INF, NINF, "abc"):
        with pytest.raises(ValueError):
            bar_price(_ohlcv_row(close=bad), "close")


#: One verdict table for the three bar-cell readers (``bar_price``,
#: ``intrabar_price`` and the ask-side ``_row_value``): a cell is a finite
#: price, UNPRICED (pandas' missing-cell convention) or REFUSED. A text
#: spelling of NaN (``"nan"``) is a text cell, not a missing marker, so it
#: refuses everywhere — only what ``pd.isna`` calls missing is unpriced
#: (#682). ``intrabar_price`` used to read ``"nan"`` as unpriced because it
#: went through ``float()`` while ``bar_price`` refused it.
_UNPRICED = "unpriced"
_REFUSED = "refused"
BAR_CELL_VERDICTS = [
    (100.5, 100.5),
    (100, 100.0),
    ("100.5", 100.5),
    (" 100.5 ", 100.5),
    (Decimal("100.5"), 100.5),
    (np.float64(100.5), 100.5),
    (NAN, _UNPRICED),
    (np.float64("nan"), _UNPRICED),
    (np.nan, _UNPRICED),
    (pd.NA, _UNPRICED),
    (pd.NaT, _UNPRICED),
    (Decimal("NaN"), _UNPRICED),
    ("nan", _REFUSED),
    ("NaN", _REFUSED),
    (" nan ", _REFUSED),
    ("-nan", _REFUSED),
    (np.str_("nan"), _REFUSED),
    (Decimal("sNaN"), _REFUSED),
    (INF, _REFUSED),
    (NINF, _REFUSED),
    ("inf", _REFUSED),
    ("-Infinity", _REFUSED),
    (Decimal("Infinity"), _REFUSED),
    (True, _REFUSED),
    (False, _REFUSED),
    (np.bool_(True), _REFUSED),
    ("abc", _REFUSED),
    ("", _REFUSED),
    (None, _REFUSED),
]


def _bar_cell_verdict(reader, cell: object) -> object:
    try:
        value = reader(_ohlcv_row(high=cell), "high")
    except ValueError:
        return _REFUSED
    if value is None or math.isnan(value):
        return _UNPRICED
    return value


@pytest.mark.parametrize("cell, expected", BAR_CELL_VERDICTS, ids=repr)
def test_bar_price_and_intrabar_price_share_one_cell_verdict(
    cell: object, expected: object
) -> None:
    """``bar_price`` (NaN for unpriced) and ``intrabar_price`` (``None`` for
    unpriced) must reach the SAME verdict on every spelling — they feed the
    same engine on the same data, so a cell one reader prices and the other
    refuses makes the whole-bar and the intrabar walk disagree (#682)."""
    from runner.engines._shared import bar_price, intrabar_price

    assert _bar_cell_verdict(bar_price, cell) == expected
    assert _bar_cell_verdict(intrabar_price, cell) == expected


@pytest.mark.parametrize("cell, expected", BAR_CELL_VERDICTS, ids=repr)
def test_ask_side_cell_reader_shares_the_bar_cell_verdict(
    cell: object, expected: object
) -> None:
    """The ask-quote reader maps unpriced to ``None`` (no ask side) and
    otherwise follows the same price/refuse verdict; an absent (``None``)
    cell is "no ask value" there, not a refusal."""
    from runner.engines._shared import _row_value

    row = _ohlcv_row(ask_high=cell)
    if cell is None:
        assert _row_value(row, "ask_high") is None
    elif expected == _REFUSED:
        with pytest.raises(ValueError, match="ask_high"):
            _row_value(row, "ask_high")
    elif expected == _UNPRICED:
        assert _row_value(row, "ask_high") is None
    else:
        assert _row_value(row, "ask_high") == expected


def test_intrabar_price_unpriced_is_none_and_bar_price_unpriced_is_nan() -> None:
    """The two conventions the unified verdict keeps distinct: ``None`` is
    the intrabar "no chronology" signal, NaN is the whole-bar "unpriced"
    value whose comparisons stay False."""
    from runner.engines._shared import bar_price, intrabar_price

    assert intrabar_price(_ohlcv_row(high=NAN), "high") is None
    assert math.isnan(bar_price(_ohlcv_row(high=NAN), "high"))


def _spread_engine():
    from runner.engine import TradeEngine
    from runner.engines.base import BacktestConfig

    config = BacktestConfig(
        strategy_name="test",
        symbols=["EURUSD"],
        timeframe="1m",
        start_date="2024-01-01",
        end_date="2024-01-02",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        parameters={
            "fees": "zero",
            "slippage": "none",
            "spread_price_col": "spread",
        },
    )
    return TradeEngine(config, symbol="EURUSD")


def _long_limit_order(limit_price: float = 98.0) -> Order:
    return Order(
        symbol="EURUSD",
        direction="LONG",
        order_type=OrderType.LIMIT,
        created_index=0,
        created_time=BAR_TIMESTAMP,
        quantity=1.0,
        limit_price=limit_price,
    )


def test_pending_order_triggered_nan_subbar_is_unpriced_on_spread_frame() -> None:
    """Sub-bars with a NaN cell on the ask/spread path are unpriced, as
    before #636: the NaN side's comparisons go False instead of raising —
    including a NaN cell on the side the order does not even watch
    (bundle32 blocker 2)."""
    engine = _spread_engine()
    order = _long_limit_order()

    assert engine._pending_order_triggered(order, _ohlcv_row(low=NAN, spread=0.5)) is False
    assert engine._pending_order_triggered(order, _ohlcv_row(high=NAN, spread=0.5)) is False


def test_intrabar_window_nan_subbar_ask_side_is_unpriced_short() -> None:
    """The SHORT window walk over a NaN-high sub-bar on a spread frame
    resolves to "no event" instead of raising (bundle32 blocker 2)."""
    engine = _spread_engine()
    position = _native_position("SHORT")
    window = pd.DataFrame([_ohlcv_row(high=NAN, spread=0.5)])

    assert engine._intrabar_first_trigger_in_window(position, 105.0, 95.0, window) is None


def test_pending_order_triggered_two_sided_partial_ask_nan_is_unpriced() -> None:
    """A two-sided sub-bar with NaN high/ask_high but usable other ask
    cells: the missing side degrades instead of raising (bundle32
    blocker 2)."""
    engine = _native_engine()
    order = _long_limit_order()
    row = _ohlcv_row(
        high=NAN, ask_high=NAN, ask_open=100.4, ask_low=99.4, ask_close=100.5
    )

    assert engine._pending_order_triggered(order, row) is False


# ── signal replay: mark/equity, protective bars, processed entry price ───────


def _adapter_bar(**overrides) -> pd.DataFrame:
    row = {
        "timestamp": pd.Timestamp(BAR_TIMESTAMP),
        "open": 100.0,
        "high": 101.0,
        "low": 99.0,
        "close": 100.5,
    }
    row.update(overrides)
    return pd.DataFrame([row])


def _adapter_position(**overrides) -> SimpleNamespace:
    position = SimpleNamespace(
        direction="LONG",
        entry_price=100.0,
        entry_time=pd.Timestamp(BAR_TIMESTAMP),
        entry_bar_index=0,
        quantity=1.0,
        signal_entry_price=100.0,
        stop_loss=None,
        take_profit=None,
        initial_stop_loss=None,
        initial_take_profit=None,
        risk_amount=None,
        risk_percent=None,
        timeframe="1m",
        source="test",
        signal_time=pd.Timestamp(BAR_TIMESTAMP),
        signal_metadata={},
        last_checked_at=pd.Timestamp(BAR_TIMESTAMP),
        trailing_updates=0,
        mae=0.0,
        mfe=0.0,
    )
    for key, value in overrides.items():
        setattr(position, key, value)
    return position


@pytest.mark.parametrize("bad", BAR_BAD)
def test_signal_replay_mark_and_sizing_reads_refuse_bad_close(bad: object) -> None:
    adapter = SignalReplayAdapter(
        fee_params={"fees": "zero"}, slippage_params={"slippage": "none"}
    )
    position = _adapter_position()
    frames = {"AAPL": _adapter_bar(close=bad)}
    as_of = pd.Timestamp("2024-01-01T00:01:00Z")

    with pytest.raises(ValueError) as exc_info:
        adapter._open_position_notionals({"AAPL": position}, frames, as_of)
    _assert_bar_price_refusal(exc_info, "close")

    with pytest.raises(ValueError) as exc_info:
        adapter._sizing_account_balance(
            open_positions={"AAPL": position},
            realized_pnl=0.0,
            frames=frames,
            as_of=as_of,
        )
    _assert_bar_price_refusal(exc_info, "close")


@pytest.mark.parametrize("field", ["open", "high", "low"])
@pytest.mark.parametrize("bad", BAR_BAD)
def test_signal_replay_protective_bar_reads_refuse_bad_ohlc(
    field: str, bad: object
) -> None:
    adapter = SignalReplayAdapter(
        fee_params={"fees": "zero"}, slippage_params={"slippage": "none"}
    )
    position = _adapter_position()
    bar = _adapter_bar(**{field: bad}).iloc[0]

    with pytest.raises(ValueError) as exc_info:
        adapter._check_protective_exit_bar(position, bar, 0)
    _assert_bar_price_refusal(exc_info, field)


@pytest.mark.parametrize(
    "bad", [True, np.bool_(True), NAN, INF, NINF, "abc", 0.0, -1.0]
)
def test_signal_replay_processed_entry_price_is_refused(bad: object) -> None:
    """The signal-processor output bypassed ``ReplaySignal.from_payload``'s
    #601 guards: ``float(True)`` became a 1.0 entry and NaN/inf passed."""
    adapter = SignalReplayAdapter(
        fee_params={"fees": "zero"}, slippage_params={"slippage": "none"}
    )
    adapter.signal_processor = SimpleNamespace(
        process_signal=lambda _raw, _context: SimpleNamespace(
            action="buy",
            entry_price=bad,
            stop_loss=None,
            take_profit=None,
            timeframe="1m",
            metadata={},
        )
    )
    signal = ReplaySignal(
        timestamp=pd.Timestamp(BAR_TIMESTAMP),
        symbol="AAPL",
        action="buy",
        entry_price=100.0,
        timeframe="1m",
    )

    frame = _adapter_bar()
    with pytest.raises(ValueError, match=r"processed\.entry_price"):
        adapter._apply_signal_processor(signal, frame)


# ── #615 follow-up: wholly-unpriced bars, ask-side helpers, run-level fills ──


def _unpriced_row() -> pd.Series:
    return _ohlcv_row(open=NAN, high=NAN, low=NAN, close=NAN)


def test_native_engine_wholly_unpriced_bar_keeps_skip_semantics() -> None:
    """A bar whose four OHLC cells are ALL NaN is the documented
    "untradable — skipped" case the reference-strategy parity tests pin:
    reads degrade to NaN exactly like the earlier ``float()`` coercion, so
    comparisons stay False and the fill-bar fail-closed check still fires;
    the open position's mark is the exception, it never goes NaN (#704).
    A bar with only SOME NaN cells follows the same convention (the store
    allows NaN in every position — see the bundle32 tests above)."""
    engine = _native_engine()
    engine.positions = [_native_position()]
    row = _unpriced_row()

    assert math.isnan(engine._buy_open(row))
    engine._check_stops(row, 0, None)
    engine._update_equity(row, 0)
    assert engine._mark_to_market_equity(row) == 100_000.0

    limit_order = Order(
        symbol="EURUSD",
        direction="LONG",
        order_type=OrderType.LIMIT,
        created_index=0,
        created_time=BAR_TIMESTAMP,
        quantity=1.0,
        limit_price=99.0,
    )
    assert engine._pending_order_triggered(limit_order, row) is False


@pytest.mark.parametrize("field", ["high", "low"])
@pytest.mark.parametrize("bad", BAR_BAD)
def test_native_engine_short_excursion_and_equity_refuse_bad_range(
    field: str, bad: object
) -> None:
    """The SHORT branch of ``_record_bar_excursion``/``_update_equity``
    reads the same bar prices through the ask-aware fallback — it must
    refuse the same bad cells the LONG branch does."""
    engine = _native_engine()
    position = _native_position("SHORT")
    engine.positions = [position]
    row = _ohlcv_row(**{field: bad})

    with pytest.raises(ValueError) as exc_info:
        engine._record_bar_excursion(position, row)
    _assert_bar_price_refusal(exc_info, field)

    with pytest.raises(ValueError) as exc_info:
        engine._update_equity(row, 0)
    _assert_bar_price_refusal(exc_info, field)


@pytest.mark.parametrize("bad", BAR_BAD)
def test_signal_replay_trailing_stop_close_refuses_bad_close(bad: object) -> None:
    """``_apply_trailing_stop`` fed ``float(bar["close"])`` into the risk
    engine's trailing-stop math — the same fabricated-quote hole."""
    adapter = SignalReplayAdapter(
        fee_params={"fees": "zero"}, slippage_params={"slippage": "none"}
    )
    position = _adapter_position(
        symbol="AAPL",
        signal_metadata={
            "trailing_sl_config": {"mode": "percent", "percent": 0.01}
        },
    )
    bar = _adapter_bar(close=bad).iloc[0]

    with pytest.raises(ValueError) as exc_info:
        adapter._apply_trailing_stop(position, bar)
    _assert_bar_price_refusal(exc_info, "close")


@pytest.mark.parametrize("field", ["high", "low"])
@pytest.mark.parametrize("bad", BAR_BAD)
def test_signal_replay_short_excursion_refuses_bad_range(
    field: str, bad: object
) -> None:
    position = _adapter_position(direction="SHORT")
    bar = _adapter_bar(**{field: bad}).iloc[0]

    with pytest.raises(ValueError) as exc_info:
        SignalReplayAdapter._update_excursions(position, bar)
    _assert_bar_price_refusal(exc_info, field)


def _replay_frame(closes: list[float]) -> pd.DataFrame:
    count = len(closes)
    return pd.DataFrame(
        {
            "timestamp": pd.date_range(
                "2026-01-01T00:00:00Z", periods=count, freq="1min"
            ),
            "open": [100.0] * count,
            "high": [101.0] * count,
            "low": [99.0] * count,
            "close": closes,
            "volume": [1000] * count,
        }
    )


def _replay_buy_signal() -> ReplaySignal:
    return ReplaySignal.from_payload(
        {
            "timestamp": "2026-01-01T00:00:00Z",
            "symbol": "AAPL",
            "action": "buy",
            "entry_price": 100.0,
            "stop_loss": 50.0,
            "take_profit": 200.0,
            "timeframe": "1m",
            "source": "csv:signals.csv",
        },
        default_timeframe="1m",
    )


def _replay_adapter() -> SignalReplayAdapter:
    return SignalReplayAdapter(
        fee_params={"fees": "zero"},
        slippage_params={"slippage": "none"},
        default_timeframe="1m",
    )


def _run_replay_frame(frame: pd.DataFrame) -> None:
    _replay_adapter().run(
        signals=[_replay_buy_signal()],
        ohlcv_by_symbol={"AAPL": frame},
        timeframe="1m",
        backtest_start="2026-01-01",
        backtest_end="2026-01-01",
    )


def test_signal_replay_fill_bar_close_refuses_non_finite() -> None:
    """The entry fill reads ``bar_price(fill_bar, "close")`` — an inf close
    must refuse, not size a position on a fabricated quote."""
    frame = _replay_frame([INF, 100.5, 100.5])
    with pytest.raises(ValueError, match="close"):
        _run_replay_frame(frame)


def test_signal_replay_end_of_data_close_refuses_non_finite() -> None:
    """The end-of-data exit marks the last bar's close — an inf close must
    refuse instead of booking an infinite PnL."""
    frame = _replay_frame([100.5, 100.5, INF])
    with pytest.raises(ValueError, match="close"):
        _run_replay_frame(frame)


def test_signal_replay_prepare_ohlcv_refuses_boolean_prices() -> None:
    """``_prepare_ohlcv`` coerces with ``pd.to_numeric`` before any
    ``bar_price`` read — a boolean cell would silently become 1.0/0.0, so
    the corrupt column is refused up front (#615)."""
    frame = _adapter_bar(close=True)
    with pytest.raises(ValueError, match="close"):
        SignalReplayAdapter._prepare_ohlcv(frame)

    missing = _adapter_bar().drop(columns=["close"])
    with pytest.raises(ValueError, match="close"):
        SignalReplayAdapter._prepare_ohlcv(missing)


@pytest.mark.parametrize(
    "dtype",
    [bool, pd.BooleanDtype(), pd.CategoricalDtype(categories=[True, False])],
    ids=["numpy-bool", "nullable-bool", "bool-categorical"],
)
def test_signal_replay_prepare_ohlcv_refuses_boolean_dtypes(dtype: object) -> None:
    """The nit-3 fast path must not open a gate: every boolean dtype —
    including a bool categorical, whose kind is "O" — is refused before
    ``to_numeric`` turns it into 1.0/0.0."""
    frame = _adapter_bar(close=True)
    frame["close"] = frame["close"].astype(dtype)
    with pytest.raises(ValueError, match="close"):
        SignalReplayAdapter._prepare_ohlcv(frame)


# ── #615 follow-up: ask-side and spread helpers refuse corrupt cells ────────


def test_shared_ask_helpers_refuse_corrupt_cells() -> None:
    """``frame_has_ask_side`` stays a coarse presence probe, but the per-row
    readers must agree with it: a boolean ``ask_*`` cell is corrupt data
    (``_row_value`` raises) and a corrupt bid cell under a real ask side
    refuses through ``bar_price`` — never a fabricated 1.0 quote."""
    from runner.engines._shared import (
        bar_spread_units,
        has_ask_side,
        resolve_ask_price,
        resolve_bar_spread,
    )

    bool_ask = _ohlcv_row(ask_open=True)
    with pytest.raises(ValueError, match="ask_open"):
        has_ask_side(bool_ask)

    corrupt_base = _ohlcv_row(open=True, ask_high=101.5, ask_low=98.5)
    with pytest.raises(ValueError, match="open"):
        resolve_ask_price(corrupt_base, "open", 0.0)

    # A boolean bid cell is not a spread observation: skipping it must not
    # fabricate an ask-minus-bid difference out of 1.0-vs-nothing.
    bool_bid = _ohlcv_row(
        open=True, high=101.0, low=99.0, close=100.5, ask_open=1.0001
    )
    assert bar_spread_units(bool_bid) is None

    spread_row = _ohlcv_row(spread=True)
    with pytest.raises(ValueError, match="spread"):
        resolve_bar_spread(spread_row, "spread")
    inf_spread_row = _ohlcv_row(spread=INF)
    with pytest.raises(ValueError, match="spread"):
        resolve_bar_spread(inf_spread_row, "spread")

    # An unparseable spread cell is corrupt data, not "no spread": it must
    # refuse like a boolean/inf cell instead of silently pricing 0.0 — and
    # name the bar timestamp like every other price refusal (bundle32 nit 1).
    unparseable_spread_row = _ohlcv_row(spread="abc")
    with pytest.raises(ValueError, match="spread") as exc_info:
        resolve_bar_spread(unparseable_spread_row, "spread")
    assert "2024-01-01" in str(exc_info.value)


def test_frame_has_ask_side_stays_two_sided_on_corrupt_cells() -> None:
    """``frame_has_ask_side`` is deliberately a presence probe: a boolean
    ``ask_*`` cell keeps the frame "two-sided" while the per-row
    :func:`has_ask_side` read refuses the corrupt cell — so a future
    try/except around ask-side resolution cannot quietly degrade the frame
    to one-sided pricing while the frame-level predicate still advertises
    two-sided (pre-mortem invisible-invariant)."""
    from runner.engines._shared import frame_has_ask_side, has_ask_side

    frame = pd.DataFrame([_ohlcv_row(ask_high=True), _ohlcv_row()])
    assert frame_has_ask_side(frame) is True
    with pytest.raises(ValueError, match="ask_high"):
        has_ask_side(frame.iloc[0])


def test_free_margin_cap_nan_mark_reads_nothing_fits() -> None:
    """A NaN mark makes ``available_notional`` NaN, and ``NaN <= 0`` is
    False — without an explicit isfinite check the free-margin cap hands a
    NaN notional to the sizing call instead of the documented "nothing
    fits" 0.0 (pre-mortem nan-or-unknown)."""
    adapter = SignalReplayAdapter(
        fee_params={"fees": "zero"}, slippage_params={"slippage": "none"}
    )
    position = _adapter_position()
    frames = {"AAPL": _adapter_bar(close=NAN)}

    cap = adapter._free_margin_quantity_cap(
        open_positions={"AAPL": position},
        frames=frames,
        as_of=pd.Timestamp("2024-01-01T00:01:00Z"),
        equity=100_000.0,
        entry_price=100.0,
    )
    assert cap == 0.0


def test_pynecore_bar_spread_refuses_corrupt_cell_keeps_nan_free() -> None:
    """The frozen pynecore adapter shares ``resolve_bar_spread``: a corrupt
    spread cell now refuses (disclosed in the PR body — bundle32 nit 5)
    while NaN and an unset column still price 0.0. Pins the refusal so the
    frozen-suite parity divergence is named, not silent (pre-mortem
    version-coupled)."""
    from runner.engines.pynecore_adapter import _pyne_bar_spread

    assert _pyne_bar_spread(_ohlcv_row(spread=0.5), {"spread_price_col": "spread"}) == 0.5
    assert _pyne_bar_spread(_ohlcv_row(spread=NAN), {"spread_price_col": "spread"}) == 0.0
    assert _pyne_bar_spread(_ohlcv_row(), None) == 0.0
    with pytest.raises(ValueError, match="spread"):
        _pyne_bar_spread(_ohlcv_row(spread=True), {"spread_price_col": "spread"})
    with pytest.raises(ValueError, match="spread"):
        _pyne_bar_spread(_ohlcv_row(spread="abc"), {"spread_price_col": "spread"})


def test_intrabar_price_absent_column_raises() -> None:
    """An absent intrabar column stays loud — a KeyError/TypeError under
    the earlier ``float()`` reads, not "unpriced": returning ``None`` here
    would let a missing sub-bar column silently skip the chronology
    checks (mutation survivor on 10771b10)."""
    from runner.engines._shared import intrabar_price

    with pytest.raises(ValueError, match="high"):
        intrabar_price(_ohlcv_row().drop("high"), "high")


# ── #615 follow-up: pin the READ field, not just the refusal ─────────────────
# Mutation testing survived wrong-field reads (``bar_price(row, "close")``
# where ``"open"``/``"high"``/``"low"`` belonged): refusal tests cannot tell
# them apart, so these assert the value the engine actually used.


def test_native_engine_open_side_reads_use_open_not_close() -> None:
    engine = _native_engine()
    position = _native_position()
    row = _ohlcv_row(open=100.0, high=101.0, low=99.0, close=105.0)

    assert engine._buy_open(row) == 100.0
    assert engine._trigger_open(position, row) == 100.0

    engine.positions = [position]
    engine._close_at_open_for_signal(position, row, BAR_TIMESTAMP, 0)
    assert position.exits[-1].price == pytest.approx(100.0)


def test_native_engine_long_excursion_uses_high_for_favorable() -> None:
    engine = _native_engine()
    position = _native_position()
    row = _ohlcv_row(open=100.0, high=105.0, low=95.0, close=101.0)

    engine._record_bar_excursion(position, row)
    assert position.mfe == pytest.approx(5.0)
    assert position.mae == pytest.approx(-5.0)


def test_signal_replay_protective_exit_reads_high_for_take_profit() -> None:
    adapter = SignalReplayAdapter(
        fee_params={"fees": "zero"}, slippage_params={"slippage": "none"}
    )
    position = _adapter_position(
        symbol="AAPL", stop_loss=None, take_profit=101.5
    )
    bar = _adapter_bar(open=100.0, high=102.0, low=99.0, close=100.0).iloc[0]

    trade = adapter._check_protective_exit_bar(position, bar, 0)
    assert trade is not None
    assert trade.exit_reason == "take_profit"


def test_signal_replay_short_excursion_uses_low_for_favorable() -> None:
    position = _adapter_position(direction="SHORT", entry_price=100.0)
    bar = _adapter_bar(open=100.0, high=105.0, low=95.0, close=97.0).iloc[0]

    SignalReplayAdapter._update_excursions(position, bar)
    assert position.mfe == pytest.approx(5.0)
    assert position.mae == pytest.approx(-5.0)


def test_signal_replay_run_levels_use_close_not_open() -> None:
    """The entry fill and the end-of-data exit both read the bar CLOSE —
    pin the value so a wrong-field read cannot pass silently."""
    frame = _replay_frame([100.5, 100.5, 102.0])
    adapter = _replay_adapter()
    result = adapter.run(
        signals=[_replay_buy_signal()],
        ohlcv_by_symbol={"AAPL": frame},
        timeframe="1m",
        backtest_start="2026-01-01",
        backtest_end="2026-01-01",
    )

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(100.5)
    assert trade.exits[-1].price == pytest.approx(102.0)


def test_resolve_ask_high_low_fallback_refuses_corrupt_base() -> None:
    """When one ask side is explicit and the other falls back to bid +
    spread, the bid cell goes through ``bar_price`` — a corrupt base must
    refuse, not become ``float(True) == 1.0`` ask liquidity."""
    from runner.engines._shared import resolve_ask_high_low

    bad_high = _ohlcv_row(high=True, ask_low=98.5)
    with pytest.raises(ValueError, match="high"):
        resolve_ask_high_low(bad_high, 0.1)

    bad_low = _ohlcv_row(low=True, ask_high=101.5)
    with pytest.raises(ValueError, match="low"):
        resolve_ask_high_low(bad_low, 0.1)
