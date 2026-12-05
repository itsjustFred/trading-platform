"""Viewer single-backtest dispatch through the job spec (#556).

The viewer's ``POST /api/backtests/run`` used to hand every request to
``python -m runner.cli run``. Requests a ``JobSpec`` can express (single
symbol, native engine, explicit dates, registry strategy, pinned
two-sided data) now dispatch to ``python -m runner.job_viewer run
--spec …``, which runs ``runner.job.run_job`` and persists the result in
the exact contract the viewer parses (``PROGRESS:`` lines, ``Saved to:``,
``*.trades.json``, SQLite). Everything else keeps the ``runner.cli run``
fallback.

The money-path differential below pins the OLD path (``cmd_run`` flag →
``EngineRunRequest`` → engine) against the NEW path (``JobSpec`` →
``run_job`` → same persist contract) on synthetic two-sided data: trades,
equity curve and stats must be identical.
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest

from runner.cli import cmd_run
from runner.engines.registry import get_engine
from runner.job import JobSpec, expand_jobs, resolve_strategy_path, run_job
from runner.run_request import EngineRunRequest, build_backtest_config
from shared import ohlcv_store
from shared.models import BacktestResult
from shared.strategy_registry import DEFAULT_STRATEGIES_DIR

STRATEGY_PATH = DEFAULT_STRATEGIES_DIR / "example_sma" / "example_sma.py"
STRATEGY_SLUG = "example_sma"


def _deterministic_ohlcv(periods: int = 1500) -> pd.DataFrame:
    """Oscillating closes -> repeated SMA crossovers (same shape as the
    job-spec fixture, sized for an hourly run)."""
    closes: list[float] = []
    price = 100.0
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
    timestamps = pd.date_range("2024-01-01", periods=periods, freq="1h", tz="UTC")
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


def _two_sided_frame(periods: int = 1500) -> pd.DataFrame:
    """The same price path on the BID side plus ``ask_*`` a spread above —
    the two-sided layout ``fills: bid_ask`` requires."""
    bid = _deterministic_ohlcv(periods)
    spread = 0.02
    return pd.DataFrame(
        {
            "timestamp": bid["timestamp"],
            "bid_open": bid["open"],
            "bid_high": bid["high"],
            "bid_low": bid["low"],
            "bid_close": bid["close"],
            "bid_volume": bid["volume"],
            "ask_open": bid["open"] + spread,
            "ask_high": bid["high"] + spread,
            "ask_low": bid["low"] + spread,
            "ask_close": bid["close"] + spread,
            "ask_volume": bid["volume"],
        }
    )


@pytest.fixture
def store(tmp_path: Path) -> tuple[Path, str]:
    """A tiny synthetic TWO-SIDED OHLCV store under tmp_path."""
    ohlcv_store.write_frame(
        tmp_path,
        "testsrc",
        "PARITY",
        "1h",
        _two_sided_frame(),
        asset_class="equities",
    )
    from runner.job import manifest_sha256

    return tmp_path, manifest_sha256(tmp_path, "testsrc")


@pytest.fixture
def single_price_store(tmp_path: Path) -> Path:
    """A single-price OHLCV store: plain OHLC, no ``ask_*`` columns."""
    ohlcv_store.write_frame(
        tmp_path,
        "testsrc",
        "PARITY",
        "1h",
        _deterministic_ohlcv(),
        asset_class="equities",
    )
    return tmp_path


_VIEWER_PARAMS = {"fast_length": 5, "slow_length": 20}
_VIEWER_KWARGS = {
    "engine": "native",
    "symbols": ["PARITY"],
    "timeframe": "1h",
    "start": "2024-01-01",
    "end": "2024-03-01",
    "capital": 50_000.0,
    "risk_per_trade_pct": 0.005,
    "max_position_pct": 0.5,
    "max_leverage": 2.0,
    "modeling_resolution": "open_close",
    "parameters": dict(_VIEWER_PARAMS),
}


def _cli_namespace(**overrides: Any) -> SimpleNamespace:
    """The argparse namespace ``runner.cli run`` sees for a viewer request."""
    values: dict[str, Any] = {
        "engine": "native",
        "strategy": str(STRATEGY_PATH),
        "symbols": ["PARITY"],
        "timeframe": "1h",
        "start": "2024-01-01",
        "end": "2024-03-01",
        "capital": 50_000.0,
        "risk_pct": 0.005,
        "max_position_exposure_pct": 0.5,
        "max_leverage": 2.0,
        "intrabar_resolution": "open_close",
        "signal_exit_fill": "",
        "name": "",
        "output": "",
        "result_id": "",
        "skip_sqlite": True,
        "keep_indicators": False,
        "progress_stdout": False,
        "params": json.dumps(_VIEWER_PARAMS),
        "data_dir": "",
        "fee_rate": 0.001,
        "fee_flat_per_trade": None,
        "fees_zero": False,
        "slippage": None,
        "slippage_bps": None,
        "slippage_default_bps": None,
        "universe_source": "",
        "universe_as_of": "",
        "universe_membership": "",
        "universe_source_name": "",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _trade_signature(result: BacktestResult) -> list[tuple]:
    """The money-path identity of a result: every trade field that decides PnL."""
    return [
        (
            trade.id,
            trade.symbol,
            trade.direction,
            trade.entry_time,
            trade.entry_price,
            trade.quantity,
            tuple(
                (exit_.time, exit_.price, exit_.quantity, exit_.pnl, exit_.reason)
                for exit_ in trade.exits
            ),
            trade.pnl,
            trade.net_pnl,
            trade.fees,
            trade.exit_reason,
            trade.holding_bars,
        )
        for trade in result.trades
    ]


def _equity_signature(result: BacktestResult) -> list[tuple]:
    return [(point.time, point.equity) for point in result.equity_curve]


# ─── Differential: legacy cmd_run path vs job-spec path ─────────────────────


def test_cmd_run_and_run_job_produce_identical_money_path(store, tmp_path):
    """OLD path (``runner.cli run`` flags → ``cmd_run`` → engine) vs NEW
    path (``JobSpec`` → ``run_job`` → engine) on synthetic two-sided data.

    Passes on the pre-change code: both entry points already share
    ``build_backtest_config``; this pins that the viewer's flag mapping
    and the spec mapping resolve the SAME engine config and therefore the
    same trades, equity curve and stats. ``stats`` may differ only by the
    additive ``price_basis`` key ``run_job`` records.
    """
    data_root, sha = store

    # OLD: exactly what the viewer subprocess runs today.
    old_out = tmp_path / "old.trades.json"
    cmd_run(
        _cli_namespace(
            data_dir=str(data_root),
            output=str(old_out),
        )
    )
    old = BacktestResult.load(old_out)
    assert old.trades, "fixture must produce trades for the differential to mean anything"

    # NEW: the spec the viewer gate would emit for the same request.
    spec = JobSpec.model_validate(
        {
            "version": 1,
            "strategy": STRATEGY_SLUG,
            "engine": "platform",
            "params": dict(_VIEWER_PARAMS),
            "symbols": ["PARITY"],
            "timeframes": ["1h"],
            "range": {"from": "2024-01-01", "to": "2024-03-01"},
            "data": {"source": "testsrc", "manifest_sha": sha},
            "fills": "bid_ask",
            "initial_capital": 50_000.0,
            "risk_per_trade_pct": 0.005,
            "max_position_exposure_pct": 0.5,
            "max_leverage": 2.0,
            "modeling_resolution": "open_close",
            "fees": {"rate": 0.001},
        }
    )
    job_result = run_job(spec, tmp_path / "job-out", data_dir=data_root)
    new = BacktestResult.load(job_result.result_path)

    assert _trade_signature(old) == _trade_signature(new)
    assert _equity_signature(old) == _equity_signature(new)
    new_stats = {k: v for k, v in new.stats.items() if k != "price_basis"}
    assert new_stats == old.stats
    # The additive provenance the job path records is explicit, not silent.
    assert new.stats["price_basis"] == {"PARITY": "bid_ask"}


def test_viewer_flag_request_and_job_spec_build_identical_engine_config(store):
    """The viewer's flag mapping (what ``cmd_run`` builds from
    ``EngineRunRequest``) and the spec mapping (``run_job``'s
    ``EngineRunRequest``) must resolve the same ``BacktestConfig``.

    ``data_dir``/``data_source`` are excluded: the legacy request always
    leaves them empty (engine defaults) while the spec pins the resolved
    store — the gate separately proves the pinned source selects the same
    datasets the unfiltered legacy lookup would.
    """
    data_root, _sha = store
    from runner.job_viewer import viewer_job_spec

    spec = viewer_job_spec(
        strategy_path=STRATEGY_PATH,
        engine="native",
        symbols=["PARITY"],
        timeframe="1h",
        start="2024-01-01",
        end="2024-03-01",
        capital=50_000.0,
        risk_per_trade_pct=0.005,
        max_position_pct=0.5,
        max_leverage=2.0,
        modeling_resolution="open_close",
        parameters={**_VIEWER_PARAMS, "fee_rate": 0.001},
        data_dir=data_root,
    )
    assert spec is not None
    job = expand_jobs(spec)[0]
    from runner import job as job_module

    strategy_path = resolve_strategy_path(job.strategy)
    spec_request = job_module._engine_run_request(
        job,
        strategy_path,
        Path(data_root),
        job_module._engine_parameters(job, strategy_path),
    )

    # What cmd_run builds for the same viewer request (mirrors
    # runner/cli.py::cmd_run's EngineRunRequest literal).
    from runner.engines.base import resolve_strategy_parameters

    cli_request = EngineRunRequest(
        engine_name="native",
        strategy_name=Path(STRATEGY_PATH).stem,
        symbols=("PARITY",),
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-03-01",
        initial_capital=50_000.0,
        risk_per_trade_pct=0.005,
        max_position_exposure_pct=0.5,
        max_leverage=2.0,
        modeling_resolution="open_close",
        signal_exit_fill=None,
        data_dir="",
        parameters=resolve_strategy_parameters(
            STRATEGY_PATH, {**_VIEWER_PARAMS, "fee_rate": 0.001}
        ),
    )

    engine = get_engine("native")
    spec_config = build_backtest_config(spec_request, engine=engine)
    cli_config = build_backtest_config(cli_request, engine=engine)
    spec_dump = spec_config.model_dump()
    cli_dump = cli_config.model_dump()
    for key in ("data_dir", "data_source"):
        spec_dump.pop(key)
        cli_dump.pop(key)
    assert spec_dump == cli_dump


# ─── The expressibility gate ────────────────────────────────────────────────


def test_viewer_job_spec_expressible_request(store):
    from runner.job_viewer import viewer_job_spec

    data_root, _sha = store
    spec = viewer_job_spec(
        strategy_path=STRATEGY_PATH,
        engine="native",
        symbols=["PARITY"],
        timeframe="1h",
        start="2024-01-01",
        end="2024-03-01",
        capital=50_000.0,
        risk_per_trade_pct=0.005,
        max_position_pct=0.5,
        max_leverage=2.0,
        modeling_resolution="open_close",
        parameters=dict(_VIEWER_PARAMS),
        data_dir=data_root,
    )
    assert spec is not None
    assert spec.strategy == STRATEGY_SLUG
    assert spec.engine == "platform"
    assert spec.symbols == ["PARITY"]
    assert spec.timeframes == ["1h"]
    assert spec.range.start.isoformat() == "2024-01-01"
    assert spec.range.end.isoformat() == "2024-03-01"
    assert spec.data.source == "testsrc"
    assert spec.fills == "bid_ask"
    assert spec.initial_capital == 50_000.0
    assert spec.risk_per_trade_pct == 0.005
    assert spec.max_position_exposure_pct == 0.5
    assert spec.max_leverage == 2.0
    assert spec.modeling_resolution == "open_close"
    assert spec.params == _VIEWER_PARAMS
    assert spec.is_single_job


@pytest.mark.parametrize(
    "overrides",
    [
        {"engine": "lean"},
        {"engine": "pynecore"},
        {"symbols": ["PARITY", "OTHER"]},
        {"symbols": []},
        {"start": ""},
        {"end": ""},
        {"start": "not-a-date"},
        {"end": "2023-12-31"},  # before start
        {"timeframe": "bogus"},
        {"modeling_resolution": "bogus"},
        {"risk_per_trade_pct": 1.5},
        {"capital": 0},
        {"data_source": "other_source"},
    ],
)
def test_viewer_job_spec_inexpressible_requests_fall_back(store, overrides):
    from runner.job_viewer import viewer_job_spec

    data_root, _sha = store
    kwargs = dict(_VIEWER_KWARGS)
    kwargs["strategy_path"] = STRATEGY_PATH
    kwargs["data_dir"] = data_root
    kwargs.update(overrides)
    assert viewer_job_spec(**kwargs) is None


def test_viewer_job_spec_unknown_symbol_falls_back(store):
    from runner.job_viewer import viewer_job_spec

    data_root, _sha = store
    assert (
        viewer_job_spec(
            strategy_path=STRATEGY_PATH,
            **{**_VIEWER_KWARGS, "symbols": ["NOTTHERE"]},
            data_dir=data_root,
        )
        is None
    )


def test_viewer_job_spec_single_price_data_falls_back(single_price_store):
    """``fills: bid_ask`` is enforced; a single-price feed keeps the legacy
    path rather than failing loudly inside run_job."""
    from runner.job_viewer import viewer_job_spec

    assert (
        viewer_job_spec(
            strategy_path=STRATEGY_PATH,
            **_VIEWER_KWARGS,
            data_dir=single_price_store,
        )
        is None
    )


def test_viewer_job_spec_unregistered_strategy_falls_back(store, tmp_path):
    from runner.job_viewer import viewer_job_spec

    stray = tmp_path / "stray.py"
    stray.write_text("def generate_signals(df, params):\n    pass\n")
    data_root, _sha = store
    assert (
        viewer_job_spec(
            strategy_path=stray,
            **_VIEWER_KWARGS,
            data_dir=data_root,
        )
        is None
    )


def test_viewer_job_spec_honours_custom_strategies_dir(store, tmp_path):
    """The gate resolves the registry under the SAME strategies dir the
    viewer uses — a custom ``STRATEGIES_DIR`` must not silently resolve
    against the repo default."""
    from runner.job_viewer import viewer_job_spec

    data_root, _sha = store
    other_dir = tmp_path / "other_strategies"
    (other_dir / "example_sma").mkdir(parents=True)
    (other_dir / "example_sma" / "example_sma.py").write_text(
        STRATEGY_PATH.read_text(encoding="utf-8"), encoding="utf-8"
    )
    # The repo-default path is NOT under other_dir -> inexpressible there.
    assert (
        viewer_job_spec(
            strategy_path=STRATEGY_PATH,
            **_VIEWER_KWARGS,
            data_dir=data_root,
            strategies_dir=other_dir,
        )
        is None
    )
    # ...while the mirrored file under other_dir resolves.
    mirrored = other_dir / "example_sma" / "example_sma.py"
    spec = viewer_job_spec(
        strategy_path=mirrored,
        **_VIEWER_KWARGS,
        data_dir=data_root,
        strategies_dir=other_dir,
    )
    assert spec is not None
    assert spec.strategy == STRATEGY_SLUG


# ─── The child entry: run_job + viewer persist/protocol contract ────────────


def _write_spec_file(spec: JobSpec, path: Path) -> Path:
    path.write_text(spec.model_dump_json(by_alias=True), encoding="utf-8")
    return path


@contextmanager
def _capture_runner_logs():
    """Collect records on the ``trading.runner`` service logger.

    ``get_logger`` sets ``propagate=False``, so ``caplog`` never sees these
    records — attach a handler directly.
    """
    records: list[logging.LogRecord] = []

    class _Collector(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Collector()
    service = logging.getLogger("trading.runner")
    service.addHandler(handler)
    try:
        yield records
    finally:
        service.removeHandler(handler)


def test_run_spec_backtest_persists_viewer_contract(store, tmp_path, monkeypatch):
    """The job-path child must produce exactly what the viewer parses:
    a ``*.trades.json`` artifact, a ``Saved to:`` line and a SQLite row."""
    import runner.job_viewer as job_viewer
    from runner.job_viewer import viewer_job_spec

    data_root, _sha = store
    spec = viewer_job_spec(
        strategy_path=STRATEGY_PATH,
        **{**_VIEWER_KWARGS, "parameters": {**_VIEWER_PARAMS, "fee_rate": 0.001}},
        data_dir=data_root,
    )
    assert spec is not None
    spec_path = _write_spec_file(spec, tmp_path / "job.json")

    backtests_dir = tmp_path / "backtests"
    monkeypatch.setattr(job_viewer, "BACKTESTS_DIR", backtests_dir)
    saved: list[Any] = []
    monkeypatch.setattr(
        job_viewer, "save_result_to_sqlite", lambda result: saved.append(result)
    )

    with _capture_runner_logs() as records:
        output_path = job_viewer.run_spec_backtest(
            spec_path,
            name="example_sma",
            data_dir=data_root,
            backtests_dir=backtests_dir,
            strategies_dir=DEFAULT_STRATEGIES_DIR,
            progress_stdout=False,
        )

    assert output_path.name.endswith(".trades.json")
    assert output_path.parent == backtests_dir
    assert output_path.is_file()
    result = BacktestResult.load(output_path)
    assert result.trades
    assert result.meta.id.startswith("native-")
    assert len(saved) == 1 and saved[0].meta.id == result.meta.id

    # The viewer learns the artifact path from the child's "Saved to:" log
    # line (JSON on stdout in the real subprocess); assert the record the
    # service logger emits.
    assert any(
        record.getMessage().startswith("Saved to: ")
        and str(output_path) in record.getMessage()
        for record in records
    )


def test_run_spec_backtest_progress_stdout(store, tmp_path, monkeypatch, capsys):
    import runner.job_viewer as job_viewer
    from runner.job_viewer import viewer_job_spec

    data_root, _sha = store
    spec = viewer_job_spec(
        strategy_path=STRATEGY_PATH,
        **{**_VIEWER_KWARGS, "parameters": {**_VIEWER_PARAMS, "fee_rate": 0.001}},
        data_dir=data_root,
    )
    assert spec is not None
    spec_path = _write_spec_file(spec, tmp_path / "job.json")

    monkeypatch.setattr(job_viewer, "BACKTESTS_DIR", tmp_path / "backtests")
    monkeypatch.setattr(job_viewer, "save_result_to_sqlite", lambda result: None)

    job_viewer.run_spec_backtest(
        spec_path,
        name="example_sma",
        data_dir=data_root,
        backtests_dir=tmp_path / "backtests",
        strategies_dir=DEFAULT_STRATEGIES_DIR,
        progress_stdout=True,
    )
    out = capsys.readouterr().out
    assert "PROGRESS:" in out


def test_run_spec_backtest_rejects_multi_job_spec(store, tmp_path):
    import runner.job_viewer as job_viewer

    _data_root, sha = store
    spec = JobSpec.model_validate(
        {
            "version": 1,
            "strategy": STRATEGY_SLUG,
            "engine": "platform",
            "params": {},
            "symbols": ["PARITY", "OTHER"],
            "timeframes": ["1h"],
            "range": {"from": "2024-01-01", "to": "2024-03-01"},
            "data": {"source": "testsrc", "manifest_sha": sha},
        }
    )
    spec_path = _write_spec_file(spec, tmp_path / "multi.json")
    with pytest.raises(job_viewer.JobSpecError, match="exactly one job"):
        job_viewer.run_spec_backtest(
            spec_path,
            name="example_sma",
            data_dir=_data_root,
            strategies_dir=DEFAULT_STRATEGIES_DIR,
            progress_stdout=False,
        )


def test_job_viewer_main_cli(store, tmp_path, monkeypatch, capsys):
    import runner.job_viewer as job_viewer
    from runner.job_viewer import viewer_job_spec

    data_root, _sha = store
    spec = viewer_job_spec(
        strategy_path=STRATEGY_PATH,
        **{**_VIEWER_KWARGS, "parameters": {**_VIEWER_PARAMS, "fee_rate": 0.001}},
        data_dir=data_root,
    )
    assert spec is not None
    spec_path = _write_spec_file(spec, tmp_path / "job.json")

    monkeypatch.setattr(job_viewer, "BACKTESTS_DIR", tmp_path / "backtests")
    monkeypatch.setattr(job_viewer, "save_result_to_sqlite", lambda result: None)

    with _capture_runner_logs() as records:
        rc = job_viewer.main(
            [
                "run",
                "--spec",
                str(spec_path),
                "--name",
                "example_sma",
                "--data-dir",
                str(data_root),
                "--backtests-dir",
                str(tmp_path / "backtests"),
                "--strategies-dir",
                str(DEFAULT_STRATEGIES_DIR),
                "--progress-stdout",
            ]
        )
    assert rc == 0
    out = capsys.readouterr().out
    assert "PROGRESS:" in out
    assert any(
        record.getMessage().startswith("Saved to: ") for record in records
    )
