import csv
import json
from pathlib import Path

import pytest

from runner.backtest_matrix import run_backtest_matrix


def _write_strategy(path: Path, name: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "__init__.py").write_text("", encoding="utf-8")
    (path / f"{name}.py").write_text(
        "STRATEGY_META = {'name': 'Test " + name + "'}\n",
        encoding="utf-8",
    )


def _write_strategy_with_meta(path: Path, name: str, meta: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "__init__.py").write_text("", encoding="utf-8")
    (path / f"{name}.py").write_text(f"STRATEGY_META = {meta}\n", encoding="utf-8")


def test_run_backtest_matrix_runs_selected_strategies_and_writes_outputs(monkeypatch, tmp_path):
    strategies_dir = tmp_path / "strategies"
    _write_strategy(strategies_dir / "sma", "sma")
    _write_strategy(strategies_dir / "rsi", "rsi")
    output_dir = tmp_path / "matrix_out"
    calls = []

    def fake_run_backtest_grid(**kwargs):
        calls.append(kwargs)
        strategy_slug = Path(str(kwargs["strategy"])).parent.name
        return {
            "strategy": str(kwargs["strategy"]),
            "runs": [
                {
                    "symbol": "XAUUSD",
                    "timeframe": "1h",
                    "status": "ok",
                    "total_trades": 1,
                    "total_pnl": 12.5,
                    "net_profit_pct": 1.25,
                    "sharpe_ratio": 0.5,
                    "cagr": 0.1,
                    "max_drawdown_pct": -2.0,
                    "win_rate": 1.0,
                    "daily_return_count": 1,
                    "output": str(kwargs["output_dir"] / f"{strategy_slug}_xauusd_1h.trades.json"),
                }
            ],
            "ok": 1,
            "failed": 0,
            "skipped_existing": 0,
            "requested": 1,
            "matrix_csv": str(kwargs["output_dir"] / "grid_matrix.csv"),
        }

    def fake_load_daily_rows(path, *, strategy, symbol, timeframe):
        return [
            {
                "strategy": strategy,
                "symbol": symbol,
                "timeframe": timeframe,
                "time": "2025-01-01",
                "equity": 100000.0,
                "daily_return": 0.0,
            }
        ]

    monkeypatch.setattr("runner.backtest_matrix.run_backtest_grid", fake_run_backtest_grid)
    monkeypatch.setattr("runner.backtest_matrix._load_daily_rows", fake_load_daily_rows)

    summary = run_backtest_matrix(
        strategy_identifiers=["sma"],
        strategies_dir=strategies_dir,
        symbols=["XAUUSD"],
        timeframes=["1h"],
        start="2025-01-01",
        end="2025-01-31",
        capital=10000.0,
        risk_pct=0.01,
        output_dir=output_dir,
        max_workers=1,
    )

    assert summary["strategies"] == ["sma"]
    assert summary["requested_cells"] == 1
    assert summary["ok_cells"] == 1
    assert summary["failed_cells"] == 0
    assert summary["daily_equity_rows"] == 1
    assert len(calls) == 1
    assert calls[0]["risk_pct"] == 0.01
    assert calls[0]["symbols"] == ["XAUUSD"]
    assert calls[0]["timeframes"] == ["1h"]
    assert (output_dir / "matrix_matrix.csv").exists()
    assert (output_dir / "matrix_daily_equity.csv").exists()
    assert (output_dir / "matrix_summary.json").exists()


def test_run_backtest_matrix_honors_strategy_engine_metadata(monkeypatch, tmp_path):
    strategies_dir = tmp_path / "strategies"
    _write_strategy_with_meta(
        strategies_dir / "intraday_volatility_breakout",
        "intraday_volatility_breakout",
        "{'name': 'intraday_volatility_breakout', 'engine': 'native'}",
    )
    output_dir = tmp_path / "matrix_out"
    calls = []

    def fake_run_backtest_grid(**kwargs):
        calls.append(kwargs)
        return {
            "strategy": str(kwargs["strategy"]),
            "runs": [],
            "ok": 0,
            "failed": 0,
            "skipped_existing": 0,
            "requested": 0,
            "matrix_csv": str(kwargs["output_dir"] / "grid_matrix.csv"),
        }

    monkeypatch.setattr("runner.backtest_matrix.run_backtest_grid", fake_run_backtest_grid)

    summary = run_backtest_matrix(
        strategy_identifiers=["intraday_volatility_breakout"],
        strategies_dir=strategies_dir,
        symbols=["EURUSD"],
        timeframes=["1h"],
        output_dir=output_dir,
        max_workers=1,
    )

    assert summary["strategies"] == ["intraday_volatility_breakout"]
    assert len(calls) == 1
    assert calls[0]["engine"] == "native"


def test_matrix_rejects_declared_slippage_before_any_cell_runs(
    monkeypatch, tmp_path
):
    """#130 pre-flight: a matrix whose first strategy is native but a LATER
    one resolves to a slippage-incapable engine must refuse up front — ``run_backtest_grid``
    re-checks per strategy, but only after earlier strategies' cells were
    already computed and written."""
    strategies_dir = tmp_path / "strategies"
    _write_strategy_with_meta(
        strategies_dir / "native_alpha",
        "native_alpha",
        "{'name': 'native_alpha', 'engine': 'native'}",
    )
    _write_strategy_with_meta(
        strategies_dir / "legacy_beta",
        "legacy_beta",
        "{'name': 'legacy_beta', 'engine': 'legacy_engine'}",
    )
    calls = []

    def fake_run_backtest_grid(**kwargs):
        calls.append(kwargs)
        return {
            "strategy": str(kwargs["strategy"]),
            "runs": [],
            "ok": 0,
            "failed": 0,
            "skipped_existing": 0,
            "requested": 0,
            "matrix_csv": str(kwargs["output_dir"] / "grid_matrix.csv"),
        }

    monkeypatch.setattr("runner.backtest_matrix.run_backtest_grid", fake_run_backtest_grid)

    with pytest.raises(ValueError, match="does not model slippage"):
        run_backtest_matrix(
            strategy_identifiers=["native_alpha", "legacy_beta"],
            strategies_dir=strategies_dir,
            symbols=["XAUUSD"],
            timeframes=["1h"],
            output_dir=tmp_path / "out",
            params={"slippage_bps": 5.0},
            max_workers=1,
        )

    assert calls == [], "the pre-flight must fire before the first cell runs"


def test_run_backtest_matrix_reports_strategy_failure(monkeypatch, tmp_path):
    strategies_dir = tmp_path / "strategies"
    _write_strategy(strategies_dir / "broken", "broken")
    output_dir = tmp_path / "matrix_out"

    def fake_run_backtest_grid(**kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("runner.backtest_matrix.run_backtest_grid", fake_run_backtest_grid)

    summary = run_backtest_matrix(
        strategy_identifiers=["broken"],
        strategies_dir=strategies_dir,
        symbols=["XAUUSD"],
        timeframes=["1h"],
        output_dir=output_dir,
        max_workers=1,
    )

    assert summary["requested_cells"] == 1
    assert summary["ok_cells"] == 0
    assert summary["failed_cells"] == 1
    assert summary["runs"][0]["status"] == "failed"
    assert "boom" in summary["runs"][0]["error"]


def test_load_daily_rows_reads_date_key_from_daily_equity(tmp_path):
    """Regression (F18): daily_equity writes 'date', not 'time'."""
    from runner.backtest_matrix import _load_daily_rows

    output = tmp_path / "grid_demo_aapl_1h.trades.json"
    output.write_text(
        '{"stats": {"daily_returns": ['
        '{"date": "2024-01-01", "equity": 100000.0, "return": 0.0},'
        '{"date": "2024-01-02", "equity": 101000.0, "return": 0.01}'
        ']}}',
        encoding="utf-8",
    )

    rows = _load_daily_rows(output, strategy="demo", symbol="AAPL", timeframe="1h")

    assert [row["time"] for row in rows] == ["2024-01-01", "2024-01-02"]
    assert rows[0]["equity"] == 100000.0
    assert rows[1]["daily_return"] == 0.01


def test_nested_matrix_workers_cannot_multiply(monkeypatch, tmp_path):
    """The two pools multiply, so the bound belongs in the parent.

    Each of the outer `strategy_workers` tasks calls run_backtest_grid, which
    builds its own pool of `max_workers` threads. Both numbers were independently
    bounded and nothing related them, so `--max-workers 8` with four strategies
    asked for 32 concurrent workers on a 4-core host.

    A previous attempt guarded inside each worker instead. That is per-worker
    rather than per-run, and its tests were heavy enough to OOM-kill the host
    twice, so it was discarded. This one is arithmetic in the parent and spawns
    nothing.
    """
    strategies_dir = tmp_path / "strategies"
    for name in ("alpha", "beta", "gamma", "delta"):
        d = strategies_dir / name
        d.mkdir(parents=True)
        (d / f"{name}.py").write_text("def generate_signals(*a, **k):\n    return []\n")
    output_dir = tmp_path / "out"

    seen_workers: list[int] = []

    def fake_run_backtest_grid(**kwargs):
        seen_workers.append(int(kwargs["max_workers"]))
        slug = Path(str(kwargs["strategy"])).parent.name
        return {
            "strategy": str(kwargs["strategy"]),
            "runs": [
                {
                    "symbol": "XAUUSD",
                    "timeframe": "1h",
                    "status": "ok",
                    "total_trades": 1,
                    "total_pnl": 1.0,
                    "net_profit_pct": 0.1,
                    "sharpe_ratio": 0.5,
                    "cagr": 0.1,
                    "max_drawdown_pct": -1.0,
                    "win_rate": 1.0,
                    "daily_return_count": 1,
                    "output": str(kwargs["output_dir"] / f"{slug}.trades.json"),
                }
            ],
            "ok": 1,
            "failed": 0,
            "skipped_existing": 0,
            "requested": 1,
            "matrix_csv": str(kwargs["output_dir"] / "grid_matrix.csv"),
        }

    monkeypatch.setattr("runner.backtest_matrix.run_backtest_grid", fake_run_backtest_grid)
    monkeypatch.setattr(
        "runner.backtest_matrix._load_daily_rows",
        lambda path, **kw: [
            {
                "strategy": kw.get("strategy", "s"),
                "symbol": "XAUUSD",
                "timeframe": "1h",
                "time": "2025-01-01",
                "equity": 100000.0,
                "daily_return": 0.0,
            }
        ],
    )

    budget = 4
    summary = run_backtest_matrix(
        strategy_identifiers=["alpha", "beta", "gamma", "delta"],
        strategies_dir=strategies_dir,
        symbols=["XAUUSD"],
        timeframes=["1h"],
        output_dir=output_dir,
        max_workers=8,
        strategy_workers=4,
        worker_budget=budget,
    )

    # 4 strategies x 8 workers would be 32.
    assert seen_workers, "the strategies must actually have run"
    assert max(seen_workers) * 4 <= budget, (
        f"nested pools multiplied: {len(seen_workers)} strategies each asking for "
        f"{max(seen_workers)} workers exceeds the budget of {budget}"
    )
    assert all(w == 1 for w in seen_workers), seen_workers
    # The request and the applied value are both recorded, so a run is auditable.
    assert summary["max_workers"] == 8
    assert summary["per_strategy_max_workers"] == 1
    assert summary["effective_total_workers"] == 4
    assert summary["worker_budget"] == budget


def test_single_strategy_run_honours_the_requested_worker_count(monkeypatch, tmp_path):
    """No second pool means nothing to multiply, so nothing is clamped.

    Clamping here would silently reduce a legitimate single-strategy grid run,
    which is not what this guard is for.
    """
    strategies_dir = tmp_path / "strategies"
    d = strategies_dir / "solo"
    d.mkdir(parents=True)
    (d / "solo.py").write_text("def generate_signals(*a, **k):\n    return []\n")

    seen: list[int] = []

    def fake_run_backtest_grid(**kwargs):
        seen.append(int(kwargs["max_workers"]))
        return {
            "strategy": str(kwargs["strategy"]),
            "runs": [
                {
                    "symbol": "XAUUSD",
                    "timeframe": "1h",
                    "status": "ok",
                    "total_trades": 1,
                    "total_pnl": 1.0,
                    "net_profit_pct": 0.1,
                    "sharpe_ratio": 0.5,
                    "cagr": 0.1,
                    "max_drawdown_pct": -1.0,
                    "win_rate": 1.0,
                    "daily_return_count": 1,
                    "output": str(kwargs["output_dir"] / "solo.trades.json"),
                }
            ],
            "ok": 1,
            "failed": 0,
            "skipped_existing": 0,
            "requested": 1,
            "matrix_csv": str(kwargs["output_dir"] / "grid_matrix.csv"),
        }

    monkeypatch.setattr("runner.backtest_matrix.run_backtest_grid", fake_run_backtest_grid)
    monkeypatch.setattr("runner.backtest_matrix._load_daily_rows", lambda path, **kw: [])

    summary = run_backtest_matrix(
        strategy_identifiers=["solo"],
        strategies_dir=strategies_dir,
        symbols=["XAUUSD"],
        timeframes=["1h"],
        output_dir=tmp_path / "out",
        max_workers=12,
        strategy_workers=1,
        worker_budget=4,
    )

    assert seen == [12]
    assert summary["per_strategy_max_workers"] == 12


def test_matrix_summary_counts_reused_unpinned_cells(tmp_path, monkeypatch):
    """``matrix_summary.json`` must count unpinned cells at the TOP level.

    A ``--resume`` matrix over pre-routing artifacts reuses each cell
    through ``run_backtest_grid``: the per-strategy ``grid_summary.json``
    reports ``reused_unpinned_cells``, and the matrix top-level summary
    has to carry the same count — otherwise the file people actually
    read shows zero unpinned cells for a grid that ran entirely unpinned.
    The count is derived from ``ROUTING_MARKERS`` so every marker the
    per-strategy summaries carry (``pin_fallback``,
    ``spec_inexpressible``, ``subprocess_unpinned``,
    ``reused_unpinned``) lands here as ``<marker>_cells``.
    """
    import pandas as pd

    import runner.backtest_grid as bg
    from shared import ohlcv_store
    from shared.models import BacktestMeta, BacktestResult

    strategies_dir = tmp_path / "strategies"
    _write_strategy(strategies_dir / "demo", "demo")
    strategy_file = strategies_dir / "demo" / "demo.py"

    data_dir = tmp_path / "data"
    closes = [float(index + 1) for index in range(5)]
    ohlcv_store.write_frame(
        data_dir,
        "testsrc",
        "AAPL",
        "1d",
        pd.DataFrame(
            {
                "timestamp": pd.date_range(
                    "2024-01-01", periods=5, freq="D", tz="UTC"
                ),
                "open": closes,
                "high": closes,
                "low": closes,
                "close": closes,
                "volume": [1.0] * 5,
            }
        ),
        asset_class="equity",
        region="US",
    )

    output_dir = tmp_path / "matrix_out"
    cell_output_dir = output_dir / "demo"
    # The CellRequest ``run_one_backtest`` builds for this cell — the
    # artifact's recorded identity must match it field-for-field or the
    # resume gate refuses the artifact and the cell recomputes.
    request = bg.CellRequest(
        strategy=str(strategy_file),
        symbol="AAPL",
        timeframe="1d",
        start="2024-01-01",
        end="2024-01-05",
        engine="native",
        capital=100_000.0,
        risk_pct=0.01,
        params={},
        output_dir=cell_output_dir,
        data_dir=str(data_dir),
        skip_existing=True,
        save_sqlite=False,
    )
    identity = bg._cell_identity(request, "2024-01-01", "2024-01-05")
    artifact = BacktestResult(
        meta=BacktestMeta(
            id=bg.build_run_id(str(strategy_file), "AAPL", "1d"),
            created_at="2024-01-06T00:00:00+00:00",
            engine="native",
            strategies=["demo"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-05",
            initial_capital=100_000.0,
            data={"symbols": ["AAPL"], "timeframes": ["1d"]},
        ),
        trades=[],
        equity_curve=[],
        stats={},
    )
    # A PRE-ROUTING artifact: identity stamp but no routing marker and
    # no ``job_spec`` provenance.
    artifact.meta.data = {**artifact.meta.data, "grid_identity": identity}
    artifact.save(bg.output_path_for(cell_output_dir, artifact.meta.id))

    monkeypatch.setattr(
        "runner.backtest_matrix.require_generated_strategy_approval",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(
        "runner.backtest_grid.require_generated_strategy_approval",
        lambda *a, **k: None,
    )

    summary = run_backtest_matrix(
        strategy_identifiers=["demo"],
        strategies_dir=strategies_dir,
        symbols=["AAPL"],
        timeframes=["1d"],
        start="2024-01-01",
        end="2024-01-05",
        output_dir=output_dir,
        data_dir=str(data_dir),
        skip_existing=True,
        save_sqlite=False,
        max_workers=1,
        strategy_workers=1,
    )

    assert summary["runs"][0]["status"] == "skipped_existing"
    assert summary["runs"][0]["reused_unpinned"] is True
    # The per-strategy grid summary already counted it; the matrix
    # top-level summary must too — every ROUTING_MARKERS count is
    # present, the rest zero.
    assert summary["reused_unpinned_cells"] == 1
    assert summary["pin_fallback_cells"] == 0
    assert summary["spec_inexpressible_cells"] == 0
    assert summary["subprocess_unpinned_cells"] == 0


@pytest.mark.parametrize("status", ["ok", "skipped_existing"])
def test_daily_equity_covers_computed_and_reused_cells(monkeypatch, tmp_path, status):
    """A resumed matrix must not drop its reused cells from the daily file.

    The sleeve allocator reads ``matrix_daily_equity.csv``: a file with only the
    cells computed in the last run looks complete and is not.
    """
    strategies_dir = tmp_path / "strategies"
    _write_strategy(strategies_dir / "alpha", "alpha")

    def fake_grid(**kwargs):
        runs = []
        for symbol, cell_status in (("AAPL", status), ("MSFT", "failed")):
            output = kwargs["output_dir"] / f"{symbol}.trades.json"
            output.write_text(
                json.dumps(
                    {
                        "stats": {
                            "daily_returns": [
                                {"date": "2024-01-02", "equity": 101_000.0, "return": 0.01}
                            ]
                        }
                    }
                ),
                encoding="utf-8",
            )
            runs.append(
                {
                    "symbol": symbol,
                    "timeframe": "1h",
                    "status": cell_status,
                    "output": str(output),
                }
            )
        return {"ok": 0, "failed": 1, "skipped_existing": 0, "runs": runs}

    monkeypatch.setattr("runner.backtest_matrix.run_backtest_grid", fake_grid)

    summary = run_backtest_matrix(
        strategies_dir=strategies_dir,
        symbols=["AAPL", "MSFT"],
        timeframes=["1h"],
        output_dir=tmp_path / "out",
    )

    with (tmp_path / "out" / "matrix_daily_equity.csv").open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert [(row["strategy"], row["symbol"], row["equity"]) for row in rows] == [
        ("alpha", "AAPL", "101000")
    ]
    assert summary["daily_equity_rows"] == 1


# ─── #431: per-run rule sets ────────────────────────────────────────────────

_MATRIX_RULES = {"loss_breaker": {"max_drawdown_fraction": 0.1}}


def _empty_grid(calls):
    def fake_run_backtest_grid(**kwargs):
        calls.append(kwargs)
        return {
            "strategy": str(kwargs["strategy"]),
            "runs": [],
            "ok": 0,
            "failed": 0,
            "skipped_existing": 0,
            "requested": 0,
            "matrix_csv": str(kwargs["output_dir"] / "grid_matrix.csv"),
        }

    return fake_run_backtest_grid


def test_run_backtest_matrix_hands_the_rule_set_to_every_strategy_grid(
    monkeypatch, tmp_path
):
    from runner.engines.rules import BacktestRuleSet, canonical_rule_set

    strategies_dir = tmp_path / "strategies"
    for name in ("sma", "rsi"):
        _write_strategy_with_meta(
            strategies_dir / name, name, f"{{'name': '{name}', 'engine': 'native'}}"
        )
    calls: list = []
    monkeypatch.setattr("runner.backtest_matrix.run_backtest_grid", _empty_grid(calls))

    summary = run_backtest_matrix(
        strategies_dir=strategies_dir,
        symbols=["EURUSD"],
        timeframes=["1h"],
        output_dir=tmp_path / "ruled",
        max_workers=1,
        strategy_workers=1,
        rules=_MATRIX_RULES,
    )
    assert len(calls) == 2
    assert all(
        call["rules"] == BacktestRuleSet.model_validate(_MATRIX_RULES) for call in calls
    )
    assert summary["rules"] == canonical_rule_set(_MATRIX_RULES)

    calls.clear()
    rule_free = run_backtest_matrix(
        strategies_dir=strategies_dir,
        symbols=["EURUSD"],
        timeframes=["1h"],
        output_dir=tmp_path / "free",
        max_workers=1,
        strategy_workers=1,
    )
    assert [call["rules"] for call in calls] == [None, None]
    assert "rules" not in rule_free


def test_matrix_refuses_rules_a_strategy_engine_cannot_apply_before_any_cell(
    monkeypatch, tmp_path
):
    strategies_dir = tmp_path / "strategies"
    _write_strategy_with_meta(
        strategies_dir / "native_one", "native_one", "{'name': 'n', 'engine': 'native'}"
    )
    _write_strategy_with_meta(
        strategies_dir / "pine_one", "pine_one", "{'name': 'p', 'engine': 'rule_free_engine'}"
    )

    class _RuleFreeEngine:
        name = "rule_free_engine"

    import runner.backtest_matrix as matrix_module

    real_get_engine = matrix_module.get_engine
    monkeypatch.setattr(
        matrix_module,
        "get_engine",
        lambda name: _RuleFreeEngine() if name == "rule_free_engine" else real_get_engine(name),
    )
    calls: list = []
    monkeypatch.setattr("runner.backtest_matrix.run_backtest_grid", _empty_grid(calls))

    with pytest.raises(ValueError, match="'rule_free_engine' does not apply backtest rules"):
        run_backtest_matrix(
            strategies_dir=strategies_dir,
            symbols=["EURUSD"],
            timeframes=["1h"],
            output_dir=tmp_path / "out",
            max_workers=1,
            rules=_MATRIX_RULES,
        )
    assert calls == [], "no strategy may run rule-free under a ruled matrix"
