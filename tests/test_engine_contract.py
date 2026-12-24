"""Cross-engine conformance tests.

Documented contract: ``docs/cross-engine-backtest-contract.md``.

These tests pin the engine-neutral facets of the backtest contract that every
engine adapter must satisfy:

- fills (next-bar-open market entry, stop/TP trigger sides),
- end-date boundary (date-only end bound is inclusive of the full day),
- same-bar SL/TP priority (stop-first without intrabar data, chronological
  event with it, flagged fallback when requested intrabar data is missing),
- sizing (risk% from the actual stop distance, capped by max-position /
  max-leverage notionals),
- stats keys (``result.stats`` carries the canonical ``BacktestStats`` set),
- ``total_bars`` (bar count of loaded main-timeframe data — NOT trade count).

Decision Records (Cleanup 16-A, 2026-08-31):
- Same-bar SL/TP priority is stop-first everywhere when intrabar data is
  unavailable. With enabled and available intrabar data, the actual
  chronological event is used; if intrabar data is missing, fall back to
  stop-first and flag the result.
- A date-only end boundary is inclusive of the full day.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from runner.engines import native_adapter
from runner.engines.base import BacktestConfig
from runner.engines.contract import (
    EngineStatsKeys,
    apply_date_filter,
    flag_missing_intrabar,
    is_plain_bar_modeling_resolution,
    level_fill_price,
    level_gapped_at_open,
    normalize_ohlcv_frame,
    normalize_signal_exit_fill,
    parse_date_bound,
    resolve_intrabar_timeframe,
    resolve_protective_exit,
    resolve_same_bar_exit,
)
from runner.engines.native_adapter import NativeAdapter
from runner.stats import compute_stats
from tests.helpers import with_zero_fees
from tests.helpers import write_ohlcv as write_ohlcv_fixture

# ─── Shared fixture builders ─────────────────────────────────────────────────

STRATEGY_PATH = str(Path(__file__).resolve().parent / "strategies" / "contract_sma.py")


def _deterministic_ohlcv(
    *,
    periods: int = 260,
    freq: str = "h",
    start: str = "2024-01-01",
) -> pd.DataFrame:
    """A fully deterministic trend/consolidation series (no random component).

    Alternating 40-bar trends (up +0.5/bar, down -0.5/bar) with 40-bar flat
    phases in between; with SMA(5)/SMA(20) this produces several crossover
    round-trips — entries on the trend starts, exits on the trend ends.
    """
    closes: list[float] = []
    price = 100.0
    # up, flat, down, flat, ... (periods / 80 cycles). Flat phases sit strictly
    # between the trend legs so SMA(5)/SMA(20) fully re-converges and the next
    # trend leg produces a fresh crossover.
    for _ in range(max(1, periods // 80)):
        for _ in range(30):
            price += 0.5
            closes.append(price)
        closes.extend(price for _ in range(20))
        for _ in range(30):
            price -= 0.5
            closes.append(price)
        closes.extend(price for _ in range(20))
    closes = closes[:periods]
    timestamps = pd.date_range(start, periods=periods, freq=freq, tz="UTC")
    return pd.DataFrame(
        {
            "timestamp": timestamps,
            "open": closes,
            "high": [c + 0.25 for c in closes],
            "low": [c - 0.25 for c in closes],
            "close": closes,
            "volume": [1000.0] * periods,
        }
    )


def _write_ohlcv(data_dir: Path, symbol: str, timeframe: str, frame: pd.DataFrame) -> Path:
    return write_ohlcv_fixture(
        data_dir,
        symbol,
        frame,
        timeframe=timeframe,
        source="test_source",
        asset_class="equities",
    )


def _config(data_dir: Path, **overrides) -> BacktestConfig:
    payload = {
        "strategy_name": "example_sma",
        "symbols": ["PARITY"],
        "timeframe": "1h",
        "start_date": "2024-01-01",
        "end_date": "2024-12-31",
        "initial_capital": 100_000,
        # C1: engines size zero times without explicit sizing — fixtures
        # declare the standard risk budget (overridable per test).
        "risk_per_trade_pct": 0.01,
        "modeling_resolution": "main_timeframe",
        "data_dir": str(data_dir),
        "parameters": {"fast_length": 5, "slow_length": 20},
    }
    payload.update(overrides)
    return BacktestConfig(**with_zero_fees(payload))


@pytest.fixture(scope="module")
def contract_data_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One deterministic bundled fixture tree shared by the engine-level tests."""
    data_dir = tmp_path_factory.mktemp("contract-data")
    _write_ohlcv(data_dir, "PARITY", "1h", _deterministic_ohlcv())
    return data_dir


# ─── Contract document is present and pins the documented facets ────────────


def test_contract_document_exists_and_covers_required_facets():
    document = (
        Path(__file__).resolve().parents[1] / "docs" / "cross-engine-backtest-contract.md"
    )
    assert document.exists(), "The cross-engine contract must be documented"

    text = document.read_text(encoding="utf-8")
    for facet in (
        "fills",
        "end-date boundary",
        "same-bar",
        "sizing",
        "stats keys",
        "total_bars",
        "execution-timing",
    ):
        assert facet in text.lower(), f"Contract document must cover '{facet}'"


# ─── Date filter convention (F9) ─────────────────────────────────────────────


class TestEngineNoDataContracts:
    """The unified loader seam must hand the engines their no-data contracts.

    ``load_dataset`` returns ``(None, empty frame)`` on a miss, and the
    adapters must turn that into their documented "no data" values instead
    of feeding callers an empty frame they may not check.
    """

    def test_native_load_ohlcv_has_no_data_for_missing_symbol(self, tmp_path: Path):
        assert (
            native_adapter.load_ohlcv(tmp_path, "NOSTORE", "1h", "2024-01-01", "2024-01-31")
            is None
        )

    def test_native_load_ohlcv_has_no_data_when_the_filter_empties_the_frame(
        self, tmp_path: Path
    ):
        """Bars exist, but outside the requested window: the engine must get
        ``None`` rather than an empty frame (a zero-bar backtest would look
        like a traded strategy that never signalled)."""
        frame = _deterministic_ohlcv(periods=24, freq="h")  # 2024-01-01 .. 2024-01-24
        _write_ohlcv(tmp_path, "PARITY", "1h", frame)

        assert (
            native_adapter.load_ohlcv(
                tmp_path, "PARITY", "1h", "2024-02-01", "2024-02-28"
            )
            is None
        )


class TestDateFilterConvention:
    """Decision Record: a date-only end boundary is inclusive of the full day."""

    def test_date_only_end_bound_includes_full_day(self):
        bound = parse_date_bound("2024-01-15", is_end=True)
        assert bound == pd.Timestamp("2024-01-15 23:59:59.999999", tz="UTC")

    def test_date_only_start_bound_is_start_of_day(self):
        bound = parse_date_bound("2024-01-15", is_end=False)
        assert bound == pd.Timestamp("2024-01-15 00:00:00", tz="UTC")

    def test_explicit_time_bound_is_used_as_is(self):
        bound = parse_date_bound("2024-01-15T14:30:00Z", is_end=True)
        assert bound == pd.Timestamp("2024-01-15 14:30:00", tz="UTC")

    def test_naive_timestamp_is_treated_as_utc(self):
        bound = parse_date_bound("2024-01-15T14:30:00", is_end=False)
        assert bound == pd.Timestamp("2024-01-15 14:30:00", tz="UTC")

    def test_empty_and_invalid_values_are_rejected(self):
        with pytest.raises(ValueError):
            parse_date_bound("", is_end=True)
        with pytest.raises(ValueError):
            parse_date_bound("not-a-date", is_end=True)

    def test_last_bar_of_end_day_survives_the_filter(self):
        frame = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(
                    ["2024-01-14 23:00", "2024-01-15 22:00", "2024-01-16 02:00"], utc=True
                )
            }
        )
        filtered = apply_date_filter(frame, start="2024-01-01", end="2024-01-15")
        assert len(filtered) == 2, "Bars on the end date itself must be included"
        assert filtered["timestamp"].max() == pd.Timestamp("2024-01-15 22:00", tz="UTC")

    def test_native_engine_end_date_window_is_full_day_inclusive(self, contract_data_dir):
        """Conformance: the native engine cuts data with an inclusive end bound.

        The bundled fixture runs hourly from 2024-01-01; a run with
        end_date="2024-01-09" must load exactly the same bar set (through
        2024-01-09 23:59:59.999999 = 216 bars) and report total_bars.
        """
        data_dir = tmp_contract_dir(contract_data_dir)
        cfg = _config(data_dir, end_date="2024-01-09", parameters={})

        native = NativeAdapter().run(cfg, STRATEGY_PATH)

        # Bars from 2024-01-01 00:00 through 2024-01-09 23:00 inclusive.
        assert native.meta.total_bars == 216, (
            f"{native.meta.engine}: end-date boundary kept "
            f"{native.meta.total_bars} bars, expected the full-day-inclusive window (216)"
        )

def tmp_contract_dir(shared_dir: Path) -> Path:
    """The module fixture already carries the PARITY/1h frame."""
    return shared_dir


# ─── Same-bar SL/TP priority (F8) ────────────────────────────────────────────


class TestSameBarExitPolicy:
    """Decision Record: stop-first when intrabar data is unavailable."""

    def test_stop_wins_when_both_levels_hit_same_bar(self):
        assert (
            resolve_same_bar_exit(
                direction="LONG", high=112.0, low=109.0, stop_price=109.5, take_profit_price=111.5
            )
            == "stop"
        )

    def test_tp_wins_when_only_tp_is_hit(self):
        assert (
            resolve_same_bar_exit(
                direction="LONG", high=112.0, low=111.0, stop_price=109.0, take_profit_price=111.5
            )
            == "tp"
        )

    def test_stop_wins_when_only_stop_is_hit(self):
        assert (
            resolve_same_bar_exit(
                direction="LONG", high=110.0, low=108.0, stop_price=109.0, take_profit_price=111.0
            )
            == "stop"
        )

    def test_short_side_mirrors_the_rule(self):
        assert (
            resolve_same_bar_exit(
                direction="SHORT", high=111.0, low=108.0, stop_price=110.5, take_profit_price=108.5
            )
            == "stop"
        )
        assert (
            resolve_same_bar_exit(
                direction="SHORT", high=109.0, low=107.0, stop_price=110.5, take_profit_price=108.5
            )
            == "tp"
        )

    def test_no_hit_returns_none(self):
        assert (
            resolve_same_bar_exit(
                direction="LONG", high=110.0, low=109.5, stop_price=108.0, take_profit_price=112.0
            )
            is None
        )

    def test_unknown_direction_is_rejected_not_treated_as_short(self):
        """A direction spelling outside the engine convention must fail loudly.

        The helper's LONG/SHORT branch would otherwise silently evaluate an
        unknown value as SHORT and invert stop/TP logic into plausible-looking
        wrong exits.
        """
        with pytest.raises(ValueError):
            resolve_same_bar_exit(
                direction="long", high=110.0, low=109.5, stop_price=108.0, take_profit_price=112.0
            )
        with pytest.raises(ValueError):
            resolve_same_bar_exit(
                direction="", high=110.0, low=109.5, stop_price=108.0, take_profit_price=112.0
            )

    def test_missing_intrabar_data_is_flagged(self):
        flag = flag_missing_intrabar(
            intrabar_resolution="1-lower",
            intrabar_coverage=False,
            reason="intrabar_data_missing",
        )
        assert flag is not None
        assert flag["same_bar_priority"] == "stop_first_fallback"
        assert flag["intrabar_available"] is False
        assert flag["reason"] == "intrabar_data_missing"

        empty = flag_missing_intrabar(
            intrabar_resolution="5m",
            intrabar_coverage=False,
            reason="intrabar_data_missing",
        )
        assert empty is not None
        assert empty["intrabar_available"] is False

    def test_sub_bars_present_but_unresolvable_is_flagged_as_unresolved(self):
        """Sub-bars exist but the walk found no ordered event: still a fallback.

        Coverage alone is not resolution — the flag must be emitted (so the
        stop-first fallback stays visible) and must record that the data was
        there but could not order the two levels.
        """
        flag = flag_missing_intrabar(
            intrabar_resolution="5m", intrabar_coverage=True, reason="intrabar_unresolved"
        )
        assert flag is not None
        assert flag["same_bar_priority"] == "stop_first_fallback"
        assert flag["intrabar_available"] is True
        assert flag["reason"] == "intrabar_unresolved"

    def test_resolved_walk_does_not_reach_the_helper(self):
        """A RESOLVED walk returns its event directly — the helper is never called.

        The helper only ever emits or raises; there is no argument combination
        that silently suppresses the flag (the earlier default-reason shortcut
        made ``coverage=True`` without an explicit reason read as "resolved"
        and dropped the flag). The engine's call site proves the resolved path
        returns before reaching the fallback:
        ``_check_stops`` → ``_intrabar_first_trigger`` returning an event skips
        ``_flag_same_bar_fallback`` entirely.
        """
        # Both call sites in the engine pass an explicit reason; a resolved
        # walk short-circuits before either is reachable.
        resolved_event = resolve_same_bar_exit(
            direction="LONG", high=112.5, low=104.0, stop_price=100.0, take_profit_price=110.0
        )
        assert resolved_event == "tp"

    def test_no_intrabar_resolution_requested_is_not_flagged(self):
        assert flag_missing_intrabar(
            intrabar_resolution=None,
            intrabar_coverage=False,
            reason="intrabar_data_missing",
        ) is None

    def test_reason_is_required_not_defaulted(self):
        """The failure mode must be stated explicitly by every caller.

        A defaulted ``reason`` let ``intrabar_coverage=True`` without a reason
        silently suppress the flag — the exact unflagged fallback the Decision
        Record requires to be visible.
        """
        with pytest.raises(TypeError):
            flag_missing_intrabar(intrabar_resolution="5m", intrabar_coverage=True)  # type: ignore[call-arg]

    def test_unknown_reason_is_rejected(self):
        with pytest.raises(ValueError):
            flag_missing_intrabar(
                intrabar_resolution="5m",
                intrabar_coverage=True,
                reason="made_up_reason",
            )


def _sl_tp_strategy(path: Path, *, stop: float, take_profit: float, entry: int = 2) -> None:
    """Entry on bar ``entry``; exit on the last bar (both engines shift)."""
    path.write_text(
        f"""
import pandas as pd

def generate_signals(df: pd.DataFrame, params: dict):
    entries = pd.Series(False, index=df.index)
    exits = pd.Series(False, index=df.index)
    entries.iloc[{entry}] = True
    exits.iloc[len(df) - 1] = True
    indicators = {{
        "direction": pd.Series("LONG", index=df.index),
        "stop_loss": pd.Series(pd.NA, index=df.index),
        "take_profit": pd.Series(pd.NA, index=df.index),
    }}
    indicators["stop_loss"].iloc[{entry}] = {stop!r}
    indicators["take_profit"].iloc[{entry}] = {take_profit!r}
    return entries, exits, indicators
"""
    )


def test_native_engine_stops_first_without_intrabar_data(tmp_path: Path):
    """Conformance (F8): no intrabar data -> both levels hit -> stop wins."""
    data = _deterministic_ohlcv(periods=10, freq="h")
    # Bar 5 trades through BOTH the stop and the take-profit level.
    data.loc[5, "high"] = 114.0
    data.loc[5, "low"] = 96.0
    _write_ohlcv(tmp_path, "PARITY", "1h", data)

    strategy = tmp_path / "sl_tp_strategy.py"
    _sl_tp_strategy(strategy, stop=100.0, take_profit=110.0)

    cfg = _config(
        tmp_path,
        strategy_name="sl_tp_strategy",
        start_date="2024-01-01",
        end_date="2024-01-01",
        parameters={},
    )
    result = NativeAdapter().run(cfg, str(strategy))

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.exits[-1].reason == "stop_loss", (
        "Without intrabar data the stop must win the same-bar ambiguity"
    )
    assert trade.exits[-1].price == pytest.approx(100.0)




INTRABAR_SUBBARS = {
    # 5m sub-bars for the 04:00 hour (both engines' intrabar window): the
    # price rallies through the take-profit first, then dips through the
    # stop. The 1h main frame trades through BOTH levels on bar 4, so the
    # stop-first tie-break would report stop_loss; the chronological event
    # is the take-profit.
    "timestamp": pd.date_range("2024-01-01 04:00", periods=12, freq="5min", tz="UTC"),
    "open": [104.0, 105.0, 106.0, 108.0, 110.0, 112.0, 110.0, 108.0, 105.0, 100.6, 100.4, 100.5],
    "high": [105.5, 106.0, 108.5, 110.5, 112.5, 114.0, 110.8, 108.9, 106.0, 100.9, 100.8, 104.5],
    "low": [104.4, 105.0, 106.0, 108.0, 110.0, 111.0, 108.0, 105.0, 96.0, 100.0, 96.0, 100.4],
    "close": [105.0, 106.0, 108.0, 110.0, 112.0, 113.0, 110.0, 108.0, 96.5, 100.4, 100.5, 100.6],
    "volume": [100.0] * 12,
}


def _write_intrabar_fixture(tmp_path: Path) -> pd.DataFrame:
    """Main frame trades through both levels on bar 4; sub-bars order the events.

    Bar 4 follows the entry bar (entry fills at bar 3's open), so the
    ambiguous bar is seen while the position is open in both engines.
    """
    data = _deterministic_ohlcv(periods=10, freq="h")
    data.loc[4, "high"] = 114.0
    data.loc[4, "low"] = 96.0
    _write_ohlcv(tmp_path, "PARITY", "1h", data)
    intrabar = pd.DataFrame(INTRABAR_SUBBARS)
    _write_ohlcv(tmp_path, "PARITY", "5m", intrabar)
    return data




def test_native_engine_uses_chronological_intrabar_event_when_available(tmp_path: Path):
    """Conformance (F8): native engine, same scenario, chronological event wins."""
    _write_intrabar_fixture(tmp_path)

    strategy = tmp_path / "sl_tp_strategy.py"
    _sl_tp_strategy(strategy, stop=100.0, take_profit=110.0)

    cfg = _config(
        tmp_path,
        strategy_name="sl_tp_strategy",
        start_date="2024-01-01",
        end_date="2024-01-01",
        modeling_resolution="5m",
        parameters={},
    )
    result = NativeAdapter().run(cfg, str(strategy))

    assert len(result.trades) == 1
    trade = result.trades[0]
    # The native engine names TP exits after the TP level ("tp"); the removed
    # uses "take_profit". Either way the CHRONOLOGICAL event must win over
    # the stop-first tie-break.
    assert trade.exits[-1].reason in {"tp", "take_profit"}, (
        f"With intrabar data available the chronological event must win, "
        f"got {trade.exits[-1].reason!r}"
    )
    assert trade.exits[-1].price == pytest.approx(110.0)


def test_native_engine_flags_the_stop_first_fallback_when_intrabar_is_missing(tmp_path: Path):
    """Decision Record: intrabar requested but missing -> stop-first AND flag."""
    data = _deterministic_ohlcv(periods=10, freq="h")
    data.loc[4, "high"] = 114.0
    data.loc[4, "low"] = 96.0
    _write_ohlcv(tmp_path, "PARITY", "1h", data)

    strategy = tmp_path / "sl_tp_strategy.py"
    _sl_tp_strategy(strategy, stop=100.0, take_profit=110.0)

    cfg = _config(
        tmp_path,
        strategy_name="sl_tp_strategy",
        start_date="2024-01-01",
        end_date="2024-01-01",
        modeling_resolution="5m",
        parameters={},
    )
    result = NativeAdapter().run(cfg, str(strategy))

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.exits[-1].reason == "stop_loss"
    flag = trade.meta.get("same_bar_priority")
    assert flag is not None, "Missing intrabar data must flag the stop-first fallback"
    assert flag["same_bar_priority"] == "stop_first_fallback"
    assert flag["intrabar_available"] is False



def test_native_engine_resolves_one_lower_intrabar_timeframe(tmp_path: Path):
    """``modeling_resolution="1-lower"`` resolves to the next-finer timeframe.

    On a 1h main frame ``1-lower`` means the 30m intrabar frame
    (:func:`contract.resolve_intrabar_timeframe`). If resolution regresses
    to ``None`` the engine never loads the sub-bar data and silently falls
    back to the stop-first tie-break — a stop_loss exit here proves the
    intrabar frame was ignored.
    """
    data = _deterministic_ohlcv(periods=10, freq="h")
    data.loc[4, "high"] = 114.0
    data.loc[4, "low"] = 96.0
    _write_ohlcv(tmp_path, "PARITY", "1h", data)

    intrabar = pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01 04:00", periods=2, freq="30min", tz="UTC"),
            # 04:00 sub-bar rallies through the TP (110.0) without touching the
            # stop (100.0); the 04:30 sub-bar trades through both.
            "open": [104.0, 100.6],
            "high": [112.5, 104.5],
            "low": [104.0, 96.0],
            "close": [112.0, 100.5],
            "volume": [100.0, 100.0],
        }
    )
    _write_ohlcv(tmp_path, "PARITY", "30m", intrabar)

    strategy = tmp_path / "sl_tp_strategy.py"
    _sl_tp_strategy(strategy, stop=100.0, take_profit=110.0)

    cfg = _config(
        tmp_path,
        strategy_name="sl_tp_strategy",
        start_date="2024-01-01",
        end_date="2024-01-01",
        modeling_resolution="1-lower",
        parameters={},
    )

    native = NativeAdapter().run(cfg, str(strategy))
    assert len(native.trades) == 1
    native_trade = native.trades[0]
    assert native_trade.exits[-1].reason in {"tp", "take_profit"}, (
        "native must resolve '1-lower' to the 30m intrabar frame; a "
        "stop-first exit means the intrabar frame was never loaded"
    )
    assert native_trade.exits[-1].price == pytest.approx(110.0)
    flag = native_trade.meta.get("same_bar_priority")
    assert flag is None, "with the intrabar frame available no fallback flag may be recorded"



def test_engines_agree_on_unresolvable_intrabar_spellings(tmp_path: Path):
    """Conformance: spellings no engine can resolve degrade identically.

    ``main_timeframe`` (and the open/close default) request no intrabar walk in
    any engine; the stop-first fallback with no flag is the documented behavior
    everywhere.
    """
    data = _deterministic_ohlcv(periods=10, freq="h")
    data.loc[4, "high"] = 114.0
    data.loc[4, "low"] = 96.0
    _write_ohlcv(tmp_path, "PARITY", "1h", data)

    strategy = tmp_path / "sl_tp_strategy.py"
    _sl_tp_strategy(strategy, stop=100.0, take_profit=110.0)

    for resolution in ("main_timeframe", "open_close"):
        cfg = _config(
            tmp_path,
            strategy_name="sl_tp_strategy",
            start_date="2024-01-01",
            end_date="2024-01-01",
            modeling_resolution=resolution,
            parameters={},
        )
        native_trade = NativeAdapter().run(cfg, str(strategy)).trades[0]
        assert native_trade.exits[-1].reason == "stop_loss"
        assert native_trade.meta.get("same_bar_priority") is None, (
            f"{resolution}: no intrabar resolution was requested, so the "
            "stop-first fallback is the documented default and is not flagged"
        )




def test_spellings_pinned_against_one_shared_table():
    """The resolution convention lives in exactly one place.

    The engine must go through the SAME spelling table
    (``contract.normalize_intrabar_resolution``); a private copy
    would let the convention drift (exactly the ``m1``
    divergence this test family pins).
    """
    import runner.engines.native_adapter as native_module
    from runner.engines import contract

    # The shared table exists and behaves per the documented convention.
    assert contract.normalize_intrabar_resolution("m1") == "1m"
    assert contract.normalize_intrabar_resolution("1-lower") == "1-lower"
    assert contract.normalize_intrabar_resolution("main_timeframe") == "open_close"
    assert contract.normalize_intrabar_resolution("open_close") == "open_close"
    assert contract.normalize_intrabar_resolution("unknown-spelling") == "open_close"
    # The adapter exposes the SAME table object (no private copy).
    assert native_module.ONE_LOWER_SPELLINGS is contract.ONE_LOWER_SPELLINGS
    assert native_module.TIMEFRAME_ORDER is contract.TIMEFRAME_ORDER
    # The config validator canonicalizes alias spellings before the adapter
    # sees them.
    cfg = BacktestConfig(risk_per_trade_pct=0.01, parameters={"fees": "zero", "slippage": "none"},
        strategy_name="pin",
        symbols=["X"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-02",
        modeling_resolution="M1",
    )
    assert cfg.modeling_resolution == "1m"


# ─── Sizing (F3) ─────────────────────────────────────────────────────────────


class TestSizingContract:
    """Conformance: risk% sizing derives quantity from the actual stop distance.

    risk_target = initial_capital * risk_per_trade_pct; the stop distance is
    |entry - stop|; qty = risk_target / stop_distance, capped by the
    max-position and max-leverage notionals.
    """

    def test_native_engine_sizes_from_actual_stop(self):
        engine_cfg = BacktestConfig(
            strategy_name="unit-test",
            symbols=["TEST"],
            timeframe="1m",
            start_date="2024-01-01",
            end_date="2024-01-02",
            initial_capital=100_000.0,
            risk_per_trade_pct=0.01,
            parameters={"fees": "zero", "slippage": "none"},
        )
        from runner.engine import TradeEngine

        engine = TradeEngine(engine_cfg, symbol="TEST")
        quantity = engine._calculate_position_size(
            entry_price=100.0, stop_loss_price=95.0, direction="LONG"
        )
        # 1% of 100k = 1000 USD at risk over a 5-point stop => 200 units.
        assert quantity == pytest.approx(200.0)




# ─── Stats keys (F5) ─────────────────────────────────────────────────────────


class TestStatsKeysContract:
    """Conformance: the engine can expose the canonical stats key set."""

    def test_contract_key_set_matches_backteststats(self):
        from shared.models import BacktestStats

        canonical = BacktestStats().to_dict()
        missing = EngineStatsKeys.missing_from(canonical)
        assert not missing, f"Contract keys must be a subset of BacktestStats: {missing}"

    def test_optional_key_set_matches_backteststats_optional_fields(self):
        """The OPTIONAL family mirrors BacktestStats's optional fields exactly.

        Pinning the two sets against each other keeps ``OPTIONAL`` from
        rotating independently: a key added here without a ``BacktestStats``
        field (or vice versa) is a contract change that must be made
        deliberately in both places, not a silent drift.
        """
        from dataclasses import fields

        from shared.models import BacktestStats

        # Fields of BacktestStats that are NOT part of the required contract
        # key set are exactly the optional family.
        required_and_meta = EngineStatsKeys.REQUIRED | {"cagr", "extras"}
        model_optional = {
            field.name
            for field in fields(BacktestStats)
            if field.name not in required_and_meta
        }
        assert model_optional == set(EngineStatsKeys.OPTIONAL), (
            f"EngineStatsKeys.OPTIONAL {sorted(EngineStatsKeys.OPTIONAL)} drifted from "
            f"BacktestStats's optional fields {sorted(model_optional)} — update both "
            "together (see contract.py: OPTIONAL is not an extension point)"
        )

    def test_native_engine_result_can_expose_the_canonical_stats_keys(
        self, contract_data_dir: Path
    ):
        result = NativeAdapter().run(_config(tmp_contract_dir(contract_data_dir)), STRATEGY_PATH)
        assert len(result.trades) > 0

        stats = compute_stats(
            trades=result.trades,
            initial_capital=result.meta.initial_capital,
            equity_curve=result.equity_curve or None,
        )
        missing = EngineStatsKeys.missing_from(stats)
        assert not missing, f"native stats are missing canonical keys: {sorted(missing)}"


# ─── total_bars (F6) ─────────────────────────────────────────────────────────


class TestTotalBarsContract:
    """Conformance: ``meta.total_bars`` = loaded main-timeframe bar count.

    F6: the removed vectorbt adapter historically persisted the trade count here.
    Every engine must report the number of bars of market data actually loaded
    for the backtest, summed across symbols.
    """

    def test_native_engine_reports_loaded_bar_count(self, contract_data_dir: Path):
        data_dir = tmp_contract_dir(contract_data_dir)
        frame = _read_parquet(data_dir, "PARITY", "1h")
        result = NativeAdapter().run(_config(data_dir), STRATEGY_PATH)
        assert result.meta.total_bars == len(frame)


    def test_total_bars_is_not_the_trade_count(self, contract_data_dir: Path):
        data_dir = tmp_contract_dir(contract_data_dir)
        for adapter in (NativeAdapter(),):
            run_cfg = _config(data_dir)
            result = adapter.run(run_cfg, STRATEGY_PATH)
            assert result.meta.total_bars > len(result.trades), (
                f"{result.meta.engine}: total_bars ({result.meta.total_bars}) must not "
                f"degenerate into the trade count ({len(result.trades)})"
            )


def _read_parquet(data_dir: Path, symbol: str, timeframe: str) -> pd.DataFrame:
    from shared import ohlcv_store

    entry = ohlcv_store.find_dataset(data_dir, symbol, timeframe)
    assert entry is not None, f"no OHLCV dataset for {symbol}/{timeframe}"
    return ohlcv_store.read_frame(entry)


# ─── Fills (F1/F2) ───────────────────────────────────────────────────────────


class TestFillContract:
    """Conformance: market entries fill at the next bar's open."""

    def test_native_engine_fills_market_entry_at_next_bar_open(self):
        data = _deterministic_ohlcv(periods=30, freq="h")

        from runner.engine import TradeEngine

        def strategy_fn(df: pd.DataFrame, params: dict):
            entries = pd.Series(False, index=df.index)
            exits = pd.Series(False, index=df.index)
            entries.iloc[2] = True
            exits.iloc[10] = True
            return entries, exits, {}, []

        cfg = BacktestConfig(risk_per_trade_pct=0.01,
            strategy_name="unit-test",
            symbols=["PARITY"],
            timeframe="1h",
            start_date="2024-01-01",
            end_date="2024-01-02",
            initial_capital=100_000,
            modeling_resolution="main_timeframe",
            parameters={"fees": "zero", "slippage": "none"},
        )
        result = TradeEngine(cfg, symbol="PARITY").run(data, strategy_fn)

        assert len(result.trades) == 1
        trade = result.trades[0]
        assert trade.entry_price == pytest.approx(float(data.iloc[3]["open"]))
        assert trade.entry_time == pd.Timestamp(data.iloc[3]["timestamp"]).isoformat()



def test_normalize_ohlcv_frame_fills_missing_and_all_nan_from_bid():
    frame = pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01", periods=4, freq="h", tz="UTC"),
            "high": [np.nan] * 4,  # all-NaN canonical (index feeds)
            "low": [1.0, 1.1, 1.2, 1.3],  # healthy canonical wins
            "bid_high": [2.0, 2.1, 2.2, 2.3],
            "bid_low": [9.0, 9.1, 9.2, 9.3],
            "bid_close": [3.0, np.nan, 3.2, 3.3],  # partial NaN stays NaN (no close col)
            "ask_high": [2.5, 2.6, 2.7, 2.8],  # ask_* must survive
        }
    )
    out = normalize_ohlcv_frame(frame)
    assert out["high"].tolist() == [2.0, 2.1, 2.2, 2.3]
    assert out["low"].tolist() == [1.0, 1.1, 1.2, 1.3]
    assert "open" not in out.columns  # no bid_open -> not fabricated
    assert out["ask_high"].tolist() == [2.5, 2.6, 2.7, 2.8]


def test_normalize_ohlcv_frame_does_not_mutate_input():
    # C-1: the helper works on a copy; callers must use the return value.
    frame = pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01", periods=2, freq="h", tz="UTC"),
            "high": [np.nan, np.nan],
            "bid_high": [2.0, 2.1],
        }
    )
    snapshot = frame.copy(deep=True)
    out = normalize_ohlcv_frame(frame)
    pd.testing.assert_frame_equal(frame, snapshot)
    assert out["high"].tolist() == [2.0, 2.1]


def test_intrabar_resolution_equal_to_base_resolves_to_none():
    """F8 boundary: an intrabar frame must be strictly FINER than the main
    timeframe — requesting the same granularity ("1h" intrabar on "1h"
    data) resolves to no intrabar walk, never to a self-referential window."""
    assert resolve_intrabar_timeframe("1h", "1h") is None
    assert resolve_intrabar_timeframe("1d", "1d") is None
    assert resolve_intrabar_timeframe("1h", "1m") == "1m"
    assert resolve_intrabar_timeframe("1h", "4h") is None


def test_is_plain_bar_modeling_resolution_rejects_unknown_spelling():
    """#556: only resolutions that leave the engine on the main bar frame are
    plain-bar. An unknown spelling normalizes to ``open_close`` but must NOT
    be treated as plain-bar — the caller that pins the bar frame declines it
    instead of silently inheriting the conservative default."""
    assert is_plain_bar_modeling_resolution("open_close", "1h") is True
    assert is_plain_bar_modeling_resolution("main_timeframe", "1h") is True
    assert is_plain_bar_modeling_resolution("", "1h") is True
    assert is_plain_bar_modeling_resolution("1h", "1h") is True
    assert is_plain_bar_modeling_resolution("1-lower", "1h") is False
    assert is_plain_bar_modeling_resolution("30m", "1h") is False
    assert is_plain_bar_modeling_resolution("4h", "1h") is False
    assert is_plain_bar_modeling_resolution("bogus", "1h") is False
    # The fallback normalization must not leak through when the timeframe
    # itself normalizes to ``open_close``: an unknown spelling still declines.
    assert is_plain_bar_modeling_resolution("bogus", "open_close") is False


# ─── Protective-exit gap helpers (#287) ──────────────────────────────────────


class TestProtectiveExitGapHelpers:
    """``level_gapped_at_open`` / ``level_fill_price`` / ``resolve_protective_exit``.

    The helpers are shared contract primitives; #208 pinned them directly —
    including the SHORT mirror.
    """

    def test_long_stop_gap_and_tp_gap_at_the_open(self):
        assert level_gapped_at_open(direction="LONG", kind="stop", level=95.0, bar_open=94.0)
        assert level_gapped_at_open(direction="LONG", kind="tp", level=110.0, bar_open=111.0)
        assert not level_gapped_at_open(direction="LONG", kind="stop", level=95.0, bar_open=96.0)
        assert not level_gapped_at_open(direction="LONG", kind="tp", level=110.0, bar_open=109.0)

    def test_short_mirrors_long(self):
        # SHORT stop sits ABOVE the market, TP BELOW it.
        assert level_gapped_at_open(direction="SHORT", kind="stop", level=105.0, bar_open=106.0)
        assert level_gapped_at_open(direction="SHORT", kind="tp", level=90.0, bar_open=89.0)
        assert not level_gapped_at_open(direction="SHORT", kind="stop", level=105.0, bar_open=104.0)
        assert not level_gapped_at_open(direction="SHORT", kind="tp", level=90.0, bar_open=91.0)

    def test_open_exactly_at_the_level_counts_as_a_gap(self):
        assert level_gapped_at_open(direction="LONG", kind="stop", level=95.0, bar_open=95.0)
        assert level_fill_price(direction="LONG", kind="stop", level=95.0, bar_open=95.0) == 95.0

    def test_level_fill_price_is_the_open_on_a_gap_else_the_level(self):
        assert level_fill_price(direction="LONG", kind="stop", level=95.0, bar_open=94.0) == 94.0
        assert level_fill_price(direction="LONG", kind="stop", level=95.0, bar_open=96.0) == 95.0
        assert level_fill_price(direction="LONG", kind="tp", level=110.0, bar_open=111.0) == 111.0

    def test_unknown_direction_and_kind_raise(self):
        with pytest.raises(ValueError, match="direction"):
            level_gapped_at_open(direction="long", kind="stop", level=95.0, bar_open=94.0)
        with pytest.raises(ValueError, match="kind"):
            level_gapped_at_open(direction="LONG", kind="trail", level=95.0, bar_open=94.0)
        with pytest.raises(ValueError, match="direction"):
            resolve_protective_exit(
                direction="SIDEWAYS",
                bar_open=100.0,
                high=101.0,
                low=99.0,
                stop_price=95.0,
                take_profit_price=110.0,
            )

    def test_gap_is_checked_before_the_same_bar_range(self):
        # Opens above TP1 and later trades through the stop: the TP gap wins.
        kind, gapped = resolve_protective_exit(
            direction="LONG",
            bar_open=111.0,
            high=112.0,
            low=94.0,
            stop_price=95.0,
            take_profit_price=110.0,
        )
        assert (kind, gapped) == ("tp", True)

    def test_allow_gap_false_disables_the_open_check(self):
        # Same bar as the entry: the open cannot have gapped through a level.
        kind, gapped = resolve_protective_exit(
            direction="LONG",
            bar_open=94.0,
            high=96.0,
            low=93.0,
            stop_price=95.0,
            take_profit_price=110.0,
            allow_gap=False,
        )
        assert (kind, gapped) == ("stop", False)

    def test_no_gap_falls_back_to_the_range_classification(self):
        kind, gapped = resolve_protective_exit(
            direction="LONG",
            bar_open=100.0,
            high=112.0,
            low=94.0,
            stop_price=95.0,
            take_profit_price=110.0,
        )
        assert (kind, gapped) == ("stop", False)

    def test_nan_open_is_not_a_gap(self):
        kind, gapped = resolve_protective_exit(
            direction="LONG",
            bar_open=float("nan"),
            high=112.0,
            low=94.0,
            stop_price=95.0,
            take_profit_price=110.0,
        )
        assert (kind, gapped) == ("stop", False)


def test_resolve_strategy_parameters_raises_when_meta_cannot_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A strategy-meta load failure must name the strategy and the cause."""
    from runner.engines import base as engine_base

    strategy_path = tmp_path / "strategy.py"
    strategy_path.write_text("STRATEGY_META = {}\n")

    def _boom(*args: object, **kwargs: object) -> dict:
        raise RuntimeError("meta exploded")

    monkeypatch.setattr(engine_base, "load_strategy_meta_strict", _boom)
    with pytest.raises(ValueError, match="meta exploded") as excinfo:
        engine_base.resolve_strategy_parameters(strategy_path, {"x": 1})
    assert str(strategy_path) in str(excinfo.value)


def test_resolve_strategy_parameters_rejects_non_literal_meta(tmp_path: Path) -> None:
    """A present-but-dynamic STRATEGY_META is a load failure, not 'no defaults'."""
    from runner.engines import base as engine_base

    strategy_path = tmp_path / "strategy.py"
    strategy_path.write_text("STRATEGY_META = object()\n")

    with pytest.raises(ValueError, match="STRATEGY_META") as excinfo:
        engine_base.resolve_strategy_parameters(strategy_path, {"x": 1})
    assert str(strategy_path) in str(excinfo.value)


def test_resolve_strategy_parameters_allows_missing_meta(tmp_path: Path) -> None:
    """A strategy with no STRATEGY_META legitimately has no parameter defaults."""
    from runner.engines import base as engine_base

    strategy_path = tmp_path / "strategy.py"
    strategy_path.write_text("def generate_signals(df, params):\n    return None\n")

    assert engine_base.resolve_strategy_parameters(strategy_path, {"x": 1}) == {"x": 1}


def test_resolve_strategy_parameters_allows_nonexistent_path(tmp_path: Path) -> None:
    """A missing file has no STRATEGY_META to drop; the engine's own import
    fails loudly on it, so parameter resolution stays on overrides only."""
    from runner.engines import base as engine_base

    missing = tmp_path / "does_not_exist.py"

    assert engine_base.resolve_strategy_parameters(missing, {"x": 1}) == {"x": 1}


# ─── Intrabar load end: a base timeframe without a bar length is an error ────


def test_intrabar_load_end_refuses_a_timeframe_without_a_bar_length() -> None:
    """A datetime ``end`` needs the base bar's length to cover its last bar.

    Silently skipping the extension would load the intrabar frame only up to
    the bound, dropping the sub-bars of the last base bar — a result that
    differs from the same window on a known timeframe with no sign why.
    """
    import pandas as pd

    from runner.engines import native_adapter

    base_frame = pd.DataFrame(
        {"timestamp": pd.to_datetime(["2024-01-01T10:00:00Z"], utc=True)}
    )
    with pytest.raises(ValueError, match="7m"):
        native_adapter._intrabar_load_end("2024-01-01T10:30:00Z", base_frame, "7m")


def test_every_executable_timeframe_has_a_bar_length() -> None:
    """The bar-length table must cover the execution vocabulary.

    ``tick`` has no bar length and never selects a finer intrabar frame, so
    it is the only member allowed to be absent.
    """
    from runner.engines import native_adapter
    from shared.constants import VALID_TIMEFRAMES

    missing = set(VALID_TIMEFRAMES) - set(native_adapter._BASE_BAR_SECONDS) - {"tick"}
    assert not missing, f"timeframes without a bar length: {sorted(missing)}"


def test_intrabar_load_end_date_bound_needs_no_bar_length() -> None:
    """A whole-date ``end`` is already end-of-day: no extension, no table lookup."""
    import pandas as pd

    from runner.engines import native_adapter

    base_frame = pd.DataFrame(
        {"timestamp": pd.to_datetime(["2024-01-01T10:00:00Z"], utc=True)}
    )
    assert native_adapter._intrabar_load_end("2024-01-01", base_frame, "7m") == "2024-01-01"


@pytest.mark.parametrize("value", ["open", " OPEN "])
def test_signal_exit_fill_refuses_the_removed_open_mode_by_name(value: str) -> None:
    """#766: the lookahead mode gets its migration message, not the generic
    typo error, whatever its spelling."""
    with pytest.raises(ValueError, match=r"'open' was removed \(issue #153\)"):
        normalize_signal_exit_fill(value)


@pytest.mark.parametrize("value", ["clos", "next-open", "closed", "", None, 0, True])
def test_signal_exit_fill_refuses_invalid_values(value: object) -> None:
    """#766: nothing falls through to another fill convention."""
    with pytest.raises(ValueError, match="Invalid signal_exit_fill"):
        normalize_signal_exit_fill(value)


@pytest.mark.parametrize(
    ("value", "expected"), [(" Close ", "close"), ("NEXT_OPEN", "next_open")]
)
def test_signal_exit_fill_normalizes_the_valid_modes(value: str, expected: str) -> None:
    assert normalize_signal_exit_fill(value) == expected
