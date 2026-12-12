from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import runner.cli as runner_cli
from shared.models import BacktestMeta, BacktestResult, EquityPoint, Trade, TradeExit


class _DummyEngine:
    name = "pynecore"

    def validate_config(self, config):
        return []

    def run(self, config, strategy_path: str, progress_callback=None):
        return BacktestResult(
            meta=BacktestMeta(
                id="cli-demo",
                created_at="2026-03-09T10:00:00Z",
                engine=self.name,
                strategies=[config.strategy_name],
                backtest_start=config.start_date,
                backtest_end=config.end_date,
                initial_capital=config.initial_capital,
                signal_exit_fill=config.signal_exit_fill,
                data={
                    "symbols": config.symbols,
                    "timeframes": [config.timeframe],
                    "source": "test",
                },
                parameters=config.parameters,
            ),
            trades=[
                Trade(
                    id=1,
                    symbol=config.symbols[0],
                    direction="LONG",
                    entry_time=config.start_date,
                    entry_price=100.0,
                    quantity=10.0,
                    exits=[
                        TradeExit(
                            time=config.end_date,
                            price=105.0,
                            quantity=10.0,
                            pnl=5000.0,
                        )
                    ],
                    pnl=5000.0,
                )
            ],
            equity_curve=[
                EquityPoint(time="2024-01-01T00:00:00+00:00", equity=config.initial_capital),
                EquityPoint(time="2024-02-01T00:00:00+00:00", equity=config.initial_capital * 1.05),
            ],
            stats={"engine_metric": 99, "total_pnl": -1.0},
        )


@pytest.mark.parametrize(
    ("attribute", "value"),
    [
        ("fee_rate", -0.001),
        ("fee_rate", float("nan")),
        ("fee_rate", float("inf")),
        ("fee_flat_per_trade", -1.0),
        ("fee_flat_per_trade", float("nan")),
        ("fee_flat_per_trade", float("inf")),
        ("fee_rate", True),
        ("fee_rate", False),
        ("fee_flat_per_trade", True),
        ("fee_flat_per_trade", False),
    ],
)
def test_fee_cli_rejects_invalid_fee_values(attribute: str, value: object) -> None:
    args = SimpleNamespace(
        fee_rate=None,
        fee_flat_per_trade=None,
        fees_zero=False,
    )
    setattr(args, attribute, value)

    with pytest.raises(ValueError, match="finite and non-negative"):
        runner_cli._fee_params_from_args(args)


def test_fee_cli_accepts_valid_fee_values() -> None:
    args = SimpleNamespace(
        fee_rate=0.001,
        fee_flat_per_trade=2.0,
        fees_zero=False,
    )

    assert runner_cli._fee_params_from_args(args) == {
        "fee_rate": 0.001,
        "fee_flat_per_trade": 2.0,
    }


def test_cmd_run_persists_canonical_stats(monkeypatch, tmp_path: Path):
    output_path = tmp_path / "cli-demo.trades.json"

    monkeypatch.setattr(runner_cli, "get_engine", lambda _: _DummyEngine())
    monkeypatch.setattr(runner_cli, "ensure_backtest_data", lambda **_kwargs: [])

    args = SimpleNamespace(
        engine="pynecore",
        strategy="strategies/demo.py",
        symbols=["AAPL"],
        timeframe="1d",
        start="2024-01-01",
        end="2024-02-01",
        capital=100000.0,
        risk_pct=None,
        max_position_exposure_pct=None,
        max_leverage=None,
        data_dir="",
        params=json.dumps({"window": 20}),
        name="demo",
        output=str(output_path),
    )

    runner_cli.cmd_run(args)

    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert payload["meta"]["parameters"] == {"window": 20}
    assert payload["stats"]["engine_metric"] == 99
    assert payload["stats"]["total_pnl"] == 5000.0
    assert payload["stats"]["cagr"] > 0
    assert payload["stats"]["total_return"] == 0.05


def test_cmd_run_records_not_modeled_slippage_note_for_out_of_scope_engine(
    monkeypatch, tmp_path: Path
):
    """#130: engines outside native/signal-replay get an explicit 'not
    modeled' slippage record — never silence."""
    output_path = tmp_path / "cli-demo.trades.json"

    monkeypatch.setattr(runner_cli, "get_engine", lambda _: _DummyEngine())
    monkeypatch.setattr(runner_cli, "ensure_backtest_data", lambda **_kwargs: [])

    args = SimpleNamespace(
        engine="pynecore",
        strategy="strategies/demo.py",
        symbols=["AAPL"],
        timeframe="1d",
        start="2024-01-01",
        end="2024-02-01",
        capital=100000.0,
        risk_pct=None,
        max_position_exposure_pct=None,
        max_leverage=None,
        data_dir="",
        params="{}",
        name="demo",
        output=str(output_path),
        slippage=None,
        slippage_bps=None,
        slippage_default_bps=None,
    )

    runner_cli.cmd_run(args)

    payload = json.loads(output_path.read_text(encoding="utf-8"))
    slippage = payload["meta"]["data"]["slippage"]
    assert slippage["models"] == {}
    assert "does not apply a slippage model" in slippage["note"]


def _slippage_args(**overrides):
    base = dict(
        engine="pynecore",
        strategy="strategies/demo.py",
        symbols=["AAPL"],
        timeframe="1d",
        start="2024-01-01",
        end="2024-02-01",
        capital=100000.0,
        risk_pct=None,
        max_position_exposure_pct=None,
        max_leverage=None,
        data_dir="",
        params="{}",
        name="demo",
        output="",
        result_id="",
        skip_sqlite=True,
        keep_indicators=False,
        progress_stdout=False,
        intrabar_resolution="open_close",
        universe_source="",
        universe_as_of="",
        universe_membership="",
        universe_source_name="",
        fee_rate=None,
        fee_flat_per_trade=None,
        fees_zero=False,
        slippage=None,
        slippage_bps=None,
        slippage_default_bps=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_cmd_run_rejects_declared_slippage_on_out_of_scope_engine(
    monkeypatch, tmp_path: Path
):
    """#130: ``run --engine pynecore --slippage-bps 5`` must fail closed —
    the frozen engine has no slippage path, so the flag would be silently ignored."""
    monkeypatch.setattr(runner_cli, "get_engine", lambda _: _DummyEngine())
    monkeypatch.setattr(runner_cli, "ensure_backtest_data", lambda **_kwargs: [])

    args = _slippage_args(slippage="bps", slippage_bps=5.0)
    with pytest.raises(ValueError, match="does not model slippage"):
        runner_cli.cmd_run(args)


def test_cmd_run_allows_explicit_none_slippage_on_out_of_scope_engine(
    monkeypatch, tmp_path: Path
):
    """``slippage='none'`` declares the gross behaviour the frozen engines already
    have — allowed, and still recorded as 'not modeled'."""
    output_path = tmp_path / "cli-demo.trades.json"
    monkeypatch.setattr(runner_cli, "get_engine", lambda _: _DummyEngine())
    monkeypatch.setattr(runner_cli, "ensure_backtest_data", lambda **_kwargs: [])

    args = _slippage_args(slippage="none", output=str(output_path))
    runner_cli.cmd_run(args)

    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert "does not apply a slippage model" in payload["meta"]["data"]["slippage"]["note"]
    assert payload["meta"]["data"]["pnl_basis"]["slippage_embedded"] is False


def test_cmd_run_forwards_slippage_flags_into_params(monkeypatch, tmp_path: Path):
    """Mutant guard: the CLI slippage flags must reach engine params."""
    captured: dict[str, object] = {}

    class _CaptureEngine(_DummyEngine):
        name = "native"

        def validate_config(self, config):
            captured["parameters"] = dict(config.parameters)
            return []

    monkeypatch.setattr(runner_cli, "get_engine", lambda _: _CaptureEngine())
    monkeypatch.setattr(runner_cli, "ensure_backtest_data", lambda **_kwargs: [])

    args = _slippage_args(
        slippage="bps",
        slippage_bps=7.5,
        slippage_default_bps=2.5,
        output=str(tmp_path / "out.json"),
    )
    runner_cli.cmd_run(args)

    params = captured["parameters"]
    assert params["slippage"] == "bps"
    assert params["slippage_bps"] == 7.5
    assert params["slippage_default_bps"] == 2.5


@pytest.mark.parametrize("slippage", ["none", "zero", "auto"])
def test_slippage_params_reject_conflicts_with_bps(slippage):
    """``--slippage none/zero/auto`` combined with ``--slippage-bps`` is a
    contradiction and must fail closed. Kills the mutant that deleted the
    conflict checks in ``_slippage_params_from_args``."""
    args = SimpleNamespace(
        slippage=slippage,
        slippage_bps=5.0,
        slippage_default_bps=None,
    )
    with pytest.raises(ValueError, match="conflicts"):
        runner_cli._slippage_params_from_args(args)


def test_slippage_params_accept_complementary_flags():
    """``--slippage bps`` with ``--slippage-bps`` is the intended pairing,
    and ``--slippage-default-bps`` alone is not a conflict."""
    args = SimpleNamespace(
        slippage="bps",
        slippage_bps=5.0,
        slippage_default_bps=2.0,
    )
    assert runner_cli._slippage_params_from_args(args) == {
        "slippage": "bps",
        "slippage_bps": 5.0,
        "slippage_default_bps": 2.0,
    }
    args = SimpleNamespace(
        slippage=None,
        slippage_bps=None,
        slippage_default_bps=2.0,
    )
    assert runner_cli._slippage_params_from_args(args) == {
        "slippage_default_bps": 2.0,
    }


def test_cmd_run_records_universe_provenance(monkeypatch, tmp_path: Path):
    """The persisted artifact must carry the real universe-provenance
    record — an operator who declared nothing gets ``undeclared`` plus the
    honest disclosure, not a stub. Kills the mutant that replaced the
    ``universe_provenance`` call with static content."""
    output_path = tmp_path / "cli-demo.trades.json"
    monkeypatch.setattr(runner_cli, "get_engine", lambda _: _DummyEngine())
    monkeypatch.setattr(runner_cli, "ensure_backtest_data", lambda **_kwargs: [])

    args = _slippage_args(output=str(output_path))
    runner_cli.cmd_run(args)

    payload = json.loads(output_path.read_text(encoding="utf-8"))
    provenance = payload["meta"]["data"]["universe_provenance"]
    assert provenance["membership_basis"] == "undeclared"
    assert provenance["provider"] == "cli:--symbols"
    assert provenance["symbol_count"] == 1
    assert provenance["symbols"] == ["AAPL"]
    assert provenance["window"] == {
        "start": "2024-01-01T00:00:00+00:00",
        "end": "2024-02-01T00:00:00+00:00",
    }
    assert "no statement about when its membership was determined" in (
        provenance["disclosure"]
    )


def test_cmd_walkforward_forwards_slippage_flags(monkeypatch, capsys):
    captured: dict[str, object] = {}

    def fake_run_walkforward(**kwargs):
        captured.update(kwargs)
        return {"mode": "strategy", "summary": {}, "output_path": ""}

    monkeypatch.setattr(runner_cli, "run_walkforward", fake_run_walkforward)

    args = SimpleNamespace(
        strategy="strategies/demo.py",
        engine="native",
        symbols="SPY",
        timeframe="1d",
        start="2020-01-01",
        end="2022-01-01",
        capital=100000.0,
        train_months=12,
        test_months=3,
        step_months=None,
        purge_days=0,
        embargo_days=0,
        risk_pct=None,
        max_position_exposure_pct=None,
        max_leverage=None,
        intrabar_resolution="open_close",
        params="{}",
        data_dir="",
        output_dir="",
        fee_rate=None,
        fee_flat_per_trade=None,
        fees_zero=False,
        slippage="bps",
        slippage_bps=7.5,
        slippage_default_bps=None,
    )
    runner_cli.cmd_walkforward(args)

    assert captured["params"]["slippage"] == "bps"
    assert captured["params"]["slippage_bps"] == 7.5


def test_cmd_grid_forwards_slippage_flags(monkeypatch):
    captured: dict[str, object] = {}

    def fake_run_backtest_grid(**kwargs):
        captured.update(kwargs)
        return {"runs": [], "failed": 0}

    monkeypatch.setattr(runner_cli, "run_backtest_grid", fake_run_backtest_grid)

    args = SimpleNamespace(
        strategy="strategies/demo.py",
        symbols="SPY",
        timeframes="1d",
        start="2020-01-01",
        end="2021-01-01",
        engine="native",
        capital=100000.0,
        risk_pct=None,
        max_position_exposure_pct=None,
        max_leverage=None,
        intrabar_resolution="open_close",
        params="{}",
        output_dir="",
        data_dir="",
        max_workers=1,
        timeout_seconds=60,
        resume=False,
        subprocess=False,
        skip_sqlite=True,
        keep_indicators=False,
        fee_rate=None,
        fee_flat_per_trade=None,
        fees_zero=False,
        slippage="bps",
        slippage_bps=7.5,
        slippage_default_bps=None,
    )
    runner_cli.cmd_grid(args)

    assert captured["params"]["slippage"] == "bps"
    assert captured["params"]["slippage_bps"] == 7.5


def test_cmd_matrix_forwards_slippage_flags(monkeypatch):
    captured: dict[str, object] = {}

    def fake_run_backtest_matrix(**kwargs):
        captured.update(kwargs)
        return {"rows": [], "failed_cells": 0}

    monkeypatch.setattr(runner_cli, "run_backtest_matrix", fake_run_backtest_matrix)

    args = SimpleNamespace(
        strategy=["demo"],
        strategies_dir="strategies",
        symbols="SPY",
        timeframes="1d",
        start="2020-01-01",
        end="2021-01-01",
        engine="native",
        capital=100000.0,
        risk_pct=None,
        max_position_exposure_pct=None,
        max_leverage=None,
        intrabar_resolution="open_close",
        params="{}",
        output_dir="",
        data_dir="",
        max_workers=1,
        timeout_seconds=60,
        resume=False,
        subprocess=False,
        skip_sqlite=True,
        keep_indicators=False,
        fee_rate=None,
        fee_flat_per_trade=None,
        fees_zero=False,
        slippage="bps",
        slippage_bps=7.5,
        slippage_default_bps=None,
    )
    runner_cli.cmd_matrix(args)

    assert captured["params"]["slippage"] == "bps"
    assert captured["params"]["slippage_bps"] == 7.5


def test_run_backtest_grid_rejects_declared_slippage_on_frozen_engine(tmp_path: Path):
    """The grid can target a frozen engine — a declared slippage model must fail
    before any cell runs, not produce gross artifacts."""
    from runner.backtest_grid import run_backtest_grid

    with pytest.raises(ValueError, match="does not model slippage"):
        run_backtest_grid(
            strategy="strategies/demo.py",
            symbols=["SPY"],
            timeframes=["1d"],
            start="2020-01-01",
            end="2021-01-01",
            engine="pynecore",
            params={"slippage": "bps", "slippage_bps": 5.0},
            output_dir=tmp_path,
        )


def test_run_walkforward_rejects_declared_slippage_on_frozen_engine():
    from runner.walkforward import run_walkforward

    class _StubEngine:
        name = "pynecore"

    with pytest.raises(ValueError, match="does not model slippage"):
        run_walkforward(
            strategy="strategies/demo.py",
            engine=_StubEngine(),
            symbols=["SPY"],
            timeframe="1d",
            start="2020-01-01",
            end="2022-01-01",
            params={"slippage_bps": 5.0},
        )


def test_cmd_run_refuses_unapproved_generated_strategy(monkeypatch, tmp_path: Path):
    from runner.approval_gate import StrategyNotApprovedError, mark_generated_strategy

    strategy = tmp_path / "generated.py"
    strategy.write_text("def generate_signals(df, params):\n    return df, df\n", encoding="utf-8")
    mark_generated_strategy(strategy, strategies_root=tmp_path)
    engine_called = False

    def fake_get_engine(_name):
        nonlocal engine_called
        engine_called = True
        return _DummyEngine()

    monkeypatch.setattr(runner_cli, "get_engine", fake_get_engine)
    args = SimpleNamespace(
        engine="pynecore",
        strategy=str(strategy),
        symbols=["AAPL"],
        timeframe="1d",
        start="2024-01-01",
        end="2024-02-01",
        capital=100000.0,
        risk_pct=None,
        max_position_exposure_pct=None,
        max_leverage=None,
        data_dir="",
        params="{}",
        name="generated",
        output=str(tmp_path / "out.json"),
    )

    with pytest.raises(StrategyNotApprovedError):
        runner_cli.cmd_run(args)
    assert engine_called is False


def test_cmd_run_normalizes_timeframe_alias(monkeypatch, tmp_path: Path):
    output_path = tmp_path / "cli-demo-alias.trades.json"
    captured: dict[str, object] = {}

    class _CaptureEngine(_DummyEngine):
        def validate_config(self, config):
            captured["timeframe"] = config.timeframe
            return []

    monkeypatch.setattr(runner_cli, "get_engine", lambda _: _CaptureEngine())
    monkeypatch.setattr(runner_cli, "ensure_backtest_data", lambda **_kwargs: [])

    args = SimpleNamespace(
        engine="pynecore",
        strategy="strategies/demo.py",
        symbols=["AAPL"],
        timeframe="h1",
        start="2024-01-01",
        end="2024-02-01",
        capital=100000.0,
        risk_pct=None,
        max_position_exposure_pct=None,
        max_leverage=None,
        data_dir="",
        params=json.dumps({"window": 20}),
        name="demo",
        output=str(output_path),
    )

    runner_cli.cmd_run(args)

    assert captured["timeframe"] == "1h"
    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert payload["meta"]["data"]["timeframes"] == ["1h"]


def test_cmd_walkforward_maps_cli_args_and_prints_json(monkeypatch, capsys, tmp_path: Path):
    captured: dict[str, object] = {}

    def fake_run_walkforward(**kwargs):
        captured.update(kwargs)
        return {
            "mode": "strategy",
            "summary": {"fold_count": 2, "avg_oos_sharpe": 1.2},
            "output_path": str(tmp_path / "wf.json"),
        }

    monkeypatch.setattr(runner_cli, "get_engine", lambda _: _DummyEngine())
    monkeypatch.setattr(runner_cli, "run_walkforward", fake_run_walkforward)

    args = SimpleNamespace(
        strategy="strategies/demo.py",
        engine="pynecore",
        symbols="SPY,TLT",
        timeframe="d1",
        start="2020-01-01",
        end="2022-01-01",
        capital=100000.0,
        train_months=12,
        test_months=3,
        step_months=3,
        risk_pct=0.01,
        max_position_exposure_pct=1.0,
        max_leverage=2.0,
        intrabar_resolution="open_close",
        params=json.dumps({"window": 20}),
        data_dir="",
        output_dir=str(tmp_path),
    )

    runner_cli.cmd_walkforward(args)

    assert captured["strategy"] == "strategies/demo.py"
    assert captured["symbols"] == ["SPY", "TLT"]
    assert captured["timeframe"] == "1d"
    assert captured["train_months"] == 12
    assert captured["test_months"] == 3
    assert captured["step_months"] == 3
    assert captured["params"] == {"window": 20}
    payload = json.loads(capsys.readouterr().out)
    assert payload["summary"]["fold_count"] == 2


def test_detect_date_range_rejects_missing_data(tmp_path):
    """Regression (F19): no fabricated 2023..2025 fallback."""
    import pytest

    with pytest.raises(ValueError, match="No OHLCV data"):
        runner_cli._detect_date_range(["NOSUCHSYMBOL"], "1d", str(tmp_path))


def test_detect_date_range_rejects_disjoint_symbol_ranges(tmp_path):
    """Regression (F19): disjoint ranges must not flow start>end into configs."""
    import pandas as pd
    import pytest

    from shared import ohlcv_store

    for symbol, month in (("AAA", "2020-01"), ("BBB", "2024-06")):
        stamps = pd.date_range(f"{month}-01", periods=5, freq="D", tz="UTC")
        ohlcv_store.write_frame(
            tmp_path,
            "test",
            symbol,
            "1d",
            pd.DataFrame(
                {
                    "timestamp": stamps,
                    "open": [1.0] * 5,
                    "high": [1.0] * 5,
                    "low": [1.0] * 5,
                    "close": [1.0] * 5,
                    "volume": [1.0] * 5,
                }
            ),
            asset_class="equities",
        )

    with pytest.raises(ValueError, match="disjoint"):
        runner_cli._detect_date_range(["AAA", "BBB"], "1d", str(tmp_path))


def test_detect_date_range_allows_single_day_overlap(tmp_path):
    """``start == end`` is a valid one-day intersection, not disjoint.

    Kills the mutant that flipped ``detected_start > detected_end`` to
    ``>=`` and refused every range whose coverage touches at exactly one
    day.
    """
    import pandas as pd

    from shared import ohlcv_store

    # AAA covers Jan 1-5, BBB covers Jan 5-9: the intersection is Jan 5 only.
    for symbol, start in (("AAA", "2020-01-01"), ("BBB", "2020-01-05")):
        stamps = pd.date_range(start, periods=5, freq="D", tz="UTC")
        ohlcv_store.write_frame(
            tmp_path,
            "test",
            symbol,
            "1d",
            pd.DataFrame(
                {
                    "timestamp": stamps,
                    "open": [1.0] * 5,
                    "high": [1.0] * 5,
                    "low": [1.0] * 5,
                    "close": [1.0] * 5,
                    "volume": [1.0] * 5,
                }
            ),
            asset_class="equities",
        )

    assert runner_cli._detect_date_range(["AAA", "BBB"], "1d", str(tmp_path)) == (
        "2020-01-05",
        "2020-01-05",
    )


def test_detect_date_range_uses_the_dataset_the_engines_would_load(tmp_path):
    """The auto-detected window must come from the dataset ``find_dataset``
    picks, not from the alphabetically-first source.

    SPY is stored under two sources: ``alpaca`` sorts first by path while
    ``selection_rank`` prefers ``dukascopy``. Detecting the alpaca window
    while the engine loads dukascopy produced an auto-detected range that
    lay outside the bars actually backtested. This test fails on the
    pre-fix code (``min(entries, key=path)``).
    """
    from shared import ohlcv_store
    from tests.helpers import write_two_source_dataset

    data_dir = tmp_path / "data"
    write_two_source_dataset(
        data_dir, "SPY", {"alpaca": ("2020-01-01", 250), "dukascopy": ("2022-01-01", 250)}
    )

    entry = ohlcv_store.find_dataset(data_dir, "SPY", "1d")
    assert entry is not None
    assert entry.source == "dukascopy"
    assert runner_cli._detect_date_range(["SPY"], "1d", str(data_dir)) == (
        "2022-01-01",
        "2022-09-07",
    )


def test_detect_date_range_falls_back_to_any_stored_timeframe(tmp_path):
    """The no-data-at-this-timeframe fallback is timeframe-agnostic by
    contract: the best-ranked dataset at ANY stored timeframe still
    contributes its window (the requested timeframe's own miss would
    otherwise fabricate nothing and fail loudly)."""
    import pandas as pd

    from shared import ohlcv_store

    data_dir = tmp_path / "data"
    stamps = pd.date_range("2024-03-01", periods=10, freq="D", tz="UTC")
    ohlcv_store.write_frame(
        data_dir,
        "test",
        "AAA",
        "1d",
        pd.DataFrame(
            {
                "timestamp": stamps,
                "open": [1.0] * 10,
                "high": [1.0] * 10,
                "low": [1.0] * 10,
                "close": [1.0] * 10,
                "volume": [1.0] * 10,
            }
        ),
        asset_class="equities",
    )

    assert runner_cli._detect_date_range(["AAA"], "1h", str(data_dir)) == (
        "2024-03-01",
        "2024-03-10",
    )


class TestMaxPositionPctHelpSemantics:
    """Mutation hardening (F7/D12): the CLI help must pin the flag semantics."""

    def test_help_documents_per_position_cap_not_leverage(self, capsys, monkeypatch):
        """--max-position-pct help must say per-position and deny leverage.

        Kills the mutant that rewrote the help into 'leverage may be applied'
        — the whole F7 defusal rests on the documented semantics.
        """
        from runner.cli import main

        monkeypatch.setattr("sys.argv", ["runner.cli", "run", "--help"])
        with pytest.raises(SystemExit):
            main()
        text = " ".join(capsys.readouterr().out.split())
        assert "Per-position notional cap" in text, (
            "help must state the per-position notional-cap semantics"
        )
        assert "not a leverage grant" in text, (
            "help must explicitly deny the leverage reading"
        )


def test_help_mentions_max_leverage_separately(capsys, monkeypatch):
    """The help must point leverage at --max-leverage, not blur the two.

    Kills the mutant that rewrote the leverage sentence into 'leverage may
    be applied' — blurring the two knobs back into the F7 ambiguity.
    """
    from runner.cli import main

    monkeypatch.setattr("sys.argv", ["runner.cli", "run", "--help"])
    with pytest.raises(SystemExit):
        main()
    text = " ".join(capsys.readouterr().out.split())
    assert "--max-leverage controls leverage separately" in text, (
        "the help must route leverage semantics to --max-leverage"
    )


def _cmd_run_args(output_path: Path, *, engine: str, signal_exit_fill: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        engine=engine,
        strategy="strategies/demo.py",
        symbols=["AAPL"],
        timeframe="1d",
        start="2024-01-01",
        end="2024-02-01",
        capital=100000.0,
        risk_pct=None,
        max_position_exposure_pct=None,
        max_leverage=None,
        data_dir="",
        params="{}",
        name="demo",
        output=str(output_path),
        signal_exit_fill=signal_exit_fill,
    )


class _NativeDummyEngine(_DummyEngine):
    name = "native"


def test_cmd_run_frozen_engine_defaults_signal_exit_fill_close(monkeypatch, tmp_path: Path):
    """#208: a frozen engine with no explicit flag declares the legacy close
    fill it actually simulates, and the persisted meta records it."""
    output_path = tmp_path / "frozen-default.trades.json"
    monkeypatch.setattr(runner_cli, "get_engine", lambda _: _DummyEngine())
    monkeypatch.setattr(runner_cli, "ensure_backtest_data", lambda **_kwargs: [])

    runner_cli.cmd_run(_cmd_run_args(output_path, engine="pynecore"))

    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert payload["meta"]["signal_exit_fill"] == "close"


def test_cmd_run_native_defaults_signal_exit_fill_next_open(monkeypatch, tmp_path: Path):
    output_path = tmp_path / "native-default.trades.json"
    monkeypatch.setattr(runner_cli, "get_engine", lambda _: _NativeDummyEngine())
    monkeypatch.setattr(runner_cli, "ensure_backtest_data", lambda **_kwargs: [])

    runner_cli.cmd_run(_cmd_run_args(output_path, engine="native"))

    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert payload["meta"]["signal_exit_fill"] == "next_open"


def test_cmd_run_survives_sqlite_persist_failure(monkeypatch, tmp_path: Path, caplog):
    """A locked SQLite must not fail a CLI run that wrote its artifact.

    ``backtest_store.save`` writes the artifact first, so a failing row write
    raises ``BacktestSqlitePersistError`` with the JSON already on disk. The
    CLI keeps the pre-S04 semantics (best-effort SQLite): it warns, completes,
    and its "Saved to:" line says the row is missing so a standalone user does
    not read it as a fully persisted run.
    """
    output_path = tmp_path / "cli-demo.trades.json"
    monkeypatch.setattr(runner_cli, "get_engine", lambda _: _DummyEngine())
    monkeypatch.setattr(runner_cli, "ensure_backtest_data", lambda **_kwargs: [])

    real_save = runner_cli.backtest_store.save

    def save_without_sqlite(result, **kwargs):
        kwargs["sqlite"] = False
        written = real_save(result, **kwargs)
        raise runner_cli.backtest_store.BacktestSqlitePersistError(
            "database is locked"
        )

    monkeypatch.setattr(runner_cli.backtest_store, "save", save_without_sqlite)

    with caplog.at_level("INFO", logger="runner.cli"):
        runner_cli.cmd_run(_cmd_run_args(output_path, engine="pynecore"))

    assert output_path.is_file()
    assert any(record.levelname == "WARNING" and "database is locked" in record.message for record in caplog.records)
    # The caveat is its own line. "Saved to:" stays a bare path, because the
    # viewer's run task parses that exact prefix for the artifact path — a
    # decorated path would parse as prose and drop the run's result link.
    caveats = [
        record.getMessage()
        for record in caplog.records
        if record.levelname == "WARNING" and "the SQLite row is missing" in record.getMessage()
    ]
    assert caveats and not any(c.startswith("Saved to:") for c in caveats), caveats
    saved_lines = [
        record.getMessage()
        for record in caplog.records
        if record.levelname == "INFO" and record.getMessage().startswith("Saved to: ")
    ]
    assert saved_lines == [f"Saved to: {output_path}"]

    # The contract the viewer actually consumes: feeding the emitted line back
    # through the run-task parser must still recover the artifact path.
    import viewer.http_helpers as _vh

    parsed = _vh._consume_backtest_line(
        json.dumps({"message": saved_lines[0]}), output_path="", backtest_id=""
    )
    assert parsed is not None
    assert parsed[2] == str(output_path)
    assert parsed[3] == output_path.stem.removesuffix(".trades")


def test_cmd_run_progress_stdout_emits_progress_lines(monkeypatch, tmp_path: Path, capsys):
    """``--progress-stdout`` must print ``PROGRESS:<pct>:<msg>`` lines —
    the viewer's task log parses them."""
    output_path = tmp_path / "cli-demo.trades.json"
    monkeypatch.setattr(runner_cli, "get_engine", lambda _: _DummyEngine())
    monkeypatch.setattr(runner_cli, "ensure_backtest_data", lambda **_kwargs: [])

    args = _cmd_run_args(output_path, engine="pynecore")
    args.progress_stdout = True
    runner_cli.cmd_run(args)

    out = capsys.readouterr().out
    assert "PROGRESS:" in out


def test_cmd_run_frozen_engine_explicit_next_open_fails_loud(monkeypatch, tmp_path: Path):
    """#208: ``--engine pynecore --signal-exit-fill next_open`` must raise in
    the real adapter guard, not silently simulate the legacy fill."""
    from runner.engines.pynecore_adapter import PyneCoreAdapter

    monkeypatch.setattr(runner_cli, "get_engine", lambda _: PyneCoreAdapter())
    monkeypatch.setattr(runner_cli, "ensure_backtest_data", lambda **_kwargs: [])

    with pytest.raises(ValueError, match="next_open"):
        runner_cli.cmd_run(
            _cmd_run_args(
                tmp_path / "frozen-next-open.trades.json",
                engine="pynecore",
                signal_exit_fill="next_open",
            )
        )


def test_default_signal_exit_fill_for_engine_covers_frozen_and_native():
    from runner.engines.contract import default_signal_exit_fill_for_engine

    assert default_signal_exit_fill_for_engine("native") == "next_open"
    assert default_signal_exit_fill_for_engine("pynecore") == "close"
    assert default_signal_exit_fill_for_engine("lean") == "close"
    assert default_signal_exit_fill_for_engine("something-else") == "next_open"


# ─── #431: --rules on every backtest subcommand ─────────────────────────────

_CLI_RULES = '{"broker_volume": {"mode": "round_up", "min_volume": 1, "volume_step": 1}}'


@pytest.mark.parametrize(
    ("argv", "target"),
    [
        (["grid", "--strategy", "strategies/demo.py"], "run_backtest_grid"),
        (["matrix", "--strategy", "demo"], "run_backtest_matrix"),
        (
            [
                "walkforward", "--strategy", "strategies/demo.py", "--symbols", "SPY",
                "--start", "2020-01-01", "--end", "2022-01-01",
            ],
            "run_walkforward",
        ),
    ],
)
def test_rules_flag_reaches_the_runner(monkeypatch, argv, target):
    captured: dict[str, object] = {}

    def fake_runner(**kwargs):
        captured.update(kwargs)
        return {"runs": [], "failed": 0, "failed_cells": 0}

    monkeypatch.setattr(runner_cli, target, fake_runner)

    args = runner_cli.build_parser().parse_args([*argv, "--rules", _CLI_RULES])
    args.func(args)
    assert captured["rules"].broker_volume.mode == "round_up"

    captured.clear()
    args = runner_cli.build_parser().parse_args(argv)
    args.func(args)
    assert captured["rules"] is None, "no --rules flag is the rule-free run"


@pytest.mark.parametrize(
    "raw",
    ['{"broker_volum": {}}', "[1, 2]", "{not json", '{"loss_breaker": {"daily": 0.1}}'],
)
def test_run_refuses_a_malformed_rule_set_before_touching_data(monkeypatch, raw):
    """A typo must fail loudly, never run the backtest rule-free."""

    def fail_if_called(**_kwargs):
        raise AssertionError("no data download for a refused rule set")

    monkeypatch.setattr(runner_cli, "ensure_backtest_data", fail_if_called)
    monkeypatch.setattr(runner_cli, "require_generated_strategy_approval", lambda _s: None)
    args = runner_cli.build_parser().parse_args(
        [
            "run", "--strategy", "strategies/example_sma/example_sma.py",
            "--symbols", "SPY", "--rules", raw,
        ]
    )
    with pytest.raises(ValueError, match=r"--rules|broker_volum|daily"):
        runner_cli.cmd_run(args)
