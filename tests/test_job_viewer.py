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

import dataclasses
import json
import logging
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest

import shared.backtest_store
from runner.cli import cmd_run
from runner.engines.registry import get_engine
from runner.fees import ZeroFeeModel
from runner.job import (
    JobSpec,
    expand_jobs,
    manifest_sha256,
    resolve_strategy_path,
    run_job,
)
from runner.run_request import EngineRunRequest, build_backtest_config
from shared import ohlcv_store
from shared.models import BacktestResult, IndicatorSeries
from shared.strategy_registry import DEFAULT_STRATEGIES_DIR
from tests.helpers import deterministic_ohlcv_frame, two_sided_ohlcv_frame

STRATEGY_PATH = DEFAULT_STRATEGIES_DIR / "example_sma" / "example_sma.py"
STRATEGY_SLUG = "example_sma"


@pytest.fixture
def store(tmp_path: Path) -> tuple[Path, str]:
    """A tiny synthetic TWO-SIDED OHLCV store under tmp_path."""
    ohlcv_store.write_frame(
        tmp_path,
        "testsrc",
        "PARITY",
        "1h",
        two_sided_ohlcv_frame(deterministic_ohlcv_frame(periods=1500)),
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
        deterministic_ohlcv_frame(periods=1500),
        asset_class="equities",
    )
    return tmp_path


def _write_gapped_parity_store(data_dir: Path) -> None:
    """Two-sided PARITY/1h data with a 21-day internal hole."""
    frame = two_sided_ohlcv_frame(deterministic_ohlcv_frame(periods=1500))
    timestamps = frame["timestamp"]
    hole = (timestamps >= pd.Timestamp("2024-01-20", tz="UTC")) & (
        timestamps < pd.Timestamp("2024-02-10", tz="UTC")
    )
    frame = frame[~hole].reset_index(drop=True)
    ohlcv_store.write_frame(
        data_dir,
        "testsrc",
        "PARITY",
        "1h",
        frame,
        asset_class="equities",
    )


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


def _request(**overrides: Any):
    """A ``ViewerJobSpecRequest`` for the standard viewer payload."""
    from runner.job_viewer import ViewerJobSpecRequest

    values = {"strategy_path": STRATEGY_PATH, **_VIEWER_KWARGS, **overrides}
    return ViewerJobSpecRequest(**values)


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
        # The differentials below compare every bar against ``run_job``.
        "equity_resolution": "full",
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
    data_root, _sha = store
    # The viewer has no fee/slippage fields on BacktestRunRequest: costs ride
    # inside ``parameters`` on BOTH dispatch projections. Use that exact
    # payload here so the differential exercises what the endpoint sends.
    viewer_params = {**_VIEWER_PARAMS, "fee_rate": 0.001}

    # OLD: exactly what the viewer subprocess runs today.
    old_out = tmp_path / "old.trades.json"
    cmd_run(
        _cli_namespace(
            data_dir=str(data_root),
            output=str(old_out),
            fee_rate=None,
            params=json.dumps(viewer_params),
        )
    )
    old = BacktestResult.load(old_out)
    assert old.trades, "fixture must produce trades for the differential to mean anything"

    # NEW: the spec the viewer gate emits for the same request.
    from runner.job_viewer import viewer_job_spec

    spec = viewer_job_spec(
        _request(parameters=viewer_params),
        data_dir=data_root,
    )
    assert spec is not None
    job_result = run_job(spec, tmp_path / "job-out", data_dir=data_root)
    new = BacktestResult.load(job_result.result_path)

    assert _trade_signature(old) == _trade_signature(new)
    assert _equity_signature(old) == _equity_signature(new)
    new_stats = {k: v for k, v in new.stats.items() if k != "price_basis"}
    assert new_stats == old.stats
    # The additive provenance the job path records is explicit, not silent.
    assert new.stats["price_basis"] == {"PARITY": "bid_ask"}


@pytest.mark.parametrize(
    "modeling_resolution", ["open_close", "main_timeframe", "1h"]
)
def test_viewer_flag_request_and_job_spec_build_identical_engine_config(
    store, modeling_resolution
):
    """The viewer's flag mapping (what ``cmd_run`` builds from
    ``EngineRunRequest``) and the spec mapping (``run_job``'s
    ``EngineRunRequest``) must resolve the same ``BacktestConfig``.

    ``data_dir``/``data_source`` are excluded: the legacy request always
    leaves them empty (engine defaults) while the spec pins the resolved
    store — the gate separately proves the pinned source selects the same
    datasets the unfiltered legacy lookup would. ``modeling_resolution`` is
    parametrized over the plain-bar spellings the gate accepts so a mutant
    that hard-codes ``open_close`` in ``_engine_run_request`` cannot pass.
    """
    data_root, _sha = store
    from runner.job_viewer import viewer_job_spec

    spec = viewer_job_spec(
        _request(
            modeling_resolution=modeling_resolution,
            parameters={**_VIEWER_PARAMS, "fee_rate": 0.001},
        ),
        data_dir=data_root,
    )
    assert spec is not None
    job = expand_jobs(spec)[0]
    from runner import job as job_module

    strategy_path = resolve_strategy_path(job.strategy)
    spec_request = job_module._engine_run_request(
        job,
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
        modeling_resolution=modeling_resolution,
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
    spec = viewer_job_spec(_request(), data_dir=data_root)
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


def test_viewer_job_spec_accepts_utc_datetime_bounds(store):
    """#650 item 5: a UTC datetime range (viewer requests may carry one
    since #637) is what the spec range accepts, so it no longer declines to
    the legacy path."""
    from runner.job_viewer import viewer_job_spec

    data_root, _sha = store
    spec = viewer_job_spec(
        _request(start="2024-01-01T00:00:00Z", end="2024-02-15T12:00:00+00:00"),
        data_dir=data_root,
    )

    assert spec is not None
    assert spec.range.start.isoformat() == "2024-01-01T00:00:00+00:00"
    assert spec.range.end.isoformat() == "2024-02-15T12:00:00+00:00"


@pytest.mark.parametrize(
    ("start", "end"),
    [
        # Naive: the legacy path reads it as UTC, the spec refuses to guess.
        ("2024-01-01T00:00:00", "2024-03-01"),
        # Non-UTC offset.
        ("2024-01-01T00:00:00+02:00", "2024-03-01"),
        # Compact date: not part of the spec grammar.
        ("20240101", "2024-03-01"),
    ],
    ids=["naive", "non-utc", "compact"],
)
def test_viewer_job_spec_declines_bounds_the_spec_range_refuses(store, start, end):
    from runner.job_viewer import viewer_job_spec

    data_root, _sha = store
    assert viewer_job_spec(_request(start=start, end=end), data_dir=data_root) is None


def test_spec_payload_reflects_every_request_field(store):
    """#556: every ``ViewerJobSpecRequest`` field must reach the emitted
    ``JobSpec`` (directly or through the gate). The two dispatch
    projections — spec payload and legacy ``runner.cli`` flags — are
    hand-maintained; a field wired into only one silently splits the
    paths, so this pins the spec side field-by-field and fails on any
    dataclass field the mapping below does not name."""
    from runner.job_viewer import ViewerJobSpecRequest, viewer_job_spec

    data_root, _sha = store
    request = _request(
        capital=12345.0,
        risk_per_trade_pct=0.01,
        max_position_pct=0.7,
        max_leverage=3.0,
        modeling_resolution="main_timeframe",
        parameters={"fast_length": 7, "slow_length": 33, "extra": "x"},
        fees={"rate": 0.002},
        slippage="spread",
        slippage_default_bps=1.5,
        rules={"loss_breaker": {"daily_loss_fraction": 0.03}},
    )
    spec = viewer_job_spec(request, data_dir=data_root)
    assert spec is not None
    # One declaration cannot carry both bps fields (the fixed bps makes the
    # fallback dead), so the fixed-bps field is checked on a second request.
    fixed_bps_spec = viewer_job_spec(
        dataclasses.replace(request, slippage="bps", slippage_bps=4.0, slippage_default_bps=None),
        data_dir=data_root,
    )
    assert fixed_bps_spec is not None

    checks = {
        # strategy_path resolves to the registry slug, not a path.
        "strategy_path": spec.strategy == STRATEGY_SLUG,
        # engine is a gate input; the spec engine is always "platform".
        "engine": spec.engine == "platform",
        "symbols": spec.symbols == ["PARITY"],
        "timeframe": spec.timeframes == ["1h"],
        "start": spec.range.start.isoformat() == "2024-01-01",
        "end": spec.range.end.isoformat() == "2024-03-01",
        "capital": spec.initial_capital == 12345.0,
        "risk_per_trade_pct": spec.risk_per_trade_pct == 0.01,
        "max_position_pct": spec.max_position_exposure_pct == 0.7,
        "max_leverage": spec.max_leverage == 3.0,
        "modeling_resolution": spec.modeling_resolution == "main_timeframe",
        "parameters": spec.params
        == {"fast_length": 7, "slow_length": 33, "extra": "x"},
        # #635: costs map onto the spec's own cost fields.
        "fees": spec.fees == {"rate": 0.002},
        "slippage": spec.slippage == "spread",
        "slippage_bps": fixed_bps_spec.slippage_bps == 4.0,
        "slippage_default_bps": spec.slippage_default_bps == 1.5,
        # #431: the rule set lands on the spec's ``rules`` section.
        "rules": spec.rules is not None
        and spec.rules.loss_breaker is not None
        and spec.rules.loss_breaker.daily_loss_fraction == 0.03,
    }
    fields = set(ViewerJobSpecRequest.__dataclass_fields__)
    assert set(checks) == fields, (
        "ViewerJobSpecRequest fields missing from the spec-payload parity "
        f"map: {sorted(fields - set(checks))}"
    )
    dropped = [name for name, ok in checks.items() if not ok]
    assert not dropped, f"spec payload dropped or misrouted fields: {dropped}"


def test_gate_pin_matches_native_engine_dataset_selection(store, monkeypatch):
    """#556: the spec's pinned ``data.source`` must be the dataset the
    native engine's own unfiltered ``find_dataset`` selection picks —
    with TWO sources in the store, not just the single-source fixture
    every other test uses."""
    import runner.engines.native_adapter as native_adapter
    from runner.job_viewer import viewer_job_spec

    data_root, _sha = store
    ohlcv_store.write_frame(
        data_root,
        "othersrc",
        "PARITY",
        "1h",
        two_sided_ohlcv_frame(deterministic_ohlcv_frame(periods=1500)),
        asset_class="equities",
    )

    selection_calls: list[str] = []
    real_find = ohlcv_store.find_dataset

    def spy(root, symbol, timeframe, **kwargs):
        selection_calls.append(str(kwargs.get("data_source", "")))
        return real_find(root, symbol, timeframe, **kwargs)

    monkeypatch.setattr(ohlcv_store, "find_dataset", spy)

    # What the legacy path's engine resolves for the same coordinates.
    native_adapter.load_ohlcv(
        Path(data_root), "PARITY", "1h", "2024-01-01", "2024-03-01"
    )
    assert selection_calls == [""], (
        "native adapter no longer selects via unfiltered find_dataset; "
        "the gate's pin mirror in _pinned_source must be revisited"
    )

    spec = viewer_job_spec(_request(), data_dir=data_root)
    assert spec is not None
    engine_pick = real_find(data_root, "PARITY", "1h")
    assert engine_pick is not None
    assert spec.data.source == engine_pick.source


def test_window_probe_entry_drops_segments_outside_the_window(store):
    """The two-sidedness probe must not read segments that cannot hold
    in-window rows; metadata gaps keep the segment (fail toward the full
    read ``run_job``'s own probe performs)."""
    from dataclasses import replace

    from runner.job_viewer import _window_probe_entry

    data_root, _sha = store
    entry = ohlcv_store.find_dataset(data_root, "PARITY", "1h")
    assert entry is not None
    fake = replace(
        entry,
        segments=(
            Path("/d/old.parquet"),
            Path("/d/mid.parquet"),
            Path("/d/new.parquet"),
        ),
        file_stats={
            "old.parquet": (10, "2020-01-01T00:00:00+00:00", "2020-02-01T00:00:00+00:00"),
            "mid.parquet": (10, "2024-01-05T00:00:00+00:00", "2024-01-15T00:00:00+00:00"),
            "new.parquet": (10, "2025-01-01T00:00:00+00:00", "2025-02-01T00:00:00+00:00"),
        },
    )
    probe = _window_probe_entry(fake, "2024-01-01", "2024-01-31")
    assert probe.segments == (Path("/d/mid.parquet"),)

    # A segment with no declared stats is always kept.
    gapped = replace(fake, file_stats={"mid.parquet": fake.file_stats["mid.parquet"]})
    probe = _window_probe_entry(gapped, "2024-01-01", "2024-01-31")
    assert set(probe.segments) == {
        Path("/d/old.parquet"),
        Path("/d/mid.parquet"),
        Path("/d/new.parquet"),
    }


def test_manifest_rules_out_ask_side(store):
    """Declared schema alone can prove a dataset single-price; anything
    undeclared falls through to the real frame read."""
    from dataclasses import replace

    from runner.job_viewer import _manifest_rules_out_ask_side

    data_root, _sha = store
    entry = ohlcv_store.find_dataset(data_root, "PARITY", "1h")
    assert entry is not None
    segments = (Path("/d/x.parquet"),)

    single = replace(
        entry,
        segments=segments,
        file_columns={"x.parquet": ("open", "high", "low", "close", "volume")},
    )
    assert _manifest_rules_out_ask_side(single) is True

    two_sided = replace(
        entry,
        segments=segments,
        file_columns={"x.parquet": ("bid_open", "ask_open", "ask_close")},
    )
    assert _manifest_rules_out_ask_side(two_sided) is False

    unknown = replace(entry, segments=segments, file_columns={})
    assert _manifest_rules_out_ask_side(unknown) is False

    partial = replace(
        entry,
        segments=(Path("/d/x.parquet"), Path("/d/y.parquet")),
        file_columns={"x.parquet": ("open", "close")},
    )
    assert _manifest_rules_out_ask_side(partial) is False


@pytest.mark.parametrize(
    "overrides",
    [
        {"engine": "legacy_engine"},
        {"symbols": ["PARITY", "OTHER"]},
        {"symbols": []},
        {"start": ""},
        {"end": ""},
        {"start": "not-a-date"},
        {"end": "2023-12-31"},  # before start
        {"timeframe": "bogus"},
        {"modeling_resolution": "bogus"},
        {"modeling_resolution": "1-lower"},
        {"modeling_resolution": "30m"},
        {"modeling_resolution": "4h"},
        {"risk_per_trade_pct": 1.5},
        {"capital": 0},
        {"data_source": "other_source"},
    ],
)
def test_viewer_job_spec_inexpressible_requests_fall_back(store, overrides):
    from runner.job_viewer import viewer_job_spec

    data_root, _sha = store
    gate_keys = {"data_dir", "strategies_dir", "data_source"}
    request_overrides = {k: v for k, v in overrides.items() if k not in gate_keys}
    gate_overrides = {k: v for k, v in overrides.items() if k in gate_keys}
    assert (
        viewer_job_spec(
            _request(**request_overrides),
            data_dir=data_root,
            **gate_overrides,
        )
        is None
    )


@pytest.mark.parametrize("resolution", ["1-lower", "30m", "4h"])
def test_viewer_job_spec_declines_intrabar_resolution_with_coverage_present(
    store, monkeypatch, resolution
):
    """The plain-bar gate is its own branch, not a side effect of the
    coverage check: with the gap verdict satisfied, an intrabar
    ``modeling_resolution`` must still decline. The fixture store carries no
    finer frame, so without isolating the coverage check it fails first and
    the gate branch is never exercised."""
    import runner.job_viewer as job_viewer

    data_root, _sha = store
    monkeypatch.setattr(job_viewer, "check_backtest_data_gaps", lambda **kwargs: None)

    assert (
        job_viewer.viewer_job_spec(
            _request(modeling_resolution=resolution), data_dir=data_root
        )
        is None
    )
    # The same request on a plain-bar resolution still passes the gate, so
    # the decline above comes from the resolution and nothing else.
    assert (
        job_viewer.viewer_job_spec(
            _request(modeling_resolution="open_close"), data_dir=data_root
        )
        is not None
    )


def test_viewer_job_spec_unknown_symbol_falls_back(store):
    from runner.job_viewer import viewer_job_spec

    data_root, _sha = store
    assert (
        viewer_job_spec(_request(symbols=["NOTTHERE"]), data_dir=data_root)
        is None
    )


def test_viewer_job_spec_single_price_data_falls_back(single_price_store):
    """``fills: bid_ask`` is enforced; a single-price feed keeps the legacy
    path rather than failing loudly inside run_job."""
    from runner.job_viewer import viewer_job_spec

    assert (
        viewer_job_spec(_request(), data_dir=single_price_store)
        is None
    )


def test_viewer_job_spec_empty_window_declines(store):
    """An empty in-window frame is NOT two-sided: the gate fails closed
    instead of passing ``frame.empty`` through to a ``run_job`` that would
    only fail later inside the engine."""
    from runner.job_viewer import viewer_job_spec

    data_root, _sha = store
    request = _request(start="2030-01-01", end="2030-02-01")
    with _capture_runner_logs() as records:
        assert viewer_job_spec(request, data_dir=data_root) is None
    assert any(
        "not two-sided" in record.getMessage() for record in records
    )


def test_viewer_job_spec_no_pinnable_dataset_declines(store, monkeypatch):
    """The "no pinnable dataset" decline is its own gate branch with its
    own log reason — not the generic "window is not two-sided" decline
    the ``_frame_is_two_sided(None, ...)`` fallthrough would produce."""
    import runner.job_viewer as job_viewer

    data_root, _sha = store
    monkeypatch.setattr(job_viewer, "_pinned_source", lambda *a, **k: None)
    with _capture_runner_logs() as records:
        assert job_viewer.viewer_job_spec(_request(), data_dir=data_root) is None
    assert any(
        "no pinnable two-sided dataset" in record.getMessage()
        for record in records
    )


def test_viewer_job_spec_declines_internal_gap_like_cmd_run(tmp_path):
    """The spec gate must not route around ``cmd_run``'s coverage-gap guard."""
    from runner.job_viewer import viewer_job_spec

    _write_gapped_parity_store(tmp_path)
    params = {**_VIEWER_PARAMS, "fee_rate": 0.001}

    namespace = _cli_namespace(
        data_dir=str(tmp_path),
        output=str(tmp_path / "old.trades.json"),
        fee_rate=None,
        params=json.dumps(params),
    )
    with pytest.raises(RuntimeError, match="internal gaps"):
        cmd_run(namespace)

    assert (
        viewer_job_spec(_request(parameters=params), data_dir=tmp_path)
        is None
    )


def test_run_spec_backtest_refuses_internal_gaps_without_saving(
    tmp_path, monkeypatch
):
    """The child path itself fails closed: no trades.json, no SQLite row."""
    import runner.job_viewer as job_viewer

    _write_gapped_parity_store(tmp_path)
    spec = JobSpec.model_validate(
        {
            "version": 1,
            "strategy": STRATEGY_SLUG,
            "engine": "platform",
            "params": {**_VIEWER_PARAMS, "fee_rate": 0.001},
            "symbols": ["PARITY"],
            "timeframes": ["1h"],
            "range": {"from": "2024-01-01", "to": "2024-03-01"},
            "data": {"source": "testsrc", "manifest_sha": manifest_sha256(tmp_path, "testsrc")},
            "fills": "bid_ask",
            "initial_capital": 50_000.0,
            "risk_per_trade_pct": 0.005,
            "max_position_exposure_pct": 0.5,
            "max_leverage": 2.0,
            "modeling_resolution": "open_close",
        }
    )
    spec_path = _write_spec_file(spec, tmp_path / "job.json")
    backtests_dir = tmp_path / "backtests"
    saved: list[BacktestResult] = []
    # The store owns the artifact+SQLite pair, so the spy sits on the store's
    # own write - the name job_viewer no longer binds.
    monkeypatch.setattr(
        shared.backtest_store,
        "save_result_to_sqlite",
        lambda result, **_kwargs: saved.append(result),
    )

    with pytest.raises(RuntimeError, match="internal gaps"):
        job_viewer.run_spec_backtest(
            spec_path,
            name="example_sma",
            data_dir=tmp_path,
            backtests_dir=backtests_dir,
            strategies_dir=DEFAULT_STRATEGIES_DIR,
            progress_stdout=False,
        )

    assert saved == []
    assert not backtests_dir.exists() or not list(backtests_dir.rglob("*.trades.json"))


def test_viewer_job_spec_unregistered_strategy_falls_back(store, tmp_path):
    from runner.job_viewer import viewer_job_spec

    stray = tmp_path / "stray.py"
    stray.write_text("def generate_signals(df, params):\n    pass\n")
    data_root, _sha = store
    assert (
        viewer_job_spec(_request(strategy_path=stray), data_dir=data_root)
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
            _request(),
            data_dir=data_root,
            strategies_dir=other_dir,
        )
        is None
    )
    # ...while the mirrored file under other_dir resolves.
    mirrored = other_dir / "example_sma" / "example_sma.py"
    spec = viewer_job_spec(
        _request(strategy_path=mirrored),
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
        _request(parameters={**_VIEWER_PARAMS, "fee_rate": 0.001}),
        data_dir=data_root,
    )
    assert spec is not None
    spec_path = _write_spec_file(spec, tmp_path / "job.json")

    backtests_dir = tmp_path / "backtests"
    monkeypatch.setattr(job_viewer, "BACKTESTS_DIR", backtests_dir)
    saved: list[Any] = []
    # The store owns the artifact+SQLite pair, so the spy sits on the store's
    # own write - the name job_viewer no longer binds.
    monkeypatch.setattr(
        shared.backtest_store,
        "save_result_to_sqlite",
        lambda result, **_kwargs: saved.append(result),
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
    assert len(saved) == 1
    assert saved[0].meta.id == result.meta.id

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
        _request(parameters={**_VIEWER_PARAMS, "fee_rate": 0.001}),
        data_dir=data_root,
    )
    assert spec is not None
    spec_path = _write_spec_file(spec, tmp_path / "job.json")

    monkeypatch.setattr(job_viewer, "BACKTESTS_DIR", tmp_path / "backtests")
    monkeypatch.setattr(
        shared.backtest_store, "save_result_to_sqlite", lambda *_a, **_kw: None
    )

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


def test_run_spec_backtest_rejects_non_plain_bar_modeling_resolution(
    store, tmp_path
):
    """The child's own plain-bar re-check must fire on a hand-written spec —
    the viewer gate is not the only line of defence (#556)."""
    import runner.job_viewer as job_viewer

    data_root, sha = store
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
            "modeling_resolution": "1-lower",
        }
    )
    spec_path = _write_spec_file(spec, tmp_path / "intrabar.json")
    with pytest.raises(job_viewer.JobSpecError, match="plain-bar"):
        job_viewer.run_spec_backtest(
            spec_path,
            name="example_sma",
            data_dir=data_root,
            backtests_dir=tmp_path / "backtests",
            strategies_dir=DEFAULT_STRATEGIES_DIR,
            progress_stdout=False,
        )


def test_run_spec_backtest_forwards_progress_callback(store, tmp_path, monkeypatch):
    """The engine's ``progress_callback`` must receive what ``run_job``
    was given — the viewer's ``PROGRESS:`` lines depend on the callback
    surviving both hops (``run_spec_backtest`` → ``run_job`` → ``engine.run``)."""
    import runner.job_viewer as job_viewer
    from runner.engines.native_adapter import NativeAdapter
    from runner.job_viewer import viewer_job_spec

    data_root, _sha = store
    spec = viewer_job_spec(
        _request(parameters={**_VIEWER_PARAMS, "fee_rate": 0.001}),
        data_dir=data_root,
    )
    assert spec is not None
    spec_path = _write_spec_file(spec, tmp_path / "job.json")
    monkeypatch.setattr(job_viewer, "BACKTESTS_DIR", tmp_path / "backtests")
    monkeypatch.setattr(
        shared.backtest_store, "save_result_to_sqlite", lambda *_a, **_kw: None
    )

    seen: dict[str, Any] = {}
    original_run = NativeAdapter.run

    def _spy(self, config, strategy_path, progress_callback=None):
        seen["progress_callback"] = progress_callback
        return original_run(self, config, strategy_path, progress_callback)

    monkeypatch.setattr(NativeAdapter, "run", _spy)

    job_viewer.run_spec_backtest(
        spec_path,
        name="example_sma",
        data_dir=data_root,
        backtests_dir=tmp_path / "backtests",
        strategies_dir=DEFAULT_STRATEGIES_DIR,
        progress_stdout=True,
    )
    assert seen["progress_callback"] is job_viewer.emit_progress_stdout


def test_run_spec_backtest_strips_indicators(store, tmp_path, monkeypatch):
    """Same persisted-artifact rule as ``runner.cli run``: indicator
    series never reach the viewer's ``*.trades.json`` even if the engine
    result carries them."""
    import runner.job_viewer as job_viewer
    from runner.job_viewer import viewer_job_spec

    data_root, _sha = store
    spec = viewer_job_spec(
        _request(parameters={**_VIEWER_PARAMS, "fee_rate": 0.001}),
        data_dir=data_root,
    )
    assert spec is not None
    spec_path = _write_spec_file(spec, tmp_path / "job.json")
    monkeypatch.setattr(job_viewer, "BACKTESTS_DIR", tmp_path / "backtests")
    monkeypatch.setattr(
        shared.backtest_store, "save_result_to_sqlite", lambda *_a, **_kw: None
    )

    real_load = BacktestResult.load.__func__

    def _load_with_indicators(cls, path, **kwargs):
        result = real_load(cls, path, **kwargs)
        result.indicators = [
            IndicatorSeries(name="spy", type="overlay", data=[{"time": "t", "value": 1.0}])
        ]
        return result

    monkeypatch.setattr(BacktestResult, "load", classmethod(_load_with_indicators))

    output_path = job_viewer.run_spec_backtest(
        spec_path,
        name="example_sma",
        data_dir=data_root,
        backtests_dir=tmp_path / "backtests",
        strategies_dir=DEFAULT_STRATEGIES_DIR,
        progress_stdout=False,
    )
    persisted = real_load(BacktestResult, output_path)
    assert persisted.indicators == []


def test_run_spec_backtest_rejects_backtests_dir_outside_data_root(store, tmp_path):
    """S8707: a crafted ``--backtests-dir`` cannot make the child mkdir/write
    outside the data root the run reads."""
    import runner.job_viewer as job_viewer
    from runner.job_viewer import viewer_job_spec

    data_root, _sha = store
    spec = viewer_job_spec(
        _request(parameters={**_VIEWER_PARAMS, "fee_rate": 0.001}),
        data_dir=data_root,
    )
    assert spec is not None
    spec_path = _write_spec_file(spec, tmp_path / "job.json")

    with pytest.raises(ValueError, match="escapes data root"):
        job_viewer.run_spec_backtest(
            spec_path,
            name="example_sma",
            data_dir=data_root,
            backtests_dir=tmp_path.parent / "outside_backtests",
            strategies_dir=DEFAULT_STRATEGIES_DIR,
            progress_stdout=False,
        )


def test_cleanup_spec_file_only_removes_viewer_temp_specs(tmp_path, monkeypatch):
    """The child may delete the spec the viewer handed it, but --spec is a
    CLI argument: only ``viewer-job-*.job.json`` inside the temp dir is
    eligible (S8707)."""
    import tempfile

    import runner.job_viewer as job_viewer

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))

    viewer_spec = tmp_path / "viewer-job-abc123.job.json"
    viewer_spec.write_text("{}", encoding="utf-8")
    job_viewer._cleanup_spec_file(viewer_spec)
    assert not viewer_spec.exists()

    arbitrary = tmp_path / "important.job.json"
    arbitrary.write_text("{}", encoding="utf-8")
    job_viewer._cleanup_spec_file(arbitrary)
    assert arbitrary.exists()

    nested = tmp_path / "nested" / "viewer-job-x.job.json"
    nested.parent.mkdir()
    nested.write_text("{}", encoding="utf-8")
    job_viewer._cleanup_spec_file(nested)
    assert nested.exists()


def test_job_viewer_main_cli(store, tmp_path, monkeypatch, capsys):
    import runner.job_viewer as job_viewer
    from runner.job_viewer import viewer_job_spec

    data_root, _sha = store
    spec = viewer_job_spec(
        _request(parameters={**_VIEWER_PARAMS, "fee_rate": 0.001}),
        data_dir=data_root,
    )
    assert spec is not None
    spec_path = _write_spec_file(spec, tmp_path / "job.json")

    monkeypatch.setattr(job_viewer, "BACKTESTS_DIR", tmp_path / "backtests")
    monkeypatch.setattr(
        shared.backtest_store, "save_result_to_sqlite", lambda *_a, **_kw: None
    )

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


# ─── Explicit cost fields on the request (#635) ─────────────────────────────

#: A cost declaration with the spread model and its fallback bps. A single
#: declaration cannot set both ``slippage_bps`` and ``slippage_default_bps``
#: (the fixed bps makes the fallback dead, which the spec refuses), so the
#: fixed-bps field is covered by ``_RUNNABLE_COSTS`` below.
_COSTS: dict[str, Any] = {
    "fees": {"rate": 0.001, "flat_per_trade": 0.5},
    "slippage": "spread",
    "slippage_default_bps": 2.0,
}
#: A fixed-bps declaration the native engine accepts end to end.
_RUNNABLE_COSTS: dict[str, Any] = {
    "fees": {"rate": 0.001, "flat_per_trade": 0.5},
    "slippage": "bps",
    "slippage_bps": 5.0,
}
#: The engine params ``_COSTS`` produces — the keys ``runner.cli run`` reads
#: out of ``--params`` (and ``_engine_parameters`` lays over the strategy
#: defaults on the spec path).
_COST_ENGINE_PARAMS: dict[str, Any] = {
    "fee_rate": 0.001,
    "fee_flat_per_trade": 0.5,
    "slippage": "spread",
    "slippage_default_bps": 2.0,
}


def test_omitted_cost_fields_keep_the_emitted_spec_byte_identical(store):
    """Differential for the default: a request that never mentions the cost
    fields emits exactly the spec the pre-#635 gate emitted (the literal
    payload below is the old ``_spec_payload`` output), and passing the
    fields explicitly as ``None`` is the same request."""
    from runner.job_viewer import viewer_job_spec

    data_root, sha = store
    baseline = JobSpec.model_validate(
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
            "modeling_resolution": "open_close",
            "risk_per_trade_pct": 0.005,
            "max_position_exposure_pct": 0.5,
            "max_leverage": 2.0,
        }
    )
    omitted = viewer_job_spec(_request(), data_dir=data_root)
    explicit_none = viewer_job_spec(
        _request(fees=None, slippage=None, slippage_bps=None, slippage_default_bps=None),
        data_dir=data_root,
    )
    assert omitted is not None and explicit_none is not None
    expected = baseline.model_dump_json(by_alias=True)
    assert omitted.model_dump_json(by_alias=True) == expected
    assert explicit_none.model_dump_json(by_alias=True) == expected


def test_cost_fields_map_one_to_one_onto_the_spec_cost_fields(store):
    from runner.job_viewer import viewer_job_spec

    data_root, _sha = store
    for costs in (_COSTS, _RUNNABLE_COSTS):
        spec = viewer_job_spec(_request(**costs), data_dir=data_root)
        assert spec is not None
        for key in ("fees", "slippage", "slippage_bps", "slippage_default_bps"):
            assert getattr(spec, key) == costs.get(key)
        # The costs ride the dedicated spec fields, not ``params``.
        assert spec.params == _VIEWER_PARAMS


def test_cost_fields_declining_request_still_declines(store):
    """A cost field never turns a declined request into an expressible one."""
    from runner.job_viewer import viewer_job_spec

    data_root, _sha = store
    assert (
        viewer_job_spec(
            _request(engine="legacy_engine", **_COSTS), data_dir=data_root
        )
        is None
    )


@pytest.mark.parametrize(
    "costs",
    [
        {"fees": "zero", "slippage": "none"},
        {"fees": {"rate": 0.001}, "slippage": "bps", "slippage_bps": 5.0},
        {"fees": {"flat_per_trade": 1.0}, "slippage": "spread", "slippage_default_bps": 3.0},
        dict(_COSTS),
    ],
)
def test_cost_fields_build_identical_engine_config_on_both_paths(store, costs):
    """A declared cost reaches the engine config identically whether the
    request dispatches through ``runner.job_viewer`` (spec fields →
    ``_engine_parameters``) or the legacy ``runner.cli run`` (``--params``
    keys → ``resolve_strategy_parameters``)."""
    from runner import job as job_module
    from runner.engines.base import resolve_strategy_parameters
    from runner.job_viewer import legacy_cost_parameters, viewer_job_spec

    data_root, _sha = store
    spec = viewer_job_spec(_request(**costs), data_dir=data_root)
    assert spec is not None
    job = expand_jobs(spec)[0]
    strategy_path = resolve_strategy_path(job.strategy)
    spec_request = job_module._engine_run_request(
        job, Path(data_root), job_module._engine_parameters(job, strategy_path)
    )

    legacy_params = legacy_cost_parameters(dict(_VIEWER_PARAMS), **costs)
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
        parameters=resolve_strategy_parameters(STRATEGY_PATH, legacy_params),
    )
    engine = get_engine("native")
    spec_dump = build_backtest_config(spec_request, engine=engine).model_dump()
    cli_dump = build_backtest_config(cli_request, engine=engine).model_dump()
    for key in ("data_dir", "data_source"):
        spec_dump.pop(key)
        cli_dump.pop(key)
    assert spec_dump == cli_dump
    # The declared cost is really in the config (not a vacuous equality).
    assert spec_dump["parameters"]["slippage"] == costs["slippage"]


def test_cost_fields_money_path_identical_on_both_paths(store, tmp_path):
    """Trades, equity and stats of a costed request match between the
    ``cmd_run`` projection and the ``run_job`` projection — and the cost is
    actually applied (the gross run differs)."""
    from runner.job_viewer import legacy_cost_parameters, viewer_job_spec

    data_root, _sha = store
    legacy_params = legacy_cost_parameters(dict(_VIEWER_PARAMS), **_RUNNABLE_COSTS)
    old_out = tmp_path / "old.trades.json"
    cmd_run(
        _cli_namespace(
            data_dir=str(data_root),
            output=str(old_out),
            fee_rate=None,
            params=json.dumps(legacy_params),
        )
    )
    old = BacktestResult.load(old_out)
    assert old.trades

    spec = viewer_job_spec(_request(**_RUNNABLE_COSTS), data_dir=data_root)
    assert spec is not None
    new = BacktestResult.load(
        run_job(spec, tmp_path / "job-out", data_dir=data_root).result_path
    )
    assert _trade_signature(old) == _trade_signature(new)
    assert _equity_signature(old) == _equity_signature(new)
    assert {k: v for k, v in new.stats.items() if k != "price_basis"} == old.stats

    gross_out = tmp_path / "gross.trades.json"
    cmd_run(
        _cli_namespace(
            data_dir=str(data_root),
            output=str(gross_out),
            fee_rate=None,
            params=json.dumps({**_VIEWER_PARAMS, "fees": "zero", "slippage": "none"}),
        )
    )
    assert _trade_signature(BacktestResult.load(gross_out)) != _trade_signature(old)


def test_legacy_cost_parameters_without_costs_is_the_parameters_unchanged():
    from runner.job_viewer import legacy_cost_parameters

    params = {"fast_length": 5, "fee_rate": 0.001}
    merged = legacy_cost_parameters(params)
    assert merged == params
    assert merged is not params


def test_legacy_cost_parameters_translates_like_the_spec():
    from runner.job_viewer import legacy_cost_parameters

    assert legacy_cost_parameters({"a": 1}, **_COSTS) == {"a": 1, **_COST_ENGINE_PARAMS}
    assert legacy_cost_parameters({}, fees="ZERO") == {"fees": "zero"}


@pytest.mark.parametrize(
    ("parameters", "costs"),
    [
        ({"fee_rate": 0.001}, {"fees": {"rate": 0.002}}),
        ({"fee_rate": 0.001}, {"fees": {"rate": 0.001}}),  # equal still refused
        ({"fee_rate": 0.001}, {"fees": "zero"}),
        ({"fees": "zero"}, {"fees": {"rate": 0.001}}),
        ({"fee_flat_per_trade": 1.0}, {"fees": {"rate": 0.001}}),
        ({"slippage": "none"}, {"slippage": "bps", "slippage_bps": 5.0}),
        ({"slippage_bps": 3.0}, {"slippage_bps": 5.0}),
        ({"slippage_default_bps": 3.0}, {"slippage_default_bps": 5.0}),
        # an explicit ``fees`` declaration next to ``fee_model`` in
        # ``parameters``: the resolver consults ``fee_model`` first, so the
        # declared cost would be silently discarded without a conflict.
        ({"fee_model": ZeroFeeModel()}, {"fees": {"rate": 0.001}}),
    ],
)
def test_legacy_cost_parameters_refuses_conflicting_parameters(parameters, costs):
    from runner.job_viewer import legacy_cost_parameters

    with pytest.raises(ValueError, match="already set in parameters"):
        legacy_cost_parameters(parameters, **costs)


def test_legacy_cost_parameters_allows_distinct_slippage_keys():
    """Only the SAME key conflicts: a cost field next to an unrelated,
    compatible slippage key in ``parameters`` is not a conflict."""
    from runner.job_viewer import legacy_cost_parameters

    merged = legacy_cost_parameters({"slippage_default_bps": 3.0}, slippage="spread")
    assert merged == {"slippage_default_bps": 3.0, "slippage": "spread"}


@pytest.mark.parametrize(
    ("parameters", "costs"),
    [
        # slippage_bps makes a fallback in parameters dead
        ({"slippage_default_bps": 3.0}, {"slippage_bps": 5.0}),
        ({"slippage_defaults": {"fx": 1.0}}, {"slippage_bps": 5.0}),
        # a gross run declared next to a fallback in parameters
        ({"slippage_default_bps": 3.0}, {"slippage": "none"}),
        # auto/none cannot consume a fixed bps from parameters
        ({"slippage_bps": 3.0}, {"slippage": "auto"}),
        # a numeric slippage in parameters already fixes the bps
        ({"slippage": 2.0}, {"slippage_bps": 5.0}),
    ],
)
def test_legacy_cost_parameters_refuses_cross_key_combinations_the_engine_refuses(
    parameters, costs
):
    """A cost field combined with a DIFFERENT slippage key in ``parameters``
    that the engine's own resolver refuses is refused up front (422 on the
    request) instead of failing after dispatch."""
    from runner.job_viewer import legacy_cost_parameters

    with pytest.raises(ValueError, match="slippage"):
        legacy_cost_parameters(parameters, **costs)


def test_job_viewer_persists_through_the_store(store, tmp_path, monkeypatch):
    """The job-path child must write through ``shared.backtest_store``, not
    its own artifact+SQLite pair (S04: one writer, one error rule).

    Spying on the store's ``save`` is the point: a regression that goes back
    to ``result.save`` + ``save_result_to_sqlite`` here would leave the spy
    empty. It also pins that a failing SQLite half warns instead of failing a
    run that already wrote its artifact.
    """
    import runner.job_viewer as job_viewer
    from runner.job_viewer import viewer_job_spec

    data_root, _sha = store
    spec = viewer_job_spec(
        _request(parameters={**_VIEWER_PARAMS, "fee_rate": 0.001}),
        data_dir=data_root,
    )
    assert spec is not None
    spec_path = _write_spec_file(spec, tmp_path / "job.json")

    backtests_dir = tmp_path / "backtests"
    monkeypatch.setattr(job_viewer, "BACKTESTS_DIR", backtests_dir)
    store_saves: list[Any] = []
    real_save = shared.backtest_store.save

    def spy_save(result, **kwargs):
        written = real_save(result, **kwargs)
        store_saves.append((result, written))
        return written

    monkeypatch.setattr(shared.backtest_store, "save", spy_save)

    with _capture_runner_logs() as records:
        output_path = job_viewer.run_spec_backtest(
            spec_path,
            name="example_sma",
            data_dir=data_root,
            backtests_dir=backtests_dir,
            strategies_dir=DEFAULT_STRATEGIES_DIR,
            progress_stdout=False,
        )

    assert len(store_saves) == 1, "the job-path child must persist via the store"
    # A healthy store must not raise the SQLite caveat: the warning belongs to
    # the failing-SQLite path pinned by the next test.
    sqlite_caveats = [
        r.getMessage() for r in records if "persist backtest to sqlite" in r.getMessage().lower()
    ]
    assert not sqlite_caveats, sqlite_caveats
    result, written = store_saves[0]
    assert result.meta.id.startswith("native-")
    assert written == output_path
    assert output_path.is_file()
    # The row is in the database too, which is the store's second half.
    assert shared.backtest_store.load_backtest_result(result.meta.id) is not None


def test_job_viewer_survives_a_sqlite_persist_failure(store, tmp_path, monkeypatch):
    """A locked SQLite must not fail a job-path run that wrote its artifact.

    Same rule as ``runner.cli`` and the grid: the artifact is on disk, so the
    typed error is warned about and the run completes. The viewer's finish
    path imports the row afterwards.
    """
    import runner.job_viewer as job_viewer
    from runner.job_viewer import viewer_job_spec

    data_root, _sha = store
    spec = viewer_job_spec(
        _request(parameters={**_VIEWER_PARAMS, "fee_rate": 0.001}),
        data_dir=data_root,
    )
    assert spec is not None
    spec_path = _write_spec_file(spec, tmp_path / "job.json")

    backtests_dir = tmp_path / "backtests"
    monkeypatch.setattr(job_viewer, "BACKTESTS_DIR", backtests_dir)
    real_save = shared.backtest_store.save

    def save_without_sqlite(result, **kwargs):
        kwargs["sqlite"] = False
        real_save(result, **kwargs)
        raise shared.backtest_store.BacktestSqlitePersistError("database is locked")

    monkeypatch.setattr(shared.backtest_store, "save", save_without_sqlite)

    with _capture_runner_logs() as records:
        output_path = job_viewer.run_spec_backtest(
            spec_path,
            name="example_sma",
            data_dir=data_root,
            backtests_dir=backtests_dir,
            strategies_dir=DEFAULT_STRATEGIES_DIR,
            progress_stdout=False,
        )

    assert output_path.is_file()
    assert any(
        record.levelname == "WARNING" and "database is locked" in record.getMessage()
        for record in records
    )
    assert any(
        record.getMessage().startswith("Saved to: ") for record in records
    )


@pytest.mark.parametrize("resolution", ["daily", "full"])
def test_cmd_run_stores_the_requested_equity_resolution(store, tmp_path, resolution):
    """The stored curve follows ``--equity-resolution``; the stats never do."""
    data_root, _sha = store
    outputs = {}
    for name in (resolution, "full"):
        output = tmp_path / f"{name}-{len(outputs)}.json"
        cmd_run(
            _cli_namespace(
                data_dir=str(data_root), output=str(output), equity_resolution=name
            )
        )
        outputs[len(outputs)] = BacktestResult.load(output)
    stored, full = outputs[0], outputs[1]

    days = {point.time[:10] for point in full.equity_curve}
    assert len(full.equity_curve) > len(days) + 1
    if resolution == "full":
        assert _equity_signature(stored) == _equity_signature(full)
    else:
        assert len(stored.equity_curve) <= len(days) + 1
        assert set(_equity_signature(stored)) <= set(_equity_signature(full))
    assert stored.stats == full.stats


@pytest.mark.parametrize("keep", [False, True])
def test_every_entry_point_saves_indicators_only_when_asked(
    store, tmp_path, monkeypatch, keep
):
    """The real engine behind each entry point, not a stand-in result (#756)."""
    from runner import backtest_grid
    from runner.job_viewer import run_spec_backtest, viewer_job_spec

    data_root, _sha = store
    params = {**_VIEWER_PARAMS, "fee_rate": 0.001}
    spec = viewer_job_spec(_request(parameters=params), data_dir=data_root)
    assert spec is not None
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(spec.model_dump_json(by_alias=True), encoding="utf-8")
    viewer_out = run_spec_backtest(
        spec_path,
        name="kept",
        data_dir=data_root,
        backtests_dir=data_root / "backtests",
        keep_indicators=keep,
    )

    cli_out = tmp_path / "cli.trades.json"
    cmd_run(
        _cli_namespace(
            data_dir=str(data_root),
            output=str(cli_out),
            fee_rate=None,
            params=json.dumps(params),
            keep_indicators=keep,
        )
    )

    def run_cell(output_dir: Path) -> str:
        request = backtest_grid.CellRequest(
            strategy=str(STRATEGY_PATH),
            symbol="PARITY",
            timeframe="1h",
            start="2024-01-01",
            end="2024-03-01",
            engine="native",
            capital=50_000.0,
            risk_pct=0.005,
            params=params,
            output_dir=output_dir,
            data_dir=str(data_root),
            save_sqlite=False,
            keep_indicators=keep,
        )
        cell = backtest_grid.run_one_backtest_in_process(request)
        assert cell["status"] == "ok", cell.get("error")
        return cell["output"]

    routed_out = run_cell(tmp_path / "routed")
    # A cell no job spec can express runs the engine directly.
    monkeypatch.setattr(
        backtest_grid, "probe_cell_job_spec", lambda **kwargs: (None, "test_forced")
    )
    legacy_out = run_cell(tmp_path / "legacy")

    for path in (viewer_out, cli_out, routed_out, legacy_out):
        saved = BacktestResult.load(path).indicators
        assert bool(saved) is keep, path
        assert all(series.data and series.style["symbol"] == "PARITY" for series in saved)
