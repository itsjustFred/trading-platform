"""Tests for shared.models — universal trade format."""

import tempfile
from pathlib import Path

import pytest

from shared.models import (
    BacktestMeta,
    BacktestResult,
    EquityPoint,
    StrategyMeta,
    Trade,
    TradeExit,
)


def _make_simple_trade() -> Trade:
    return Trade(
        id=1,
        symbol="AAPL",
        direction="LONG",
        entry_time="2021-03-15T10:30:00Z",
        entry_price=121.50,
        quantity=82,
        exits=[
            TradeExit(
                time="2021-03-18T15:45:00Z",
                price=124.80,
                quantity=82,
                reason="rsi_target",
                fees=1.64,
            )
        ],
        pnl=270.60,
        pnl_pct=2.72,
        fees=1.64,
        net_pnl=268.96,
    )


def _make_partial_exit_trade() -> Trade:
    return Trade(
        id=7,
        symbol="CRWD",
        direction="LONG",
        entry_time="2026-02-23T14:35:02Z",
        entry_price=376.37,
        quantity=138,
        exits=[
                TradeExit(
                    time="2026-02-23T15:20:00Z",
                    price=387.22,
                    quantity=69,
                    reason="tp1",
                    fees=0.82,
                    tags=["tp1"],
                ),
                TradeExit(
                    time="2026-02-23T16:45:00Z",
                    price=382.10,
                    quantity=69,
                    reason="supertrend_flip",
                    fees=0.82,
                    tags=["runner"],
                ),

        ],
        pnl=1143.67,
        pnl_pct=2.20,
        fees=1.64,
        net_pnl=1142.03,
        tags=["tp1_reached"],
        meta={"sl_price": 369.14, "tp1_price": 387.22},
    )


def _make_result() -> BacktestResult:
    return BacktestResult(
        meta=BacktestMeta(
            id="test-run-20260224",
            created_at="2026-02-24T14:30:22Z",
            engine="vectorbt",
            strategies=["rsi_mean_reversion"],
            backtest_start="2021-01-01",
            backtest_end="2025-06-30",
            initial_capital=100_000.0,
            data={
                "timeframes": ["1h"],
                "symbols": ["AAPL", "CRWD"],
                "universe": "",
                "source": "yfinance",
            },
            parameters={"rsi_period": 2},
        ),
        trades=[_make_simple_trade(), _make_partial_exit_trade()],
        equity_curve=[
            EquityPoint(time="2021-01-01", equity=100_000.0),
            EquityPoint(time="2021-01-02", equity=100_150.30),
        ],
        stats={"total_trades": 2, "win_rate": 100.0},
        drawings=[
            {
                "type": "marker",
                "time": "2021-03-15T10:30:00Z",
                "position": "belowBar",
                "shape": "arrowUp",
                "color": "#3fb950",
                "text": "Buy",
            },
            {
                "type": "line",
                "start_time": "2021-03-15T10:30:00Z",
                "end_time": "2021-03-18T15:45:00Z",
                "val1": 121.5,
                "val2": 124.8,
                "color": "#58a6ff",
            },
        ],
    )


class TestTradeExit:
    def test_roundtrip(self):
        e = TradeExit(
            time="2021-03-18T15:45:00Z",
            price=124.80,
            quantity=82,
            reason="tp1",
            fees=1.0,
        )
        d = e.to_dict()
        e2 = TradeExit.from_dict(d)
        assert e2.time == e.time
        assert e2.price == e.price
        assert e2.quantity == e.quantity
        assert e2.reason == e.reason
        assert e2.fees == e.fees

    def test_minimal(self):
        e = TradeExit(time="2021-01-01T00:00:00Z", price=100.0, quantity=10)
        d = e.to_dict()
        assert "reason" not in d
        assert "fees" not in d
        assert "tags" not in d


class TestTrade:
    def test_simple_roundtrip(self):
        t = _make_simple_trade()
        d = t.to_dict()
        t2 = Trade.from_dict(d)
        assert t2.id == t.id
        assert t2.symbol == t.symbol
        assert t2.pnl == t.pnl
        assert len(t2.exits) == 1
        assert t2.exits[0].reason == "rsi_target"

    def test_stop_levels_roundtrip(self):
        trade = Trade(
            id=1,
            symbol="X",
            direction="LONG",
            entry_time="2024-01-01T00:00:00Z",
            entry_price=100.0,
            quantity=1.0,
            exits=[TradeExit(time="2024-01-02T00:00:00Z", price=105.0, quantity=1.0)],
            pnl=5.0,
            stop_loss=95.0,
            take_profit=110.0,
        )
        payload = trade.to_dict()
        restored = Trade.from_dict(payload)
        assert payload["stop_loss"] == 95.0
        assert payload["take_profit"] == 110.0
        assert restored.stop_loss == 95.0
        assert restored.take_profit == 110.0

    def test_partial_exit_roundtrip(self):
        t = _make_partial_exit_trade()
        d = t.to_dict()
        t2 = Trade.from_dict(d)
        assert len(t2.exits) == 2
        assert t2.exits[0].reason == "tp1"
        assert t2.exits[1].reason == "supertrend_flip"
        assert t2.tags == ["tp1_reached"]
        assert t2.meta["sl_price"] == 369.14

    def test_is_winner(self):
        t = _make_simple_trade()
        assert t.is_winner is True
        t.pnl = -50.0
        assert t.is_winner is False

    def test_last_exit_time(self):
        t = _make_partial_exit_trade()
        assert t.last_exit_time == "2026-02-23T16:45:00Z"

    def test_direction_sign(self):
        t = _make_simple_trade()
        assert t.direction_sign == 1
        t.direction = "SHORT"
        assert t.direction_sign == -1

    def test_optional_fields_omitted_when_none(self):
        t = Trade(
            id=1, symbol="X", direction="LONG",
            entry_time="2021-01-01T00:00:00Z", entry_price=100.0,
            quantity=10,
            exits=[TradeExit(time="2021-01-02T00:00:00Z", price=105.0, quantity=10)],
            pnl=50.0,
        )
        d = t.to_dict()
        assert "pnl_pct" not in d
        assert "fees" not in d
        assert "r_multiple" not in d
        assert "tags" not in d
        assert "meta" not in d


class TestBacktestResult:
    def test_json_roundtrip(self):
        r = _make_result()
        json_str = r.to_json()
        r2 = BacktestResult.from_json(json_str)
        assert r2.meta.id == r.meta.id
        assert r2.meta.strategies == ["rsi_mean_reversion"]
        assert len(r2.trades) == 2
        assert len(r2.equity_curve) == 2
        assert r2.stats["total_trades"] == 2
        assert len(r2.drawings) == 2
        assert r2.equity_evidence_status == "available"

    def test_file_roundtrip(self):
        r = _make_result()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test_result.json"
            r.save(path)
            r2 = BacktestResult.load(path)
            assert r2.meta.id == r.meta.id
            assert len(r2.trades) == 2

    def test_available_status_without_a_curve_is_rejected(self):
        """A payload may not claim equity evidence it does not carry.

        ``equity_evidence_status`` drives the validation reports, so a file that
        says ``available`` while shipping no curve must fail loudly instead of
        being read as evidence.
        """
        payload = _make_result().to_dict()
        payload["equity_curve"] = []
        payload["equity_evidence_status"] = "available"

        with pytest.raises(ValueError, match="requires an equity curve"):
            BacktestResult.from_dict(payload)

    def test_curve_attached_after_construction_serializes_evidence_status(self, tmp_path):
        """A curve attached after construction must not leave a stale status.

        The daily-equity builder attaches the curve to an already constructed
        result, so the status derived in ``__post_init__`` goes stale.  The
        artifact then omitted the field while reloading it inferred
        ``available``: writer and reader disagreed about the same file.
        """
        result = BacktestResult(meta=_make_result().meta, trades=[_make_simple_trade()])
        assert result.equity_evidence_status == "unknown"
        assert "equity_evidence_status" not in result.to_dict()

        result.equity_curve = [EquityPoint(time="2021-01-01", equity=100_000.0)]
        assert result.to_dict()["equity_evidence_status"] == "available"

        path = tmp_path / "result.json"
        result.save(path)
        reloaded = BacktestResult.load(path)
        assert reloaded.equity_evidence_status == "available"
        assert reloaded.to_dict()["equity_evidence_status"] == "available"

    def test_in_memory_status_agrees_with_the_serialized_status(self):
        """The attribute readers see must equal what ``to_dict`` writes."""
        result = BacktestResult(meta=_make_result().meta, trades=[_make_simple_trade()])
        assert result.equity_evidence_status == "unknown"

        result.equity_curve = [EquityPoint(time="2021-01-01", equity=100_000.0)]
        assert result.equity_evidence_status == "available"
        assert result.to_dict()["equity_evidence_status"] == result.equity_evidence_status

        # Detaching the curve again withdraws the claim instead of leaving a
        # serialized "available" that cannot be reloaded.
        result.equity_curve = []
        assert result.equity_evidence_status == "unknown"
        assert "equity_evidence_status" not in result.to_dict()
        BacktestResult.from_dict(result.to_dict())

    def test_in_place_curve_edits_are_resynchronised_on_serialization(self):
        result = BacktestResult(meta=_make_result().meta, trades=[_make_simple_trade()])
        result.equity_curve.append(EquityPoint(time="2021-01-01", equity=100_000.0))
        assert result.equity_evidence_status == "unknown"

        written = result.to_dict()

        assert written["equity_evidence_status"] == "available"
        assert result.equity_evidence_status == "available"

    def test_an_explicit_missing_status_is_never_overridden(self):
        result = BacktestResult(
            meta=_make_result().meta,
            trades=[_make_simple_trade()],
            equity_evidence_status="missing",
        )
        result.equity_curve = [EquityPoint(time="2021-01-01", equity=100_000.0)]
        assert result.equity_evidence_status == "missing"
        assert result.to_dict()["equity_evidence_status"] == "missing"

    def test_attach_daily_equity_leaves_the_attribute_in_step(self):
        from runner.daily_equity import attach_daily_equity

        result = _make_result()
        result.equity_curve = []
        result.equity_evidence_status = "unknown"

        attach_daily_equity(result)

        assert result.equity_curve, "the daily builder must attach a curve"
        assert result.equity_evidence_status == "available"
        assert result.to_dict()["equity_evidence_status"] == "available"

    def test_save_preserves_existing_file_when_serialization_fails(self, tmp_path, monkeypatch):
        result = _make_result()
        path = tmp_path / "result.json"
        path.write_text("previous", encoding="utf-8")

        def fail_serialization():
            raise ValueError("serialization failed")

        monkeypatch.setattr(result, "to_json", fail_serialization)
        with pytest.raises(ValueError, match="serialization failed"):
            result.save(path)

        assert path.read_text(encoding="utf-8") == "previous"

    def test_filename_generation(self):
        r = _make_result()
        assert r.filename == "rsi_mean_reversion_vectorbt_20260224-143022.json"

    def test_meta_serialization(self):
        r = _make_result()
        d = r.to_dict()
        assert d["meta"]["backtest_start"] == "2021-01-01"
        assert d["meta"]["backtest_end"] == "2025-06-30"
        assert d["meta"]["strategies"] == ["rsi_mean_reversion"]
        assert d["meta"]["data"]["timeframes"] == ["1h"]
        assert d["drawings"][0]["type"] == "marker"


class TestStrategyMeta:
    def test_roundtrip(self):
        sm = StrategyMeta(
            name="Test Strategy",
            version="1.0.0",
            tags={"type": ["momentum"], "complexity": "simple"},
            source_url="https://example.com/strategy",
            notes="Known caveat: avoid low-volume sessions.",
        )
        d = sm.to_dict()
        sm2 = StrategyMeta.from_dict(d)
        assert sm2.name == sm.name
        assert sm2.version == sm.version
        assert sm2.tags == sm.tags
        assert sm2.source_url == sm.source_url
        assert sm2.notes == sm.notes

    def test_minimal(self):
        sm = StrategyMeta(name="Minimal")
        d = sm.to_dict()
        assert d["name"] == "Minimal"
        assert d["version"] == "1.0.0"
        assert "tags" not in d
        assert "source_url" not in d
        assert "notes" not in d


def test_new_discord_live_deployment_is_refused() -> None:
    """Discord signal ingestion is retired: a NEW deployment naming it fails
    closed at the model, while stored rows still load via STORED_ROW_CONTEXT."""
    from shared.models import LiveDeploymentConfig

    for fields in (
        {"signal_source": "discord"},
        {"signal_source_type": "discord"},
        {"signal_source": "discord", "signal_source_type": "discord"},
    ):
        with pytest.raises(ValueError, match="discord"):
            LiveDeploymentConfig(
                strategy_name="discord::nitro",
                account_id="acc-1",
                symbols=["AAPL"],
                timeframe="1h",
                **fields,
            )


def test_execution_timeframes_are_store_set_minus_mn1() -> None:
    """``shared.models.VALID_TIMEFRAMES`` is the execution vocabulary: every
    store timeframe except ``mn1``, whose variable-length bars have no fixed
    duration for the fixed-seconds consumers on the live/backtest paths
    (#488). Derived from the store set so the two cannot drift silently;
    this test pins the single deliberate exclusion."""
    from shared import constants, models

    # Pinned literally: a new store timeframe must force a decision here —
    # either it has a fixed duration and joins this set, or it joins
    # ``_VARIABLE_DURATION_TIMEFRAMES`` — rather than leaking into the
    # execution vocabulary by default (#488).
    assert set(models.VALID_TIMEFRAMES) == {
        "tick", "s1", "1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w",
    }
    assert "mn1" in constants.STORE_TIMEFRAMES
    assert models._VARIABLE_DURATION_TIMEFRAMES == frozenset({"mn1"})  # noqa: SLF001
    assert set(models.VALID_TIMEFRAMES) == (
        set(constants.STORE_TIMEFRAMES) - set(models._VARIABLE_DURATION_TIMEFRAMES)  # noqa: SLF001
    )


def test_valid_timeframes_has_a_single_definition() -> None:
    """#514: the execution vocabulary is defined once in
    ``shared.constants``; ``shared.models`` re-exports it so the two modules
    cannot drift into separate sources of truth."""
    from shared import constants, models

    assert models.VALID_TIMEFRAMES is constants.VALID_TIMEFRAMES
    assert (
        models.VARIABLE_DURATION_TIMEFRAMES
        is constants.VARIABLE_DURATION_TIMEFRAMES
    )


def test_store_timeframes_have_explicit_execution_classification() -> None:
    """Every store timeframe must be classified EXPLICITLY as fixed- or
    variable-duration — inferring fixed duration from ``<n><unit>`` grammar
    would let a future variable-duration token spelled like ``3m`` leak into
    ``VALID_TIMEFRAMES`` and give live paths a fabricated bar length (#488
    pre-mortem)."""
    from shared import constants, models

    variable = set(models._VARIABLE_DURATION_TIMEFRAMES)  # noqa: SLF001
    fixed = set(models._FIXED_DURATION_TIMEFRAMES)  # noqa: SLF001
    assert variable.isdisjoint(fixed)
    assert variable | fixed == set(constants.STORE_TIMEFRAMES)
    # Fixed tokens must really parse as bar lengths — a variable-duration
    # label filed under "fixed" would otherwise fabricate a duration.
    import re

    bar_re = re.compile(r"^\d+[smhdw]$")
    for tf in fixed - {"tick", "s1"}:
        assert bar_re.match(tf), tf


def test_execution_paths_import_timeframes_from_models_not_constants() -> None:
    """``shared.constants.STORE_TIMEFRAMES`` is the STORE vocabulary and
    still contains ``mn1``; execution-path modules must take the narrower
    ``shared.models.VALID_TIMEFRAMES`` or a variable-duration token can be
    treated as executable (#488)."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    offenders: list[str] = []
    for package in ("live_runner", "runner", "risk"):
        for path in (root / package).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            rel = path.relative_to(root)
            for match in re.finditer(
                r"from\s+shared\.constants\s+import\s+([^#\n]+)", text
            ):
                if re.search(r"\b(?:VALID_TIMEFRAMES|STORE_TIMEFRAMES)\b", match.group(1)):
                    line = text[: match.start()].count("\n") + 1
                    offenders.append(f"{rel}:{line}")
            # The store vocabulary must not leak in by any other spelling:
            # a star import, or attribute access through `shared.constants`
            # or an alias of it (`constants`, `shared_constants`, `_constants`,
            # ...). Only `models.VALID_TIMEFRAMES` / `shared.models.` resolve
            # to the execution set.
            for match in re.finditer(
                r"from\s+shared\.constants\s+import\s+\*", text
            ):
                line = text[: match.start()].count("\n") + 1
                offenders.append(f"{rel}:{line}")
            for match in re.finditer(
                r"\b(?!models\b|shared\.models\b)[A-Za-z_][\w.]*"
                r"\.(?:VALID_TIMEFRAMES|STORE_TIMEFRAMES)\b",
                text,
            ):
                line = text[: match.start()].count("\n") + 1
                offenders.append(f"{rel}:{line}")
    assert offenders == [], (
        "execution-path modules must import VALID_TIMEFRAMES from "
        f"shared.models, not shared.constants (STORE_TIMEFRAMES): {offenders}"
    )
