"""Tests for ``runner.job_grid`` — grid cells through ``run_job`` (#556).

The differential tests pin the contract that matters: a cell run through
the job-spec entry point must produce the same trades, stats and cell
payload as the legacy direct ``engine.run`` path on identical inputs.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

import runner.job as rjob
import runner.job_grid as job_grid
from runner.engines.registry import get_engine
from runner.job_grid import cell_job_spec, run_cell_job
from runner.run_request import EngineRunRequest, build_backtest_config
from shared import ohlcv_store
from tests.helpers import deterministic_ohlcv_frame, two_sided_ohlcv_frame


def _two_sided_frame(periods: int = 1500) -> pd.DataFrame:
    return two_sided_ohlcv_frame(deterministic_ohlcv_frame(periods=periods))


def _single_price_frame(periods: int = 800) -> pd.DataFrame:
    frame = _two_sided_frame(periods)
    bid_cols = [c for c in frame.columns if c.startswith("bid_")]
    out = frame[["timestamp"]].copy()
    for column in bid_cols:
        out[column.removeprefix("bid_")] = frame[column]
    return out


@pytest.fixture
def store(tmp_path: Path) -> tuple[Path, str]:
    """A tiny two-sided OHLCV store; returns ``(data_root, manifest_sha)``."""
    ohlcv_store.write_frame(
        tmp_path, "testsrc", "PARITY", "1h", _two_sided_frame(),
        asset_class="equities",
    )
    return tmp_path, rjob.manifest_sha256(tmp_path, "testsrc")


@pytest.fixture
def single_price_store(tmp_path: Path) -> Path:
    ohlcv_store.write_frame(
        tmp_path, "testsrc", "PARITY", "1h", _single_price_frame(),
        asset_class="equities",
    )
    return tmp_path


def _cell_kwargs(store_root: Path, **overrides) -> dict:
    kwargs = {
        "engine_name": "native",
        "strategy": "example_sma",
        "symbol": "PARITY",
        "timeframe": "1h",
        "start": "2024-01-01",
        "end": "2024-06-30",
        "params": {"fees": "zero"},
        "capital": 100_000.0,
        "risk_per_trade_pct": 0.01,
        "data_root": store_root,
    }
    kwargs.update(overrides)
    return kwargs


# ─── Expressibility gate ─────────────────────────────────────────────────────


def test_cell_job_spec_builds_pinned_single_job_spec(store):
    data_root, sha = store
    spec = cell_job_spec(**_cell_kwargs(data_root))
    assert spec is not None
    assert spec.engine == "platform"
    assert spec.strategy == "example_sma"
    assert spec.symbols == ["PARITY"]
    assert spec.timeframes == ["1h"]
    assert spec.range.start.isoformat() == "2024-01-01"
    assert spec.range.end.isoformat() == "2024-06-30"
    assert spec.data.source == "testsrc"
    assert spec.data.manifest_sha == sha
    # The pin records the store it was taken against so ``run_job`` can
    # refuse a mismatched run root.
    assert Path(spec.data.root).resolve() == data_root.resolve()
    assert spec.fills == "bid_ask"
    assert spec.initial_capital == 100_000.0
    assert spec.risk_per_trade_pct == 0.01
    # The grid cell runners' historical default, NOT the JobSpec "open_close".
    assert spec.modeling_resolution == "main_timeframe"
    assert spec.is_single_job


def test_cell_job_spec_passes_warmup_start_through(store):
    data_root, _sha = store
    spec = cell_job_spec(**_cell_kwargs(data_root, warmup_start="2023-12-15"))
    assert spec is not None
    assert spec.warmup_start == "2023-12-15"
    # The JobSpec default stays empty when callers don't ask for warmup.
    spec_default = cell_job_spec(**_cell_kwargs(data_root))
    assert spec_default is not None
    assert spec_default.warmup_start == ""


@pytest.mark.parametrize(
    "warmup_start",
    ["not-a-date", "2024-07-01"],  # non-ISO, and after range.from
)
def test_cell_job_spec_none_for_invalid_warmup_start(store, warmup_start):
    data_root, _sha = store
    assert (
        cell_job_spec(**_cell_kwargs(data_root, warmup_start=warmup_start))
        is None
    )


def test_cell_job_spec_accepts_strategy_path_inside_strategies_dir(store):
    data_root, _sha = store
    strategy_path = rjob.resolve_strategy_path("example_sma")
    spec = cell_job_spec(**_cell_kwargs(data_root, strategy=str(strategy_path)))
    assert spec is not None
    assert spec.strategy == "example_sma"


def test_cell_job_spec_none_on_strategy_slug_collision(
    store, tmp_path, monkeypatch
):
    """Two registry entries can share a slug (same-stem files in different
    directories). The spec carries only the slug and ``run_job`` resolves
    it through ``find_strategy_entry`` — FIRST alias match wins — so a
    path request for the second file would silently run the first.
    ``cell_job_spec`` must refuse (legacy path) instead."""
    data_root, _sha = store
    first = tmp_path / "a" / "foo.py"
    second = tmp_path / "b" / "foo.py"
    for path in (first, second):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("STRATEGY_META = {'name': 'foo'}\n", encoding="utf-8")
    entry_first = SimpleNamespace(slug="foo", file_path=first)
    entry_second = SimpleNamespace(slug="foo", file_path=second)
    monkeypatch.setattr(
        job_grid,
        "iter_strategy_entries",
        lambda *a, **k: [entry_first, entry_second],
    )

    def fake_find(identifier, *a, **k):
        return entry_first if identifier == "foo" else None

    monkeypatch.setattr(job_grid, "find_strategy_entry", fake_find)
    # The requested file is the SECOND entry; the slug round-trip would
    # resolve to the first — inexpressible, keep the legacy path.
    assert cell_job_spec(**_cell_kwargs(data_root, strategy=str(second))) is None
    # The first entry round-trips to itself — still expressible.
    spec = cell_job_spec(**_cell_kwargs(data_root, strategy=str(first)))
    assert spec is not None
    assert spec.strategy == "foo"


@pytest.mark.parametrize("engine_name", ["fake_engine", ""])
def test_cell_job_spec_none_for_non_native_engine(store, engine_name):
    data_root, _sha = store
    assert cell_job_spec(**_cell_kwargs(data_root, engine_name=engine_name)) is None


def test_cell_job_spec_none_on_unexpected_store_error(store, monkeypatch):
    """The expressibility probes are best-effort: ANY exception from
    ``find_dataset``/``read_frame`` (not just ``ValueError``/``OSError``)
    must return ``None`` so the cell keeps its legacy path — an
    unexpected store error leaking past the gate would crash the cell
    instead of letting the legacy path produce its own error."""
    data_root, _sha = store

    def _boom_find(*args, **kwargs):
        raise RuntimeError("unexpected store fault")

    monkeypatch.setattr(job_grid.ohlcv_store, "find_dataset", _boom_find)
    assert cell_job_spec(**_cell_kwargs(data_root)) is None

    monkeypatch.undo()

    def _boom_read(*args, **kwargs):
        raise RuntimeError("unexpected read fault")

    monkeypatch.setattr(job_grid.ohlcv_store, "read_frame", _boom_read)
    assert cell_job_spec(**_cell_kwargs(data_root)) is None


def test_job_expressible_engines_cover_native_adapter_name():
    """``_JOB_EXPRESSIBLE_ENGINES`` is a stringly contract with the engine
    registry — pin the native adapter's ``.name`` so a rename can't
    silently route (or unroute) every grid cell."""
    assert get_engine("native").name in job_grid._JOB_EXPRESSIBLE_ENGINES


def test_job_expressible_engines_set_is_pinned():
    """Every member of ``_JOB_EXPRESSIBLE_ENGINES`` needs its own
    routed-vs-legacy differential (the ``native`` one lives in this
    file) — adding an engine without one must update this pin
    deliberately. ``"platform"`` is the ``JobSpec.engine`` literal that
    ``runner.job._ENGINE_REGISTRY_NAMES`` maps to the native adapter."""
    import runner.job as job_module

    assert job_grid._JOB_EXPRESSIBLE_ENGINES == frozenset(
        {"native", "platform"}
    )
    assert job_module._ENGINE_REGISTRY_NAMES["platform"] == "native"


def test_cell_job_spec_none_for_unresolvable_strategy(store):
    data_root, _sha = store
    assert (
        cell_job_spec(**_cell_kwargs(data_root, strategy="no_such_strategy"))
        is None
    )


def test_cell_job_spec_none_on_strategy_resolve_fault(store, monkeypatch):
    """``_spec_strategy_entry``'s resolve is best-effort like the store
    probes: an ``OSError`` from ``Path.resolve`` means "cannot prove this
    path is a registry strategy" -> ``None`` -> the cell keeps its legacy
    path, which resolves the strategy itself and fails or runs exactly as
    before — the same fail-to-legacy contract the data-pin probes pin,
    and the reason the except is ``best-effort`` rather than narrowed."""
    data_root, _sha = store
    original_resolve = Path.resolve

    def _boom(self, *args, **kwargs):
        if "no_such_strategy" in str(self):
            raise OSError("permission denied")
        return original_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", _boom)
    assert (
        cell_job_spec(
            **_cell_kwargs(data_root, strategy="no_such_strategy.py")
        )
        is None
    )


def test_pinned_source_parity_probe_degrades_on_store_fault(
    store, monkeypatch
):
    """The pinned-source parity probe is best-effort like the data pin:
    ANY store fault means "parity cannot be proven" -> ``False`` -> the
    cell keeps its legacy path, which re-reads the same store and produces
    its own error. A fault type the probe leaked instead would crash the
    cell before the legacy path could run — so the catch stays wide and
    is pinned here."""
    from datetime import date

    data_root, _sha = store

    def _boom(*args, **kwargs):
        raise RuntimeError("unexpected store fault")

    monkeypatch.setattr(job_grid.ohlcv_store, "find_dataset", _boom)
    assert (
        job_grid._pinned_source_matches_legacy(
            data_root,
            "PARITY",
            "1h",
            "main_timeframe",
            "testsrc",
            date(2024, 1, 1),
            date(2024, 3, 31),
        )
        is False
    )


def test_cell_job_spec_none_for_strategy_path_outside_strategies_dir(
    store, tmp_path
):
    data_root, _sha = store
    stray = tmp_path / "stray.py"
    stray.write_text("STRATEGY_META = {'name': 'stray'}\n", encoding="utf-8")
    assert cell_job_spec(**_cell_kwargs(data_root, strategy=str(stray))) is None


def test_cell_job_spec_none_for_missing_dataset(store):
    data_root, _sha = store
    assert (
        cell_job_spec(**_cell_kwargs(data_root, symbol="NOSUCH")) is None
    )


def test_cell_job_spec_none_for_single_price_store(single_price_store):
    assert cell_job_spec(**_cell_kwargs(single_price_store)) is None


def _intrabar_store(data_root: Path, intrabar_source: str) -> Path:
    """PARITY 1h two-sided under ``base_src``; 1m two-sided under
    ``intrabar_source`` — the layout where the job spec's pinned
    ``data.source`` cannot express the legacy cell's intrabar lookup."""
    ohlcv_store.write_frame(
        data_root, "base_src", "PARITY", "1h", _two_sided_frame(),
        asset_class="equities",
    )
    ohlcv_store.write_frame(
        data_root, intrabar_source, "PARITY", "1m", _two_sided_frame(400),
        asset_class="equities",
    )
    return data_root


def test_cell_job_spec_none_when_intrabar_lives_under_other_source(tmp_path):
    """``modeling_resolution="1m"`` with the 1m dataset only under a
    different source: the legacy cell loads it unfiltered, the job spec
    pins ``data.source`` — inexpressible, so the cell keeps legacy."""
    data_root = _intrabar_store(tmp_path, "other_src")
    assert (
        cell_job_spec(**_cell_kwargs(data_root, modeling_resolution="1m"))
        is None
    )


def test_cell_job_spec_forwards_every_cell_knob(store):
    """Every risk/cost knob the legacy cell path forwards must reach the
    spec. The ``cell_job_spec`` mapping is hand-written, so a new
    ``CellRequest``/``EngineRunRequest`` knob wired only into the legacy
    config would silently run the routed cell uncapped."""
    data_root, _sha = store
    spec = cell_job_spec(
        **_cell_kwargs(
            data_root,
            params={"fees": "zero", "fast_period": 7},
            capital=50_000.0,
            risk_per_trade_pct=0.02,
            max_position_exposure_pct=0.4,
            max_leverage=2.5,
            modeling_resolution="open_close",
            warmup_start="2023-12-15",
        )
    )
    assert spec is not None
    assert spec.initial_capital == 50_000.0
    assert spec.risk_per_trade_pct == 0.02
    assert spec.max_position_exposure_pct == 0.4
    assert spec.max_leverage == 2.5
    assert spec.modeling_resolution == "open_close"
    assert spec.warmup_start == "2023-12-15"
    assert isinstance(spec.params, dict)
    assert spec.params["fees"] == "zero"
    assert spec.params["fast_period"] == 7
    assert spec.fills == "bid_ask"


def test_cell_request_fields_are_all_accounted_for_in_cell_job_spec():
    """Structural guard for the hand-written ``CellRequest`` →
    ``cell_job_spec`` mapping: every ``CellRequest`` field must either
    reach the spec (under its spec-side name) or be explicitly excluded
    as a cell-lifecycle knob that never touches engine config. A new
    ``CellRequest`` field fails here until someone decides which side
    it belongs to — the routed cell cannot silently drop a knob the
    legacy ``EngineRunRequest`` would have honoured."""
    import dataclasses

    import runner.backtest_grid as grid_module

    spec_params = set(inspect.signature(cell_job_spec).parameters)
    # CellRequest field -> cell_job_spec kwarg (renames allowed).
    forwarded = {
        "strategy": "strategy",
        "symbol": "symbol",
        "timeframe": "timeframe",
        "start": "start",
        "end": "end",
        "engine": "engine_name",
        "capital": "capital",
        "risk_pct": "risk_per_trade_pct",
        "max_position_exposure_pct": "max_position_exposure_pct",
        "max_leverage": "max_leverage",
        "intrabar_resolution": "modeling_resolution",
        "params": "params",
        "data_dir": "data_root",
    }
    # Fields that shape the cell artifact/run, never the engine config:
    # output path, resume/skip, sqlite persistence, indicator retention,
    # and the deprecated max_position_pct alias (folded into
    # max_position_exposure_pct before CellRequest construction; the
    # field itself is never populated — see run_grid_cell).
    excluded = {
        "output_dir",
        "skip_existing",
        "save_sqlite",
        "keep_indicators",
        "max_position_pct",
    }
    fields = {f.name for f in dataclasses.fields(grid_module.CellRequest)}
    assert fields == set(forwarded) | excluded
    for cell_field, spec_kwarg in forwarded.items():
        assert spec_kwarg in spec_params, (cell_field, spec_kwarg)


def test_cell_job_spec_allows_intrabar_under_pinned_source(tmp_path):
    """Same layout but the 1m dataset sits under the pinned source: the
    spec expresses exactly what the legacy cell loads."""
    data_root = _intrabar_store(tmp_path, "base_src")
    spec = cell_job_spec(**_cell_kwargs(data_root, modeling_resolution="1m"))
    assert spec is not None
    assert spec.data.source == "base_src"
    assert spec.modeling_resolution == "1m"


def test_cell_job_spec_none_when_intrabar_frame_is_single_price(tmp_path):
    """``fills: bid_ask`` is probed/enforced on the base timeframe only;
    a single-price intrabar frame would fill the intrabar walk on one
    price while the artifact claims ``bid_ask`` — inexpressible, so the
    cell keeps the legacy path which makes no such claim."""
    ohlcv_store.write_frame(
        tmp_path, "base_src", "PARITY", "1h", _two_sided_frame(),
        asset_class="equities",
    )
    ohlcv_store.write_frame(
        tmp_path, "base_src", "PARITY", "1m", _single_price_frame(400),
        asset_class="equities",
    )
    assert (
        cell_job_spec(**_cell_kwargs(tmp_path, modeling_resolution="1m"))
        is None
    )


@pytest.mark.parametrize(
    "start,end",
    [("", "2024-06-30"), ("2024-01-01", ""), ("not-a-date", "2024-06-30")],
)
def test_cell_job_spec_none_for_unparseable_window(store, start, end):
    data_root, _sha = store
    assert cell_job_spec(**_cell_kwargs(data_root, start=start, end=end)) is None


# ─── spec_inexpressible_reason ───────────────────────────────────────────────


def test_probe_cell_job_spec_returns_spec_and_no_reason(store):
    data_root, _sha = store
    spec, reason = job_grid.probe_cell_job_spec(**_cell_kwargs(data_root))
    assert spec is not None
    assert reason is None


@pytest.mark.parametrize(
    "overrides,expected",
    [
        ({"engine_name": "fake_engine"}, "engine_not_expressible"),
        ({"strategy": "no_such_strategy"}, "strategy_unresolvable"),
        ({"symbol": "NOSUCH"}, "data_shape"),
        # A timeframe the store cannot resolve is a DATA verdict
        # (``data_shape``), not a raised store fault.
        ({"timeframe": "bogus"}, "data_shape"),
        ({"start": "", "end": "2024-06-30"}, "window_unparseable"),
        ({"warmup_start": "not-a-date"}, "spec_invalid"),
    ],
)
def test_probe_cell_job_spec_reason_per_refusal(store, overrides, expected):
    """Every ``cell_job_spec`` refusal carries its reason code — a store
    or probe fault must stay distinguishable from a designed legacy
    engine or an unpinnable data shape on the cell row and artifact."""
    data_root, _sha = store
    spec, reason = job_grid.probe_cell_job_spec(
        **_cell_kwargs(data_root, **overrides)
    )
    assert spec is None
    assert reason == expected


def test_probe_cell_job_spec_reason_single_price_store(single_price_store):
    """A populated frame ``fills: bid_ask`` cannot run on is a DATA
    verdict, not a fault."""
    spec, reason = job_grid.probe_cell_job_spec(
        **_cell_kwargs(single_price_store)
    )
    assert spec is None
    assert reason == "data_shape"


def test_probe_cell_job_spec_reason_intrabar_other_source(tmp_path):
    """The pinned ``data.source`` cannot express an intrabar dataset
    stored only under another source — again a data verdict."""
    data_root = _intrabar_store(tmp_path, "other_src")
    spec, reason = job_grid.probe_cell_job_spec(
        **_cell_kwargs(data_root, modeling_resolution="1m")
    )
    assert spec is None
    assert reason == "data_shape"


def test_cell_job_spec_alias_timeframe_keeps_intrabar_parity_check(tmp_path):
    """An alias spelling must not skip the intrabar parity probe.

    ``H1`` is an accepted store alias of ``1h``: the data pin resolves it
    through ``find_dataset`` and ``JobSpec`` canonicalises it, so the
    routed job runs on ``1h``. ``resolve_intrabar_timeframe`` matches
    ``TIMEFRAME_ORDER`` literally, so a raw ``H1`` used to resolve to "no
    intrabar frame" and the 1m dataset stored only under another source
    was silently dropped on the job path — while the same cell spelled
    ``1h`` correctly stayed on the legacy path.
    """
    data_root = _intrabar_store(tmp_path, "other_src")
    spec, reason = job_grid.probe_cell_job_spec(
        **_cell_kwargs(data_root, timeframe="H1", modeling_resolution="1m")
    )
    assert spec is None
    assert reason == "data_shape"


def test_cell_job_spec_alias_timeframe_routes_when_intrabar_is_pinned(tmp_path):
    """The same alias spelling still routes when the intrabar frame sits
    under the pinned source — the check must tighten, not refuse aliases."""
    data_root = _intrabar_store(tmp_path, "base_src")
    spec = cell_job_spec(
        **_cell_kwargs(data_root, timeframe="H1", modeling_resolution="1m")
    )
    assert spec is not None
    assert spec.timeframes == ["1h"]


def test_probe_cell_job_spec_reason_store_fault(store, monkeypatch):
    """A RAISED store/probe fault is ``store_fault`` — degraded pin
    coverage, NOT a data verdict and NOT a cell failure (the decided
    disposition: the cell still marks inexpressible and runs legacy)."""
    data_root, _sha = store

    def _boom(*args, **kwargs):
        raise RuntimeError("unexpected store fault")

    monkeypatch.setattr(job_grid.ohlcv_store, "find_dataset", _boom)
    spec, reason = job_grid.probe_cell_job_spec(**_cell_kwargs(data_root))
    assert spec is None
    assert reason == "store_fault"


def test_probe_cell_job_spec_reason_parity_probe_fault(store, monkeypatch):
    """The pinned-source parity probe faulting AFTER the data pin
    succeeded is still ``store_fault`` — the cell keeps its legacy path
    (decided disposition) but the reason records the degradation."""
    data_root, _sha = store
    real_find = job_grid.ohlcv_store.find_dataset
    calls = {"n": 0}

    def _flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] > 1:  # pin probe passed; parity probe faults
            raise RuntimeError("parity probe fault")
        return real_find(*args, **kwargs)

    monkeypatch.setattr(job_grid.ohlcv_store, "find_dataset", _flaky)
    spec, reason = job_grid.probe_cell_job_spec(**_cell_kwargs(data_root))
    assert spec is None
    assert reason == "store_fault"


def test_probe_cell_job_spec_store_fault_on_unreadable_manifest(
    store, monkeypatch
):
    """``manifest_sha256`` raising is a STORE fault (``store_fault``), not
    a data verdict — the same transient class the parity probe reports.
    The cell keeps its legacy path either way, but the reason must not
    mislabel a transient fault as a permanent data shape (mutation
    survivor: flipping this handler to ``data_shape`` survived)."""
    data_root, _sha = store

    def _boom(*args, **kwargs):
        raise rjob.JobSpecError("manifest unreadable")

    monkeypatch.setattr(job_grid, "manifest_sha256", _boom)
    spec, reason = job_grid.probe_cell_job_spec(**_cell_kwargs(data_root))
    assert spec is None
    assert reason == "store_fault"


def test_probe_cell_job_spec_allows_empty_window_frame(store):
    """A dataset that exists but has NO rows in the probed window reads an
    empty frame, and an empty frame is NOT a refusal: the probe still
    builds the spec, ``run_job`` refuses it (main's ``probe.empty or``
    condition) and the grid cell falls back to the legacy path, where the
    engine's own no-data error surfaces — the decided merge disposition.
    Refusing here as ``data_shape`` would silently reclassify those cells
    and bypass that fallback (mutation survivor: deleting the empty-frame
    check in ``_frame_has_two_sided_prices`` survived)."""
    data_root, _sha = store
    # The store's bars start 2024-01-01; a 2025 window reads zero rows.
    spec, reason = job_grid.probe_cell_job_spec(
        **_cell_kwargs(data_root, start="2025-06-01", end="2025-09-30")
    )
    assert spec is not None
    assert reason is None


# ─── Differential: job path vs legacy engine path ────────────────────────────


def _legacy_cell_run(data_root: Path, strategy_path: Path, kwargs: dict):
    """The pre-#556 cell body: build config, engine.run, raw engine stats."""
    engine = get_engine("native")
    config = build_backtest_config(
        EngineRunRequest(
            engine_name="native",
            strategy_name="example_sma",
            symbols=(kwargs["symbol"],),
            timeframe=kwargs["timeframe"],
            start_date=kwargs["start"],
            end_date=kwargs["end"],
            initial_capital=kwargs["capital"],
            risk_per_trade_pct=kwargs["risk_per_trade_pct"],
            modeling_resolution="main_timeframe",
            data_dir=str(data_root),
            parameters=dict(kwargs["params"]),
        ),
        engine=engine,
    )
    errors = engine.validate_config(config)
    assert not errors
    result = engine.run(config, str(strategy_path))
    return result


def test_job_cell_matches_legacy_engine_run(store, tmp_path):
    """The money-path differential: identical trades and stats.

    Runs the SAME cell through the legacy direct ``engine.run`` path and
    through ``cell_job_spec`` + ``run_job`` on a synthetic two-sided store,
    then compares every trade field (``Trade.to_dict`` covers every exit
    leg and optional field) and every stat the legacy path produced.
    """
    data_root, _sha = store
    strategy_path = rjob.resolve_strategy_path("example_sma")
    # ``fast_length`` overrides a STRATEGY_META default: the job path must
    # resolve it exactly like the legacy ``resolve_strategy_parameters``
    # call, so a dropped/duplicated params merge changes the trades.
    # ``fee_rate`` sits next to ``fees: "zero"`` on purpose: params keys
    # reach the engine verbatim on BOTH paths (``resolve_fee_model`` prefers
    # ``fee_rate``), so the differential exercises real nonzero fee math —
    # ``fees``/``net_pnl`` on every trade would catch a cost-resolution
    # divergence that a zero-fee run cannot see.
    kwargs = _cell_kwargs(
        data_root,
        params={"fees": "zero", "fee_rate": 0.001, "fast_length": 5},
    )

    legacy = _legacy_cell_run(data_root, strategy_path, kwargs)

    spec = cell_job_spec(**kwargs)
    assert spec is not None
    job_result = rjob.run_job(spec, tmp_path / "jobs", data_dir=data_root)
    job_stats = json.loads(job_result.stats_path.read_text())
    job_backtest = rjob.BacktestResult.load(job_result.result_path)

    # Trades: field-by-field identical, every exit leg included.
    assert [t.to_dict() for t in legacy.trades] == [
        t.to_dict() for t in job_backtest.trades
    ]
    assert len(legacy.trades) == job_result.trade_count

    # Stats: canonical stats agree on every shared key; the job path adds
    # the canonical metrics the engine itself never populated (grid cells
    # previously read raw engine stats, which carry no performance keys).
    for key, value in legacy.stats.items():
        assert job_stats.get(key) == value, key
    for key in (
        "total_trades",
        "total_pnl",
        "total_return",
        "win_rate",
        "max_drawdown_pct",
        "sharpe_ratio",
    ):
        assert key in job_stats

    # The stats dict the grid/matrix cell runners consume must be the
    # engine's own stats verbatim — same keys, same values, no canonical
    # extras leaking into cell payloads (full-dict equality, not a subset).
    assert job_result.engine_stats == legacy.stats
    # And it must be a pre-merge SNAPSHOT, not a reference to the merged
    # dict — rebinding it to ``result.stats`` would leak canonical
    # metrics into every routed cell payload.
    assert job_result.engine_stats is not job_result.stats


def test_cell_from_job_result_matches_grid_tester_payload(store):
    """``_cell_from_stats`` on ``cell_stats`` yields the same cell
    payload the legacy direct engine path produced — canonical metrics
    stay out of grid cells in this PR."""
    from runner.grid_tester import _cell_from_stats
    from runner.job_grid import cell_stats

    data_root, _sha = store
    spec = cell_job_spec(**_cell_kwargs(data_root))
    assert spec is not None
    job_result = run_cell_job(spec, data_root=data_root)
    cell = _cell_from_stats(
        cell_stats(job_result),
        has_trades=job_result.trade_count > 0,
        trade_count=job_result.trade_count,
    )
    assert cell["status"] == "success"
    assert cell["total_trades"] == job_result.trade_count
    # The legacy cell never saw canonical metrics; the routed cell must not
    # gain them either (follow-up issue covers surfacing them deliberately).
    assert "sharpe_ratio" not in cell


def test_run_job_reverifies_manifest_pin_after_engine_run(store, monkeypatch):
    """A manifest rewrite DURING ``engine.run`` must fail the job loudly:
    ``run_job`` re-verifies the pin after the engine returns, before any
    artifact is persisted. Without the second verify a sibling cell's
    auto-download could swap the data under a completed run."""
    data_root, sha = store
    spec = cell_job_spec(**_cell_kwargs(data_root))
    assert spec is not None

    calls = iter([sha, "0" * 64])
    monkeypatch.setattr(rjob, "manifest_sha256", lambda *a, **k: next(calls))

    with pytest.raises(rjob.ManifestMismatchError):
        run_cell_job(spec, data_root=data_root)


def test_run_cell_job_artifact_paths_do_not_survive(store):
    """``run_cell_job``'s scratch directory is deleted on return — the
    ``JobResult`` artifact paths dangle afterwards by contract. Pin it:
    a future caller reading ``result_path`` post-return fails loudly
    here, not silently in production."""
    data_root, _sha = store
    spec = cell_job_spec(**_cell_kwargs(data_root))
    assert spec is not None
    job_result = run_cell_job(spec, data_root=data_root)
    for attr in ("result_path", "trades_path", "stats_path"):
        path = getattr(job_result, attr, None)
        assert path is None or not Path(path).exists(), (attr, path)


def test_grid_cell_payload_matches_legacy(monkeypatch):
    """``grid_tester._run_grid_cell`` routed through ``run_job`` must
    return the SAME cell payload the legacy direct ``engine.run`` path
    produces — the stats convention is decided once in ``cell_stats``."""
    import runner.grid_tester as grid_tester_module
    from runner.engine_pkg import trading_engine
    from runner.fees import ZeroFeeModel

    _write_data_dir_store("JGRIDPARITY")
    # Both paths run fee-less here; pin the same zero-fee model the
    # ``fees: "zero"`` declaration would resolve so the engines trade.
    monkeypatch.setattr(
        trading_engine, "resolve_fee_model", lambda params: ZeroFeeModel()
    )
    engine = get_engine("native")
    strategy_path = str(rjob.resolve_strategy_path("example_sma"))
    kwargs = {
        "strategy_slug": "example_sma",
        "symbol": "JGRIDPARITY",
        "timeframe": "1h",
        "start": "2024-01-01",
        "end": "2024-03-31",
        "capital": 100_000.0,
        "risk_per_trade_pct": 0.01,
    }

    stats_calls: list[object] = []
    real_cell_stats = grid_tester_module.cell_stats

    def _spy_cell_stats(jr):
        stats_calls.append(jr)
        return real_cell_stats(jr)

    monkeypatch.setattr(grid_tester_module, "cell_stats", _spy_cell_stats)

    routed = grid_tester_module._run_grid_cell(engine, strategy_path, **kwargs)
    assert routed["status"] == "success", routed
    assert len(stats_calls) == 1
    assert "spec_inexpressible" not in routed

    monkeypatch.setattr(
        grid_tester_module, "probe_cell_job_spec",
        lambda **kw: (None, "test_forced"),
    )
    legacy = grid_tester_module._run_grid_cell(engine, strategy_path, **kwargs)

    # ``spec_inexpressible`` is routing provenance, not market data — the
    # forced-legacy cell carries it (and the probe's reason next to it),
    # the routed one does not.
    assert legacy.pop("spec_inexpressible") is True
    assert legacy.pop("spec_inexpressible_reason") == "test_forced"
    assert routed == legacy


def _assert_engine_run_requests_match(
    legacy_request: EngineRunRequest, routed_request: EngineRunRequest
) -> None:
    """Field-for-field ``EngineRunRequest`` parity between a legacy cell
    and its routed twin. ``data_source`` is excluded (pin provenance the
    cell strips before stats, not an engine knob); ``data_dir`` compares
    effective values — the legacy runners spell the default ``""`` where
    ``run_job`` records the resolved root, and every engine treats
    ``""`` as ``DATA_DIR``."""
    import dataclasses

    from shared.constants import DATA_DIR

    for field in dataclasses.fields(EngineRunRequest):
        if field.name == "data_source":
            continue
        legacy_value = getattr(legacy_request, field.name)
        routed_value = getattr(routed_request, field.name)
        if field.name == "data_dir":
            legacy_value = legacy_value or str(DATA_DIR)
            routed_value = routed_value or str(DATA_DIR)
        assert legacy_value == routed_value, (
            f"EngineRunRequest.{field.name} diverges: "
            f"{legacy_value!r} != {routed_value!r}"
        )


def _capture_engine_run_requests(monkeypatch, cell_module):
    """Spy on both config-building entry points: the module's own
    ``build_backtest_config`` (legacy path) and ``runner.job.
    build_engine_run`` — the name ``run_job`` resolves for every routed
    cell."""
    legacy_requests: list[EngineRunRequest] = []
    routed_requests: list[EngineRunRequest] = []
    real_bcc = cell_module.build_backtest_config
    real_ber = rjob.build_engine_run

    def capture_legacy(request, **kwargs):
        legacy_requests.append(request)
        return real_bcc(request, **kwargs)

    def capture_routed(request):
        routed_requests.append(request)
        return real_ber(request)

    monkeypatch.setattr(cell_module, "build_backtest_config", capture_legacy)
    monkeypatch.setattr(rjob, "build_engine_run", capture_routed)
    return legacy_requests, routed_requests


def test_grid_cell_engine_run_request_matches_between_paths(monkeypatch):
    """``grid_tester._run_grid_cell`` knob parity: the ``EngineRunRequest``
    ``run_job`` builds for a routed cell must equal the legacy request
    field-for-field, so a knob added to one side without the other fails
    loudly instead of silently diverging routed and legacy cells."""
    import runner.grid_tester as grid_tester_module
    from runner.engine_pkg import trading_engine
    from runner.fees import ZeroFeeModel

    _write_data_dir_store("JGRIDREQPARITY")
    monkeypatch.setattr(
        trading_engine, "resolve_fee_model", lambda params: ZeroFeeModel()
    )
    engine = get_engine("native")
    strategy_path = str(rjob.resolve_strategy_path("example_sma"))
    kwargs = {
        "strategy_slug": "example_sma",
        "symbol": "JGRIDREQPARITY",
        "timeframe": "1h",
        "start": "2024-01-01",
        "end": "2024-03-31",
        "capital": 100_000.0,
        "risk_per_trade_pct": 0.01,
    }

    legacy_requests, routed_requests = _capture_engine_run_requests(
        monkeypatch, grid_tester_module
    )
    real_cell_job_spec = grid_tester_module.probe_cell_job_spec

    routed = grid_tester_module._run_grid_cell(engine, strategy_path, **kwargs)
    assert routed["status"] == "success", routed

    monkeypatch.setattr(
        grid_tester_module, "probe_cell_job_spec",
        lambda **kw: (None, "test_forced"),
    )
    legacy = grid_tester_module._run_grid_cell(engine, strategy_path, **kwargs)
    assert legacy["status"] == "success", legacy
    monkeypatch.setattr(grid_tester_module, "probe_cell_job_spec", real_cell_job_spec)

    assert len(legacy_requests) == len(routed_requests) == 1
    _assert_engine_run_requests_match(legacy_requests[0], routed_requests[0])


def test_matrix_cell_payloads_match_legacy(monkeypatch, tmp_path):
    """``backtest_matrix.run_strategy_grid`` routed cells must persist the
    SAME per-cell payload the legacy path produces — stats convention is
    decided once in ``cell_stats``."""
    import runner.backtest_matrix as matrix_module
    from runner.engine_pkg import trading_engine
    from runner.fees import ZeroFeeModel

    _write_data_dir_store("JGRIDMX")
    monkeypatch.setattr(
        trading_engine, "resolve_fee_model", lambda params: ZeroFeeModel()
    )
    monkeypatch.setattr(
        matrix_module, "GRID_RESULTS_DIR", tmp_path / "grid_results"
    )
    monkeypatch.setattr(matrix_module, "save_grid_result", lambda **kw: None)

    stats_calls: list[object] = []
    real_cell_stats = matrix_module.cell_stats

    def _spy_cell_stats(jr):
        stats_calls.append(jr)
        return real_cell_stats(jr)

    monkeypatch.setattr(matrix_module, "cell_stats", _spy_cell_stats)

    def _run_grid():
        return matrix_module.run_strategy_grid(
            strategy_slug="example_sma",
            symbols=["JGRIDMX"],
            timeframes=["1h"],
            start="2024-01-01",
            end="2024-03-31",
            engine_name="native",
        )

    routed = _run_grid()
    routed_cell = routed["results"]["JGRIDMX"]["1h"]
    assert routed_cell["status"] == "success", routed_cell
    assert len(stats_calls) == 1
    assert routed["spec_inexpressible_cells"] == 0
    assert "spec_inexpressible" not in routed_cell

    monkeypatch.setattr(matrix_module, "probe_cell_job_spec", lambda **kw: (None, "test_forced"))
    legacy = _run_grid()
    legacy_cell = legacy["results"]["JGRIDMX"]["1h"]

    # ``spec_inexpressible`` is routing provenance, not market data —
    # same for the recorded reason next to it.
    assert legacy["spec_inexpressible_cells"] == 1
    assert legacy_cell.pop("spec_inexpressible") is True
    assert legacy_cell.pop("spec_inexpressible_reason") == "test_forced"
    assert routed_cell == legacy_cell


def test_matrix_cell_engine_run_request_matches_between_paths(
    monkeypatch, tmp_path
):
    """``backtest_matrix.run_strategy_grid`` knob parity: same contract as
    the ``grid_tester``/``backtest_grid`` differentials — the routed
    ``EngineRunRequest`` must equal the legacy one field-for-field."""
    import runner.backtest_matrix as matrix_module
    from runner.engine_pkg import trading_engine
    from runner.fees import ZeroFeeModel

    _write_data_dir_store("JGRIDMXREQ")
    monkeypatch.setattr(
        trading_engine, "resolve_fee_model", lambda params: ZeroFeeModel()
    )
    monkeypatch.setattr(
        matrix_module, "GRID_RESULTS_DIR", tmp_path / "grid_results"
    )
    monkeypatch.setattr(matrix_module, "save_grid_result", lambda **kw: None)

    legacy_requests, routed_requests = _capture_engine_run_requests(
        monkeypatch, matrix_module
    )
    real_cell_job_spec = matrix_module.probe_cell_job_spec

    def _run_grid():
        return matrix_module.run_strategy_grid(
            strategy_slug="example_sma",
            symbols=["JGRIDMXREQ"],
            timeframes=["1h"],
            start="2024-01-01",
            end="2024-03-31",
            engine_name="native",
        )

    routed = _run_grid()
    routed_cell = routed["results"]["JGRIDMXREQ"]["1h"]
    assert routed_cell["status"] == "success", routed_cell

    monkeypatch.setattr(matrix_module, "probe_cell_job_spec", lambda **kw: (None, "test_forced"))
    legacy = _run_grid()
    legacy_cell = legacy["results"]["JGRIDMXREQ"]["1h"]
    assert legacy_cell["status"] == "success", legacy_cell
    monkeypatch.setattr(matrix_module, "probe_cell_job_spec", real_cell_job_spec)

    assert len(legacy_requests) == len(routed_requests) == 1
    _assert_engine_run_requests_match(legacy_requests[0], routed_requests[0])


# ─── run_strategy_grid routing ────────────────────────────────────────────────


def _write_data_dir_store(symbol: str = "JGRID") -> None:
    """A two-sided store inside the session DATA_DIR for run_strategy_grid."""
    from shared.constants import DATA_DIR

    ohlcv_store.write_frame(
        DATA_DIR, "jobgrid_src", symbol, "1h", _two_sided_frame(900),
        asset_class="equities",
    )


def test_run_strategy_grid_routes_expressible_cell_through_run_job(
    monkeypatch, tmp_path
):
    """An expressible cell (native + registered slug + pinned two-sided
    data) goes through ``run_job``; the aggregate still reports the cell
    error the fee-less spec produces — identical to the legacy outcome."""
    import runner.grid_tester as grid_tester_module

    _write_data_dir_store()
    calls: list[rjob.JobSpec] = []
    real_run_cell_job = job_grid.run_cell_job

    def _spy(spec, **kwargs):
        calls.append(spec)
        return real_run_cell_job(spec, **kwargs)

    monkeypatch.setattr(grid_tester_module, "run_cell_job", _spy)
    monkeypatch.setattr(grid_tester_module, "GRID_RESULTS_DIR", tmp_path / "grid_results")

    result = grid_tester_module.run_strategy_grid(
        strategy_slug="example_sma",
        symbols=["JGRID"],
        timeframes=["1h"],
        start="2024-01-01",
        end="2024-03-31",
        engine_name="native",
    )

    # The cell was expressed as a spec and run through run_job. With no fee
    # declaration the engine refuses the run — the same all-error outcome
    # the legacy path produced, now surfaced through the job entry point.
    assert len(calls) == 1
    assert calls[0].strategy == "example_sma"
    assert calls[0].data.source == "jobgrid_src"
    assert result["status"] == "error"
    assert "All 1 grid cells failed" in result["message"]
    # The cell errored inside run_job (fee-less spec) — it was
    # expressible, so no unpinned-cell marker or count.
    assert result["results"]["JGRID"]["1h"].get("spec_inexpressible") is None


def test_run_strategy_grid_keeps_legacy_path_for_other_engines(
    monkeypatch, tmp_path, caplog
):
    """Non-native engines are not spec-expressible: ``run_job`` is never
    called and the injected engine still receives the cell. The grid
    counts and warns about the unpinned cells — an unpinned grid must
    be loud, not just survivable."""
    import logging
    from types import SimpleNamespace

    import runner.grid_tester as grid_tester_module

    _write_data_dir_store("JGRID2")

    class FakeEngine:
        name = "fake_engine"
        # #318: a non-native adapter must declare its own fill default —
        # without this the builder refuses the ``signal_exit_fill=None``
        # request before the legacy path can hand the cell to the engine.
        default_signal_exit_fill = "next_open"

        def __init__(self):
            self.calls = 0

        def run(self, config, strategy_path, progress_callback=None):
            self.calls += 1
            raise RuntimeError("fake engine marker")

    engine = FakeEngine()
    strategy_file = tmp_path / "strategies" / "example_sma.py"
    strategy_file.parent.mkdir(parents=True, exist_ok=True)
    strategy_file.write_text("STRATEGY_META = {'name': 'example_sma'}\n")

    monkeypatch.setattr(
        grid_tester_module,
        "find_strategy_entry",
        lambda slug: SimpleNamespace(slug=slug, file_path=strategy_file),
    )
    monkeypatch.setattr(grid_tester_module, "get_engine", lambda name: engine)
    monkeypatch.setattr(grid_tester_module, "GRID_RESULTS_DIR", tmp_path / "grid_results")

    def _no_run_cell_job(*args, **kwargs):  # pragma: no cover - must not be called
        raise AssertionError("run_cell_job must not run for a non-native engine")

    monkeypatch.setattr(grid_tester_module, "run_cell_job", _no_run_cell_job)

    with caplog.at_level(logging.WARNING, logger="runner.grid_tester"):
        result = grid_tester_module.run_strategy_grid(
            strategy_slug="example_sma",
            symbols=["JGRID2"],
            timeframes=["1h"],
            start="2024-01-01",
            end="2024-03-31",
            engine_name="fake_engine",
        )

    assert engine.calls == 1
    assert result["status"] == "error"
    # The all-error early return carries the matrix but not the payload
    # counts — the WARNING still fired for the unpinned cell.
    assert any(
        "spec-inexpressible" in record.getMessage()
        and record.levelno == logging.WARNING
        for record in caplog.records
    )


def test_grid_cell_falls_back_to_legacy_on_manifest_mismatch(
    monkeypatch, caplog
):
    """``grid_tester._run_grid_cell`` must apply the same
    ``ManifestMismatchError`` fallback as ``backtest_grid``: a manifest
    rewrite between pin and verify falls through to the legacy engine
    path instead of becoming a cell error. The fallback is logged — the
    cell record cannot distinguish a pinned from an unpinned run."""
    import logging

    import runner.grid_tester as grid_tester_module

    _write_data_dir_store("JGRIDFB")

    def _boom(spec, **kwargs):
        raise rjob.ManifestMismatchError("manifest changed mid-run")

    monkeypatch.setattr(grid_tester_module, "run_cell_job", _boom)

    class FakeEngine:
        name = "native"
        # #318: the fill default is adapter-declared; the double models the
        # native engine, which declares ``next_open``.
        default_signal_exit_fill = "next_open"

        def __init__(self):
            self.calls = 0

        def run(self, config, strategy_path, progress_callback=None):
            self.calls += 1
            return SimpleNamespace(stats={"total_trades": 0}, trades=[])

    engine = FakeEngine()
    strategy_path = str(rjob.resolve_strategy_path("example_sma"))
    with caplog.at_level(logging.INFO, logger="runner.grid_tester"):
        cell = grid_tester_module._run_grid_cell(
            engine,
            strategy_path,
            strategy_slug="example_sma",
            symbol="JGRIDFB",
            timeframe="1h",
            start="2024-01-01",
            end="2024-03-31",
            capital=100_000.0,
            risk_per_trade_pct=0.01,
        )

    assert engine.calls == 1
    assert cell["status"] == "no_trades"
    # The degraded cell is marked so a grid summary can count how many
    # cells ran unpinned — absent on pinned-routed and designed-legacy
    # cells alike.
    assert cell["pin_fallback"] is True
    # WARNING, not INFO: the cell record cannot tell a pinned artifact
    # from an unpinned one, so a degraded pin must be loud.
    assert any(
        "fell back to the legacy path" in record.getMessage()
        and record.levelno == logging.WARNING
        for record in caplog.records
    )


def test_grid_cell_fails_on_store_fault_not_pin_race(monkeypatch):
    """A ``JobSpecError`` from ``run_cell_job`` (e.g. a ``find_dataset``
    store fault while fingerprinting the cell's datasets) is NOT a pin
    race: the cell must error out, not fall back to the unpinned legacy
    path — a persistently faulty store would otherwise turn every routed
    cell of a grid into a silent unpinned "ok"."""
    import runner.grid_tester as grid_tester_module

    _write_data_dir_store("JGRIDFB2")

    def _boom(spec, **kwargs):
        raise rjob.JobSpecError("cannot resolve OHLCV dataset: store fault")

    monkeypatch.setattr(grid_tester_module, "run_cell_job", _boom)

    class FakeEngine:
        name = "native"
        # #318: the fill default is adapter-declared; the double models the
        # native engine, which declares ``next_open``.
        default_signal_exit_fill = "next_open"

        def __init__(self):
            self.calls = 0

        def run(self, config, strategy_path, progress_callback=None):
            self.calls += 1
            return SimpleNamespace(stats={"total_trades": 0}, trades=[])

    engine = FakeEngine()
    strategy_path = str(rjob.resolve_strategy_path("example_sma"))
    cell = grid_tester_module._run_grid_cell(
        engine,
        strategy_path,
        strategy_slug="example_sma",
        symbol="JGRIDFB2",
        timeframe="1h",
        start="2024-01-01",
        end="2024-03-31",
        capital=100_000.0,
        risk_per_trade_pct=0.01,
    )

    assert cell["status"] == "error"
    assert "pin_fallback" not in cell
    # The legacy path is never attempted: running unpinned on a broken
    # store is exactly what the pin exists to prevent.
    assert engine.calls == 0


def test_grid_payload_counts_pin_fallback_cells(
    monkeypatch, tmp_path, caplog, isolated_db
):
    """``grid_tester.run_strategy_grid`` folds the degraded-pin count
    into the persisted payload — the grid record, not just per-cell
    WARNING logs, shows the run went out partly unpinned."""
    import logging

    import runner.grid_tester as grid_tester_module

    _write_data_dir_store("JGRIDFB3")

    def _boom(spec, **kwargs):
        raise rjob.ManifestMismatchError("manifest changed mid-run")

    class FakeEngine:
        name = "native"
        # #318: the fill default is adapter-declared; the double models the
        # native engine, which declares ``next_open``.
        default_signal_exit_fill = "next_open"

        def __init__(self):
            self.calls = 0

        def run(self, config, strategy_path, progress_callback=None):
            self.calls += 1
            return SimpleNamespace(stats={"total_trades": 0}, trades=[])

    engine = FakeEngine()
    monkeypatch.setattr(grid_tester_module, "run_cell_job", _boom)
    monkeypatch.setattr(grid_tester_module, "get_engine", lambda name: engine)
    monkeypatch.setattr(
        grid_tester_module, "GRID_RESULTS_DIR", tmp_path / "grid_results"
    )

    with caplog.at_level(logging.INFO, logger="runner.grid_tester"):
        result = grid_tester_module.run_strategy_grid(
            strategy_slug="example_sma",
            symbols=["JGRIDFB3"],
            timeframes=["1h"],
            start="2024-01-01",
            end="2024-03-31",
            engine_name="native",
        )

    assert engine.calls == 1
    cell = result["results"]["JGRIDFB3"]["1h"]
    assert cell["pin_fallback"] is True
    assert result["pin_fallback_cells"] == 1


def test_matrix_cell_falls_back_to_legacy_on_manifest_mismatch(
    monkeypatch, tmp_path, caplog
):
    """``backtest_matrix.run_strategy_grid`` applies the same
    ``ManifestMismatchError`` fallback: the cell runs the legacy engine
    path instead of recording a cell error. The fallback is logged — the
    cell record cannot distinguish a pinned from an unpinned run."""
    import logging

    import runner.backtest_matrix as matrix_module

    _write_data_dir_store("JGRIDFB2")

    def _boom(spec, **kwargs):
        raise rjob.ManifestMismatchError("manifest changed mid-run")

    class FakeEngine:
        name = "native"
        # #318: the fill default is adapter-declared; the double models the
        # native engine, which declares ``next_open``.
        default_signal_exit_fill = "next_open"

        def __init__(self):
            self.calls = 0

        def run(self, config, strategy_path, progress_callback=None):
            self.calls += 1
            return SimpleNamespace(stats={"total_trades": 0}, trades=[])

    engine = FakeEngine()
    monkeypatch.setattr(matrix_module, "run_cell_job", _boom)
    monkeypatch.setattr(matrix_module, "get_engine", lambda name: engine)
    monkeypatch.setattr(
        matrix_module, "GRID_RESULTS_DIR", tmp_path / "grid_results"
    )
    monkeypatch.setattr(matrix_module, "save_grid_result", lambda **kw: None)

    with caplog.at_level(logging.INFO, logger="runner.matrix"):
        result = matrix_module.run_strategy_grid(
            strategy_slug="example_sma",
            symbols=["JGRIDFB2"],
            timeframes=["1h"],
            start="2024-01-01",
            end="2024-03-31",
            engine_name="native",
        )

    assert engine.calls == 1
    cell = result["results"]["JGRIDFB2"]["1h"]
    assert cell["status"] == "success"
    assert cell["total_trades"] == 0.0
    assert cell["pin_fallback"] is True
    # The degraded count is folded into the persisted grid payload —
    # not just per-cell WARNING logs.
    assert result["pin_fallback_cells"] == 1
    assert any(
        "fell back to the legacy path" in record.getMessage()
        and record.levelno == logging.WARNING
        for record in caplog.records
    )


def test_matrix_cell_fails_on_store_fault_not_pin_race(
    monkeypatch, tmp_path
):
    """A ``JobSpecError`` from ``run_cell_job`` (e.g. a ``find_dataset``
    store fault while fingerprinting the cell's datasets) is NOT a pin
    race: the cell must error out, not fall back to the unpinned legacy
    path — a persistently faulty store would otherwise turn every routed
    cell of a grid into a silent unpinned "ok"."""
    import runner.backtest_matrix as matrix_module

    _write_data_dir_store("JGRIDFB4")

    def _boom(spec, **kwargs):
        raise rjob.JobSpecError("cannot resolve OHLCV dataset: store fault")

    class FakeEngine:
        name = "native"
        # #318: the fill default is adapter-declared; the double models the
        # native engine, which declares ``next_open``.
        default_signal_exit_fill = "next_open"

        def __init__(self):
            self.calls = 0

        def run(self, config, strategy_path, progress_callback=None):
            self.calls += 1
            return SimpleNamespace(stats={"total_trades": 0}, trades=[])

    engine = FakeEngine()
    monkeypatch.setattr(matrix_module, "run_cell_job", _boom)
    monkeypatch.setattr(matrix_module, "get_engine", lambda name: engine)
    monkeypatch.setattr(
        matrix_module, "GRID_RESULTS_DIR", tmp_path / "grid_results"
    )
    monkeypatch.setattr(matrix_module, "save_grid_result", lambda **kw: None)

    result = matrix_module.run_strategy_grid(
        strategy_slug="example_sma",
        symbols=["JGRIDFB4"],
        timeframes=["1h"],
        start="2024-01-01",
        end="2024-03-31",
        engine_name="native",
    )

    cell = result["results"]["JGRIDFB4"]["1h"]
    assert cell["status"] == "error"
    assert "pin_fallback" not in cell
    # The legacy path is never attempted: running unpinned on a broken
    # store is exactly what the pin exists to prevent.
    assert engine.calls == 0


# ─── backtest_grid in-process cell routing ────────────────────────────────────


def test_backtest_grid_cell_routes_through_run_job(store, tmp_path, monkeypatch):
    """``run_one_backtest_in_process`` expresses an eligible cell as a spec
    and runs it through ``run_job``, then re-persists the SAME
    BacktestResult at the grid's ``{run_id}.trades.json`` contract path
    with the grid-identity stamp — the artifact ``--resume`` and the
    viewer parse is unchanged."""
    import runner.backtest_grid as bg

    data_root, _sha = store
    strategy_path = str(rjob.resolve_strategy_path("example_sma"))
    out_dir = tmp_path / "cells"
    monkeypatch.setattr(bg, "ensure_backtest_data", lambda **kwargs: {})

    calls: list[rjob.JobSpec] = []
    real_run_job = bg.run_job

    def _spy(spec, out, **kwargs):
        calls.append(spec)
        return real_run_job(spec, out, **kwargs)

    monkeypatch.setattr(bg, "run_job", _spy)

    request = bg.CellRequest(
        strategy=strategy_path,
        symbol="PARITY",
        timeframe="1h",
        start="2024-01-01",
        end="2024-06-30",
        engine="native",
        capital=100_000.0,
        risk_pct=0.01,
        params={"fees": "zero"},
        output_dir=out_dir,
        data_dir=str(data_root),
        save_sqlite=False,
    )
    record = bg.run_one_backtest_in_process(request)

    assert record["status"] == "ok", record.get("error")
    assert len(calls) == 1
    assert calls[0].data.source == "testsrc"
    # CellRequest's intrabar_resolution default must reach the spec — the
    # job path must not silently fall back to the JobSpec "main_timeframe".
    assert calls[0].modeling_resolution == "open_close"

    artifact = Path(record["output"])
    assert artifact.name == f"{record['run_id']}.trades.json"
    assert artifact.is_file()
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    assert payload["meta"]["id"] == record["run_id"]
    assert payload["meta"]["data"]["grid_identity"]["fingerprint"] == record[
        "grid_identity"
    ]
    # The cell record surfaces the canonical stats read back from the
    # persisted artifact, exactly like the legacy path.
    assert record["total_trades"] == len(payload.get("trades", []))


def test_backtest_grid_cell_fails_on_store_fault_not_pin_race(
    store, tmp_path, monkeypatch
):
    """A ``JobSpecError`` from ``run_job`` (e.g. a ``find_dataset`` store
    fault while fingerprinting the cell's datasets, or a pin-root/run-root
    mismatch — a caller bug) is NOT a pin race: the cell must fail, not
    fall back to the unpinned legacy path. A persistently faulty store
    would otherwise turn every routed cell into a silent unpinned "ok"."""
    import runner.backtest_grid as bg

    data_root, _sha = store
    monkeypatch.setattr(bg, "ensure_backtest_data", lambda **kwargs: {})

    def _boom(spec, out, **kwargs):
        raise rjob.JobSpecError("cannot resolve OHLCV dataset: store fault")

    class FakeEngine:
        name = "native"
        # #318: the fill default is adapter-declared; the double models the
        # native engine, which declares ``next_open``.
        default_signal_exit_fill = "next_open"

        def __init__(self):
            self.calls = 0

        def validate_config(self, config):
            return []

        def run(self, config, strategy_path, progress_callback=None):
            self.calls += 1
            return SimpleNamespace(stats={"total_trades": 0}, trades=[])

    engine = FakeEngine()
    monkeypatch.setattr(bg, "run_job", _boom)
    monkeypatch.setattr(bg, "get_engine", lambda name: engine)

    request = bg.CellRequest(
        strategy=str(rjob.resolve_strategy_path("example_sma")),
        symbol="PARITY",
        timeframe="1h",
        start="2024-01-01",
        end="2024-06-30",
        engine="native",
        capital=100_000.0,
        risk_pct=0.01,
        params={"fees": "zero"},
        output_dir=tmp_path / "cells",
        data_dir=str(data_root),
        save_sqlite=False,
    )
    record = bg.run_one_backtest_in_process(request)

    assert record["status"] == "failed"
    assert "pin_fallback" not in record
    # The legacy path is never attempted: running unpinned on a broken
    # store is exactly what the pin exists to prevent.
    assert engine.calls == 0


def test_backtest_grid_failed_cell_keeps_its_pin_fallback_marker(
    store, tmp_path, monkeypatch
):
    """A cell that degraded to the legacy path (pin race) and then failed
    must still count as unpinned, like ``grid_tester`` and
    ``backtest_matrix`` error rows: the in-process failed row keeps
    ``pin_fallback`` so ``pin_fallback_cells`` does not undercount."""
    import runner.backtest_grid as bg

    data_root, _sha = store
    monkeypatch.setattr(bg, "ensure_backtest_data", lambda **kwargs: {})

    def _race(spec, out, **kwargs):
        raise rjob.ManifestMismatchError("manifest rewritten by a sibling cell")

    class RejectingEngine:
        name = "native"
        # #318: the fill default is adapter-declared; the double models the
        # native engine, which declares ``next_open``.
        default_signal_exit_fill = "next_open"

        def validate_config(self, config):
            return ["boom"]

        def run(self, config, strategy_path, progress_callback=None):
            raise AssertionError("a rejected config must not run")

    monkeypatch.setattr(bg, "run_job", _race)
    monkeypatch.setattr(bg, "get_engine", lambda name: RejectingEngine())

    request = bg.CellRequest(
        strategy=str(rjob.resolve_strategy_path("example_sma")),
        symbol="PARITY",
        timeframe="1h",
        start="2024-01-01",
        end="2024-06-30",
        engine="native",
        capital=100_000.0,
        risk_pct=0.01,
        params={"fees": "zero"},
        output_dir=tmp_path / "cells",
        data_dir=str(data_root),
        save_sqlite=False,
    )
    record = bg.run_one_backtest_in_process(request)

    assert record["status"] == "failed"
    assert record.get("pin_fallback") is True


@pytest.mark.parametrize("intrabar_source", ["other_src", "base_src"])
def test_backtest_grid_cell_intrabar_timeframes_match_legacy(
    tmp_path, monkeypatch, intrabar_source
):
    """``intrabar_resolution="1m"`` must load the 1m frame exactly like the
    legacy cell — whether it lives under the pinned source or another.

    With the 1m dataset under ``other_src`` the spec is inexpressible and
    the cell takes the legacy path; under ``base_src`` it routes through
    ``run_job``. Either way ``meta.data.timeframes`` lists BOTH frames —
    the job path used to silently drop the intrabar walk."""
    import runner.backtest_grid as bg

    data_root = _intrabar_store(tmp_path, intrabar_source)
    monkeypatch.setattr(bg, "ensure_backtest_data", lambda **kwargs: {})
    strategy_path = str(rjob.resolve_strategy_path("example_sma"))

    run_job_calls: list[rjob.JobSpec] = []
    real_run_job = bg.run_job

    def _spy(spec, out, **kwargs):
        run_job_calls.append(spec)
        return real_run_job(spec, out, **kwargs)

    monkeypatch.setattr(bg, "run_job", _spy)

    request = bg.CellRequest(
        strategy=strategy_path,
        symbol="PARITY",
        timeframe="1h",
        start="2024-01-01",
        end="2024-03-31",
        engine="native",
        capital=100_000.0,
        risk_pct=0.01,
        intrabar_resolution="1m",
        params={"fees": "zero"},
        output_dir=tmp_path / "cells",
        data_dir=str(data_root),
        save_sqlite=False,
    )
    record = bg.run_one_backtest_in_process(request)

    assert record["status"] == "ok", record.get("error")
    if intrabar_source == "base_src":
        assert len(run_job_calls) == 1
    else:
        assert run_job_calls == []
    payload = json.loads(Path(record["output"]).read_text())
    assert payload["meta"]["data"]["timeframes"] == ["1h", "1m"]


def test_backtest_grid_cell_falls_back_to_legacy_on_manifest_mismatch(
    store, tmp_path, monkeypatch
):
    """A manifest rewrite between the spec pin and ``run_job``'s re-verify
    (a sibling cell's auto-download) must not fail a cell the legacy path
    could run — the cell falls back to the unpinned engine path."""
    import runner.backtest_grid as bg

    data_root, _sha = store
    monkeypatch.setattr(bg, "ensure_backtest_data", lambda **kwargs: {})

    calls: list[rjob.JobSpec] = []

    def _boom(spec, out, **kwargs):
        calls.append(spec)
        raise rjob.ManifestMismatchError("manifest changed mid-run")

    monkeypatch.setattr(bg, "run_job", _boom)

    strategy_path = str(rjob.resolve_strategy_path("example_sma"))
    request = bg.CellRequest(
        strategy=strategy_path,
        symbol="PARITY",
        timeframe="1h",
        start="2024-01-01",
        end="2024-06-30",
        engine="native",
        capital=100_000.0,
        risk_pct=0.01,
        params={"fees": "zero"},
        output_dir=tmp_path / "cells",
        data_dir=str(data_root),
        save_sqlite=False,
    )
    record = bg.run_one_backtest_in_process(request)

    assert len(calls) == 1
    assert record["status"] == "ok", record.get("error")
    assert record["pin_fallback"] is True
    assert Path(record["output"]).is_file()
    # The persisted artifact is stamped too — a trades.json shows on its
    # own that the run was unpinned.
    artifact = json.loads(Path(record["output"]).read_text())
    assert artifact["meta"]["data"]["pin_fallback"] is True


def test_backtest_grid_cell_attaches_daily_equity_exactly_once(
    store, tmp_path, monkeypatch
):
    """``attach_daily_equity`` is NOT idempotent: a second pass feeds the
    curve the first pass adopted back in as the engine curve, which
    diverges whenever the engine curve fails the density gate. ``run_job``
    already attaches before ``result.json`` is written, so a routed cell
    must not attach again; the legacy path still owns its single attach."""
    import runner.backtest_grid as bg

    data_root, _sha = store
    monkeypatch.setattr(bg, "ensure_backtest_data", lambda **kwargs: {})

    calls = 0
    real_attach = bg.attach_daily_equity

    def _spy(result, **kwargs):
        nonlocal calls
        calls += 1
        return real_attach(result, **kwargs)

    monkeypatch.setattr(bg, "attach_daily_equity", _spy)

    strategy_path = str(rjob.resolve_strategy_path("example_sma"))

    def _run_cell(output_dir: Path) -> dict:
        request = bg.CellRequest(
            strategy=strategy_path,
            symbol="PARITY",
            timeframe="1h",
            start="2024-01-01",
            end="2024-06-30",
            engine="native",
            capital=100_000.0,
            risk_pct=0.01,
            params={"fees": "zero"},
            output_dir=output_dir,
            data_dir=str(data_root),
            save_sqlite=False,
        )
        return bg.run_one_backtest_in_process(request)

    # Routed through run_job: attach already ran inside it (job.py binds its
    # own reference, so this spy only sees the cell body's call). The
    # artifact must carry the attach stamp — the cell body's skip is
    # derived from it, so a run_job that stopped attaching would surface
    # here rather than as a silently bare equity curve.
    routed = _run_cell(tmp_path / "routed")
    assert routed["status"] == "ok", routed.get("error")
    assert calls == 0
    routed_payload = json.loads(Path(routed["output"]).read_text())
    assert "equity_frequency" in routed_payload["meta"]["data"]

    # Legacy path: the cell body owns the single attach.
    monkeypatch.setattr(bg, "probe_cell_job_spec", lambda **kwargs: (None, "test_forced"))
    legacy = _run_cell(tmp_path / "legacy")
    assert legacy["status"] == "ok", legacy.get("error")
    assert calls == 1


def test_resume_does_not_reattach_daily_equity(store, tmp_path, monkeypatch):
    """``--resume`` must not re-attach daily equity to an artifact that
    already carries ``meta.data["equity_frequency"]``.

    ``attach_daily_equity`` is not idempotent: a second pass feeds the
    adopted curve back in as the engine curve and diverges whenever it
    fails the density gate. Before this guard, every ``--resume`` re-ran
    attach on reused cells — including artifacts written before the stamp
    existed — so resumed grids could report different stats from the
    original run. The skip is derived from the artifact stamp, not a
    routing flag, so it covers legacy, routed and pre-PR artifacts."""
    import runner.backtest_grid as bg
    from shared.models import BacktestResult

    data_root, _sha = store
    monkeypatch.setattr(bg, "ensure_backtest_data", lambda **kwargs: {})

    strategy_path = str(rjob.resolve_strategy_path("example_sma"))
    output_dir = tmp_path / "cells"

    def _request() -> bg.CellRequest:
        return bg.CellRequest(
            strategy=strategy_path,
            symbol="PARITY",
            timeframe="1h",
            start="2024-01-01",
            end="2024-06-30",
            engine="native",
            capital=100_000.0,
            risk_pct=0.01,
            params={"fees": "zero"},
            output_dir=output_dir,
            data_dir=str(data_root),
            skip_existing=True,
            save_sqlite=False,
        )

    first = bg.run_one_backtest_in_process(_request())
    assert first["status"] == "ok", first.get("error")

    artifact = BacktestResult.load(Path(first["output"]))
    stats_before = dict(artifact.stats)
    curve_before = artifact.meta.data.get("daily_equity_curve")
    freq_before = artifact.meta.data.get("equity_frequency")
    # The run attached — there is a stamp for the resume guard to skip on.
    assert freq_before

    calls = 0
    real_attach = bg.attach_daily_equity

    def _spy(result, **kwargs):
        nonlocal calls
        calls += 1
        return real_attach(result, **kwargs)

    monkeypatch.setattr(bg, "attach_daily_equity", _spy)

    record = bg._init_cell_result(_request())

    assert record["status"] == "skipped_existing"
    assert calls == 0
    # The reused row and the re-saved artifact carry the SAME stats and
    # daily curve the original run published — resume is a no-op, not a
    # recompute.
    after = BacktestResult.load(Path(first["output"]))
    assert after.stats == stats_before
    assert after.meta.data.get("daily_equity_curve") == curve_before
    assert after.meta.data.get("equity_frequency") == freq_before


def test_resume_of_routed_cell_stays_unflagged(store, tmp_path, monkeypatch):
    """A routed artifact carries ``job_spec`` provenance, so ``--resume``
    must NOT stamp ``reused_unpinned`` on the row or the artifact — the
    cell ran pinned. This pins the
    ``and not existing_meta.get("job_spec")`` guard in
    ``backtest_grid._reuse_existing_cell_result``: deleting that clause
    (verified by hand mutation — the test then fails with
    ``record["reused_unpinned"] is True``) turns every resumed routed
    cell into a false unpinned count."""
    import runner.backtest_grid as bg
    from runner.job_grid import ROUTING_MARKERS
    from shared.models import BacktestResult

    data_root, _sha = store
    monkeypatch.setattr(bg, "ensure_backtest_data", lambda **kwargs: {})

    strategy_path = str(rjob.resolve_strategy_path("example_sma"))
    output_dir = tmp_path / "cells"

    def _request() -> bg.CellRequest:
        return bg.CellRequest(
            strategy=strategy_path,
            symbol="PARITY",
            timeframe="1h",
            start="2024-01-01",
            end="2024-06-30",
            engine="native",
            capital=100_000.0,
            risk_pct=0.01,
            params={"fees": "zero"},
            output_dir=output_dir,
            data_dir=str(data_root),
            skip_existing=True,
            save_sqlite=False,
        )

    first = bg.run_one_backtest_in_process(_request())
    assert first["status"] == "ok", first.get("error")

    artifact = BacktestResult.load(Path(first["output"]))
    # Routed provenance: run_job stamps job_spec on every routed artifact.
    assert artifact.meta.data.get("job_spec")
    stats_before = dict(artifact.stats)

    record = bg._init_cell_result(_request())

    assert record["status"] == "skipped_existing"
    for marker in ROUTING_MARKERS:
        assert marker not in record, marker
    after = BacktestResult.load(Path(first["output"]))
    for marker in ROUTING_MARKERS:
        assert marker not in after.meta.data, marker
    # Resume is a no-op on a routed artifact: identical stats.
    assert after.stats == stats_before


def test_venue_context_keys_cover_every_execution_context_read():
    """``VENUE_CONTEXT_KEYS`` must name every ``execution_context`` key
    ``_result_venue_context``/``book_asset_class`` reads that steers
    venue resolution — a new venue input added to stats.py without the
    same edit here would leave routed artifacts annualising under a
    convention legacy cells never saw. ``symbols`` is the deliberate
    exception: it identifies the book, not the venue, and legacy
    artifacts resolve it identically."""
    import re

    import runner.stats as stats_module

    source = Path(stats_module.__file__).read_text()
    read_keys = set(
        re.findall(r'execution_context\.get\("(\w+)"\)', source)
    )
    assert read_keys == set(stats_module.VENUE_CONTEXT_KEYS) | {"symbols"}
    # And the strip set must not name keys stats.py never reads.
    assert stats_module.VENUE_CONTEXT_KEYS <= read_keys


def test_venue_context_guard_covers_meta_data_fallback_reads():
    """``_result_venue_context``/``book_asset_class`` also read venue
    inputs off the TOP-LEVEL ``meta.data`` fallbacks (``source``,
    ``data_dir``, ``asset_class``, ``timeframes``) — the strip only
    touches ``execution_context``, so a routed artifact carrying a
    top-level venue key the legacy artifact lacks would still switch
    the annualisation convention. This guard pins the exact set of
    ``meta_data.get`` keys those two functions read: a new venue
    fallback added to stats.py fails here until it is dispositioned
    (stripped, proven identical on both paths, or exempted)."""
    import re

    import runner.stats as stats_module

    source = Path(stats_module.__file__).read_text()
    venue_source = ""
    for fn in ("_result_venue_context", "book_asset_class"):
        match = re.search(
            rf"\ndef {fn}\(.*?(?=\ndef |\Z)", source, re.DOTALL
        )
        assert match is not None, fn
        venue_source += match.group(0)
    meta_keys = set(re.findall(r'meta_data\.get\("(\w+)"\)', venue_source))
    assert meta_keys == {
        "asset_class",
        "data_dir",
        "execution_context",
        "source",
        "symbols",
        "timeframes",
    }


def test_non_venue_execution_context_reads_survive_the_cell_strip():
    """The routed-cell strip is an ALLOWLIST
    (``EXECUTION_CONTEXT_CELL_KEPT_KEYS``): every ``execution_context``
    key stats.py reads that is NOT a venue input must be in the kept set,
    or a routed cell loses provenance/convention input the legacy cell
    still resolves. Venue keys are deliberately absent — dropping them
    IS the strip."""
    import re

    import runner.stats as stats_module

    source = Path(stats_module.__file__).read_text()
    read_keys = set(
        re.findall(r'execution_context\.get\("(\w+)"\)', source)
    )
    non_venue_reads = read_keys - set(stats_module.VENUE_CONTEXT_KEYS)
    assert non_venue_reads <= set(
        stats_module.EXECUTION_CONTEXT_CELL_KEPT_KEYS
    )


def test_routed_cell_keeps_allowlisted_execution_context_keys(
    tmp_path, monkeypatch
):
    """The routed-cell strip keeps EVERY allowlisted ``execution_context``
    key and drops the rest — the WRITE-side membership needs a behavioral
    pin of its own: the read-side guard above stays green while a key
    (e.g. ``risk_config``) is deleted from
    ``EXECUTION_CONTEXT_CELL_KEPT_KEYS``, silently stripping provenance
    the routed artifact must carry exactly like the legacy cell's."""
    import runner.backtest_grid as bg
    from shared.models import BacktestMeta, BacktestResult

    artifact = tmp_path / "cell.trades.json"
    BacktestResult(
        meta=BacktestMeta(
            id="guard-strip",
            created_at="2024-01-06T00:00:00+00:00",
            engine="native",
            strategies=["demo"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-05",
            initial_capital=10_000.0,
            data={
                "symbols": ["PARITY"],
                "timeframes": ["1h"],
                "execution_context": {
                    "engine": "native",
                    "symbols": ["PARITY"],
                    "timeframe": "1h",
                    "initial_capital": 10_000.0,
                    "risk_config": {"max_risk_per_trade": 0.01},
                    # Venue inputs the legacy cell never wrote — the
                    # strip exists to drop them.
                    "asset_class": "equities",
                    "data_dir": "/data",
                    "data_source": "testsrc",
                    # A future venue input must be dropped by the
                    # allowlist, never kept by omission.
                    "future_venue_input": "x",
                },
            },
        ),
        trades=[],
        equity_curve=[],
        stats={},
    ).save(artifact)

    monkeypatch.setattr(
        bg,
        "run_job",
        lambda spec, out, **kwargs: SimpleNamespace(result_path=artifact),
    )

    result = bg._run_routed_cell_spec(object(), str(tmp_path), "PARITY", "1h", {})
    assert result is not None
    assert result.meta.data["execution_context"] == {
        "engine": "native",
        "symbols": ["PARITY"],
        "timeframe": "1h",
        "initial_capital": 10_000.0,
        "risk_config": {"max_risk_per_trade": 0.01},
    }


def test_only_daily_equity_writes_equity_frequency():
    """``backtest_grid`` skips ``attach_daily_equity`` on artifacts that
    already carry ``meta.data["equity_frequency"]`` — the stamp is the
    idempotency marker. That contract holds only while
    ``daily_equity.attach_daily_equity`` is the SOLE writer: a second
    writer (an engine, a post-processor) stamping the key without
    attaching the curve would make cells skip the attach and publish
    undaily-ized stats. Guard the single-writer invariant — across EVERY
    runtime source package, not just ``runner/``: a writer in ``shared/``
    or ``validation/`` is invisible to a single-root scan (pre-mortem on
    #589)."""
    import re

    import runner.daily_equity as daily_equity_module

    repo_root = Path(daily_equity_module.__file__).resolve().parents[1]
    runtime_roots = (
        "data_tools",
        "live_runner",
        "risk",
        "runner",
        "scheduler",
        "shared",
        "signal_bots",
        "validation",
        "viewer",
    )
    write_pattern = re.compile(r"""equity_frequency["']\]\s*=(?!=)""")
    writers = set()
    for root in runtime_roots:
        for path in sorted((repo_root / root).rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            if write_pattern.search(path.read_text()):
                writers.add(path.stem)
    assert writers == {"daily_equity"}


def test_routing_markers_round_trip_to_the_csv_writers(tmp_path):
    """``ROUTING_MARKERS`` is the single list the resume propagation
    (``_init_cell_result``) and BOTH matrix CSV writers read — pin that
    each CSV actually emits every marker, so a marker added to the
    constant cannot be dropped silently at summary time."""
    import csv

    import runner.backtest_grid as grid_module
    import runner.backtest_matrix as matrix_module
    from runner.job_grid import ROUTING_MARKERS

    for writer in (
        matrix_module.write_matrix_csv,
        grid_module.write_matrix_csv,
    ):
        path = writer(tmp_path, [])
        header = next(csv.reader(path.open(encoding="utf-8")))
        for marker in ROUTING_MARKERS:
            assert marker in header, (writer.__module__, marker)
    # And the resume path consumes the same list, not a copy — the marker
    # copy lives in the reuse helper ``_init_cell_result`` delegates to.
    assert "ROUTING_MARKERS" in inspect.getsource(
        grid_module._reuse_existing_cell_result
    )


def test_engine_stats_snapshot_precedes_post_processing(store, monkeypatch):
    """``run_job`` must snapshot ``engine_stats`` before ANY post-
    processor mutates ``result.stats`` — ``attach_daily_equity`` runs
    first and may add daily-return keys. Spy on it: the stats it sees
    must equal the published ``engine_stats`` exactly, or routed cells
    would report canonical-flavoured metrics legacy cells never did."""
    data_root, _sha = store
    spec = cell_job_spec(**_cell_kwargs(data_root))
    assert spec is not None

    captured: dict = {}
    real_attach = rjob.attach_daily_equity

    def _spy_attach(result, **kwargs):
        captured["stats_at_attach"] = dict(result.stats or {})
        return real_attach(result, **kwargs)

    monkeypatch.setattr(rjob, "attach_daily_equity", _spy_attach)
    job_result = run_cell_job(spec, data_root=data_root)

    assert job_result.engine_stats
    assert job_result.engine_stats == captured["stats_at_attach"]


def test_no_runner_reads_canonical_stats_off_a_job_result():
    """Cell payloads report ``cell_stats(job_result)`` — the engine's own
    stats — never ``JobResult.stats`` (the canonical venue-annualised
    merge). A future cell runner reading ``.stats`` off a ``JobResult``
    would silently mix conventions within one grid."""
    import re

    import runner.backtest_grid as grid_module

    # Scan EVERY package that can hold a JobResult — a hard-coded
    # module list is exactly how a fourth cell runner would slip past,
    # and so is a scan limited to ``runner/``: a consumer in
    # ``scheduler/``, ``scripts/`` or ``viewer/`` would otherwise be
    # invisible (pre-mortem on #589).
    repo_root = Path(grid_module.__file__).resolve().parent.parent
    modules = []
    scanned_roots = []
    for package in ("runner", "scheduler", "scripts", "viewer"):
        package_dir = repo_root / package
        if not package_dir.is_dir():
            continue
        scanned_roots.append(package)
        for path in sorted(package_dir.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            source = path.read_text()
            if re.search(r"\b(run_job|run_cell_job|JobResult)\b", source):
                modules.append((path.stem, source))
    assert set(scanned_roots) >= {"runner"}
    assert {name for name, _ in modules} >= {
        "backtest_grid",
        "backtest_matrix",
        "grid_tester",
        "job",
        "job_grid",
    }

    tester_source = matrix_source = ""
    for name, source in modules:
        assert not re.search(r"job_result\.stats\b", source), name
        assert not re.search(r"run_cell_job\([^)]*\)\.stats\b", source), name
        # Renaming the local must not evade the guard: bind every name
        # assigned from ``run_job``/``run_cell_job`` and assert ``.stats``
        # is never read off it — ``JobResult.stats`` is the canonical
        # venue-annualised merge, not the engine's own stats.
        for bound in re.findall(
            r"(\w+)\s*=\s*(?:run_job|run_cell_job)\(", source
        ):
            assert not re.search(rf"\b{bound}\.stats\b", source), (name, bound)
        if name == "grid_tester":
            tester_source = source
        elif name == "backtest_matrix":
            matrix_source = source
    # The two runners that build cell payloads from a JobResult must go
    # through ``cell_stats`` — the single stats-convention decision
    # point. (``backtest_grid`` re-persists the full artifact instead;
    # its docstring records why it does not consume the helper.)
    assert "cell_stats(" in tester_source
    assert "cell_stats(" in matrix_source


def test_engine_stats_snapshot_precedes_canonical_post_processing():
    """``run_job`` must snapshot ``engine_stats`` BEFORE
    ``attach_daily_equity``/``merge_canonical_stats`` run — the cell
    stats convention is "the engine's own stats", and moving the
    snapshot below the post-processors would silently feed routed cells
    canonical venue-annualised metrics that legacy cells never report.
    Source-order pin, like the other static guards in this file."""
    import runner.job as job_module

    source = Path(job_module.__file__).read_text()
    snapshot = source.index("engine_stats = dict(result.stats")
    attach = source.index("attach_daily_equity(", snapshot)
    merge = source.index("merge_canonical_stats(", snapshot)
    assert snapshot < attach < merge


def test_no_engine_source_writes_equity_frequency_marker():
    """``_run_backtest_in_process_body`` skips ``attach_daily_equity`` when
    ``meta.data["equity_frequency"]`` is already present; only
    ``runner.daily_equity`` may write that key. An engine writing it
    would silently suppress the attach on legacy cells too. The scan
    covers ALL of ``runner/`` — not just the engine packages — so a new
    engine or converter anywhere under it is caught; the two known
    non-engine files are the writer and the cell-path reader."""
    import runner

    runner_root = Path(runner.__file__).parent
    offenders = {
        path.relative_to(runner_root).as_posix()
        for path in runner_root.rglob("*.py")
        if "equity_frequency" in path.read_text()
    }
    assert offenders == {"daily_equity.py", "backtest_grid.py"}


def test_routed_cell_strips_venue_inputs_from_execution_context(
    store, tmp_path, monkeypatch
):
    """``meta.data.execution_context`` on a routed artifact must not carry
    ``data_dir``/``data_source`` — the venue inputs
    ``stats._result_venue_context`` reads — because the legacy cell
    artifact never wrote them and ``merge_canonical_stats`` would
    annualise under the manifest asset class. The remaining provenance
    keys stay."""
    import runner.backtest_grid as bg

    data_root, _sha = store
    monkeypatch.setattr(bg, "ensure_backtest_data", lambda **kwargs: {})

    strategy_path = str(rjob.resolve_strategy_path("example_sma"))
    request = bg.CellRequest(
        strategy=strategy_path,
        symbol="PARITY",
        timeframe="1h",
        start="2024-01-01",
        end="2024-06-30",
        engine="native",
        capital=100_000.0,
        risk_pct=0.01,
        params={"fees": "zero"},
        output_dir=tmp_path / "cells",
        data_dir=str(data_root),
        save_sqlite=False,
    )
    record = bg.run_one_backtest_in_process(request)
    assert record["status"] == "ok", record.get("error")
    # A cleanly pinned routed cell carries no degradation marker —
    # ``pin_fallback`` means "pin attempted and failed".
    assert "pin_fallback" not in record

    payload = json.loads(Path(record["output"]).read_text())
    execution_context = payload["meta"]["data"]["execution_context"]
    assert isinstance(execution_context, dict)
    from runner.stats import VENUE_CONTEXT_KEYS

    for key in VENUE_CONTEXT_KEYS:
        assert key not in execution_context, key
    assert execution_context.get("symbols")
    # The TOP-LEVEL venue fallbacks must be absent too:
    # ``_result_venue_context``/``book_asset_class`` read
    # ``meta.data["asset_class"]``/``["data_dir"]`` when
    # ``execution_context`` lacks them, so a routed artifact carrying
    # one the legacy artifact never wrote would flip the annualisation
    # convention. (``source``/``timeframes``/``symbols`` exist on BOTH
    # paths identically — the engine writes them — so they are pinned
    # by the routed-vs-legacy artifact-parity differential instead.)
    for key in ("asset_class", "data_dir"):
        assert key not in payload["meta"]["data"], key


def test_backtest_grid_cell_falls_back_for_non_native_engine(
    store, tmp_path, monkeypatch
):
    """A cell the spec cannot express (non-native engine) never reaches
    ``run_job`` — the legacy engine path still owns it."""
    import runner.backtest_grid as bg

    data_root, _sha = store
    monkeypatch.setattr(bg, "ensure_backtest_data", lambda **kwargs: {})

    def _no_run_job(*args, **kwargs):  # pragma: no cover - must not be called
        raise AssertionError("run_job must not run for a non-native engine")

    monkeypatch.setattr(bg, "run_job", _no_run_job)

    class FakeEngine:
        name = "fake_engine"
        # #318: a non-native adapter must declare its own fill default —
        # without this the builder refuses the ``signal_exit_fill=None``
        # request before the legacy path can hand the cell to the engine.
        default_signal_exit_fill = "next_open"

        def validate_config(self, config):
            return []

        def run(self, config, strategy):
            raise RuntimeError("fake engine marker")

    monkeypatch.setattr(bg, "get_engine", lambda engine: FakeEngine())

    strategy_path = str(rjob.resolve_strategy_path("example_sma"))
    request = bg.CellRequest(
        strategy=strategy_path,
        symbol="PARITY",
        timeframe="1h",
        start="2024-01-01",
        end="2024-06-30",
        engine="fake_engine",
        capital=100_000.0,
        risk_pct=0.01,
        params={"fees": "zero"},
        output_dir=tmp_path / "cells",
        data_dir=str(data_root),
        save_sqlite=False,
    )
    record = bg.run_one_backtest_in_process(request)

    assert record["status"] == "failed"
    assert "fake engine marker" in record["error"]
    # ``cell_job_spec`` returned None — the cell was never pin-eligible,
    # so it carries no pin-degradation marker, but its failed row keeps
    # ``spec_inexpressible`` like grid_tester/backtest_matrix error rows.
    assert "pin_fallback" not in record
    assert record.get("spec_inexpressible") is True


def test_backtest_grid_cell_marks_spec_inexpressible(
    store, tmp_path, monkeypatch
):
    """A cell the spec cannot express runs the legacy path AND carries
    the ``spec_inexpressible`` provenance flag — the grid summary counts
    it, so an unpinned grid is visible, not just survivable."""
    import runner.backtest_grid as bg

    data_root, _sha = store
    monkeypatch.setattr(bg, "ensure_backtest_data", lambda **kwargs: {})
    monkeypatch.setattr(bg, "probe_cell_job_spec", lambda **kw: (None, "test_forced"))

    strategy_path = str(rjob.resolve_strategy_path("example_sma"))
    request = bg.CellRequest(
        strategy=strategy_path,
        symbol="PARITY",
        timeframe="1h",
        start="2024-01-01",
        end="2024-06-30",
        engine="native",
        capital=100_000.0,
        risk_pct=0.01,
        params={"fees": "zero"},
        output_dir=tmp_path / "cells",
        data_dir=str(data_root),
        save_sqlite=False,
    )
    record = bg.run_one_backtest_in_process(request)

    assert record["status"] == "ok", record.get("error")
    assert record["spec_inexpressible"] is True
    assert record["spec_inexpressible_reason"] == "test_forced"
    assert "pin_fallback" not in record
    # The artifact carries the same stamp so a later ``--resume`` can
    # rebuild the row marker instead of reporting the cell as pinned —
    # and the reason next to it, so a store fault stays distinguishable
    # from a designed legacy engine after the fact.
    from shared.models import BacktestResult

    artifact = BacktestResult.load(Path(record["output"]))
    assert artifact.meta.data["spec_inexpressible"] is True
    assert artifact.meta.data["spec_inexpressible_reason"] == "test_forced"


def test_routed_and_legacy_cells_build_identical_engine_run_requests(
    store, tmp_path, monkeypatch
):
    """Knob-for-knob parity guard: ``cell_job_spec`` re-spells every engine
    knob a ``CellRequest`` carries into ``JobSpec`` fields. If a knob is
    added to the legacy cell path without a ``JobSpec`` counterpart, the
    routed ``EngineRunRequest`` ``run_job`` builds diverges from the
    legacy one and this test fails — the spec cannot silently ignore a
    sizing/fill knob. ``data_source`` is excluded: it is pin provenance
    the cell strips before stats, not an engine knob."""
    import runner.backtest_grid as bg

    data_root, _sha = store
    monkeypatch.setattr(bg, "ensure_backtest_data", lambda **kwargs: {})

    legacy_requests, routed_requests = _capture_engine_run_requests(
        monkeypatch, bg
    )
    real_cell_job_spec = bg.probe_cell_job_spec

    strategy_path = str(rjob.resolve_strategy_path("example_sma"))

    def _request(output_dir: Path) -> bg.CellRequest:
        return bg.CellRequest(
            strategy=strategy_path,
            symbol="PARITY",
            timeframe="1h",
            start="2024-01-01",
            end="2024-06-30",
            engine="native",
            capital=100_000.0,
            risk_pct=0.01,
            max_position_exposure_pct=0.4,
            max_leverage=3.0,
            params={"fees": "zero"},
            output_dir=output_dir,
            data_dir=str(data_root),
            save_sqlite=False,
        )

    monkeypatch.setattr(bg, "probe_cell_job_spec", lambda **kw: (None, "test_forced"))
    legacy_record = bg.run_one_backtest_in_process(_request(tmp_path / "legacy"))
    assert legacy_record["status"] == "ok", legacy_record.get("error")

    monkeypatch.setattr(bg, "probe_cell_job_spec", real_cell_job_spec)
    routed_record = bg.run_one_backtest_in_process(_request(tmp_path / "routed"))
    assert routed_record["status"] == "ok", routed_record.get("error")

    assert len(legacy_requests) == len(routed_requests) == 1
    _assert_engine_run_requests_match(legacy_requests[0], routed_requests[0])

    # The routed artifact's ``execution_context`` survives only as the
    # allowlisted non-venue subset — a future venue input is dropped by
    # construction, not by ``VENUE_CONTEXT_KEYS`` staying complete.
    from runner.stats import (
        EXECUTION_CONTEXT_CELL_KEPT_KEYS,
        VENUE_CONTEXT_KEYS,
    )
    from shared.models import BacktestResult

    routed_artifact = BacktestResult.load(Path(routed_record["output"]))
    exec_ctx = routed_artifact.meta.data["execution_context"]
    assert set(exec_ctx) <= set(EXECUTION_CONTEXT_CELL_KEPT_KEYS)
    assert not (set(exec_ctx) & VENUE_CONTEXT_KEYS)


def test_run_job_refuses_spec_pinned_against_a_different_data_root(
    store, tmp_path
):
    """Pin-root and run-root are one contract: a spec pinned against
    store A must not run against store B — that would publish "ok"
    results on data the manifest pin never proved. The refusal is a
    ``JobSpecError`` (loud cell failure), NOT ``ManifestMismatchError``
    (which grid cells degrade to the unpinned legacy path on)."""
    data_root, _sha = store
    spec = cell_job_spec(**_cell_kwargs(data_root))
    assert spec is not None
    other_root = tmp_path / "other-store"
    other_root.mkdir()

    with pytest.raises(rjob.JobSpecError, match=r"spec\.data\.root"):
        rjob.run_job(spec, tmp_path / "out", data_dir=other_root)


def test_run_cell_job_forwards_data_root_to_run_job(monkeypatch):
    """``run_cell_job`` shares ``cell_job_spec``'s ``data_root`` name so a
    caller cannot pin store A and silently run store B: whatever root the
    spec was built against must be the root ``run_job`` resolves."""
    captured: dict = {}
    sentinel = object()

    def fake_run_job(spec, out_dir, **kwargs):
        captured.update(kwargs)
        return sentinel

    monkeypatch.setattr(job_grid, "run_job", fake_run_job)
    spec = rjob.JobSpec.model_validate(
        {
            "version": 1,
            "strategy": "demo",
            "engine": "platform",
            "params": {},
            "symbols": ["AAPL"],
            "timeframes": ["1d"],
            "range": {"from": "2024-01-01", "to": "2024-01-05"},
            "data": {"source": "yfinance", "manifest_sha": "0" * 64},
            "fills": "bid_ask",
        }
    )

    assert (
        run_cell_job(
            spec, data_root="/tmp/store-x", strategies_root="/tmp/strat"
        )
        is sentinel
    )
    assert captured["data_dir"] == "/tmp/store-x"
    assert captured["strategies_dir"] == "/tmp/strat"


# ─── run_job pin defenses (mutation survivors closed) ────────────────────────


def test_run_cell_job_requires_an_explicit_data_root(monkeypatch):
    """``data_root`` is a REQUIRED keyword, not a defaulted convenience:
    a caller that pinned store A must name the root it runs. Omitting it
    fails at the call (``TypeError``) or at the pin (``JobSpecError``) —
    never a silent run against the default store, whose manifest the
    spec's pin never proved."""
    monkeypatch.setattr(job_grid, "run_job", lambda *a, **k: None)
    spec = rjob.JobSpec.model_validate(
        {
            "version": 1,
            "strategy": "demo",
            "engine": "platform",
            "params": {},
            "symbols": ["AAPL"],
            "timeframes": ["1d"],
            "range": {"from": "2024-01-01", "to": "2024-01-05"},
            "data": {"source": "yfinance", "manifest_sha": "0" * 64},
            "fills": "bid_ask",
        }
    )
    with pytest.raises((TypeError, rjob.JobSpecError)):
        run_cell_job(spec)


def test_run_job_fails_closed_on_store_fault_during_content_pin(
    store, tmp_path, monkeypatch
):
    """A store fault while fingerprinting the dataset files fails the run
    (``JobSpecError``) — silently skipping the fingerprint would disable
    the post-run drift re-verify, which is how a faulty store publishes
    results the content pin never proved."""
    data_root, _sha = store
    spec = cell_job_spec(**_cell_kwargs(data_root))
    assert spec is not None
    real_find = ohlcv_store.find_dataset
    calls = 0

    def _fault_after_base(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise OSError("store fault mid-fingerprint")
        return real_find(*args, **kwargs)

    monkeypatch.setattr(rjob.ohlcv_store, "find_dataset", _fault_after_base)
    with pytest.raises(rjob.JobSpecError, match="cannot resolve OHLCV dataset"):
        rjob.run_job(spec, tmp_path / "out", data_dir=data_root)


def test_run_job_refuses_intrabar_frame_under_a_foreign_source(tmp_path):
    """The content pin covers the intrabar frame too: when the intrabar
    dataset resolves (unfiltered, as the engine will read it) to a source
    other than the pinned one, the engine may load files the pin never
    fingerprinted — refuse (``ManifestMismatchError``) instead of leaving
    that frame unverified."""
    ohlcv_store.write_frame(
        tmp_path, "testsrc", "PARITY", "1h", _two_sided_frame(900),
        asset_class="equities",
    )
    # The intrabar copy lives under a foreign source but carries the pinned
    # source's name as its asset class, so ``find_dataset``'s source filter
    # fuzzy-matches it (source OR asset class OR region) and hands back an
    # entry whose files the pinned manifest never covered.
    ohlcv_store.write_frame(
        tmp_path, "othersrc", "PARITY", "15m", _two_sided_frame(900),
        asset_class="testsrc",
    )
    spec = rjob.JobSpec.model_validate(
        {
            "version": 1,
            "strategy": "example_sma",
            "engine": "platform",
            "params": {},
            "symbols": ["PARITY"],
            "timeframes": ["1h"],
            "range": {"from": "2024-01-01", "to": "2024-03-31"},
            "modeling_resolution": "15m",
            "data": {
                "source": "testsrc",
                "manifest_sha": rjob.manifest_sha256(tmp_path, "testsrc"),
                "root": str(tmp_path),
            },
            "fills": "bid_ask",
        }
    )
    with pytest.raises(rjob.ManifestMismatchError, match="not pinned source"):
        rjob.run_job(spec, tmp_path / "out", data_dir=tmp_path)


def test_run_job_refuses_base_frame_under_a_foreign_source(tmp_path):
    """The base-timeframe foreign-source refusal in ``run_job`` raises
    ``ManifestMismatchError`` — a PIN failure grid cells degrade to the
    legacy path on — not ``JobSpecError`` (a hard cell failure). The
    intrabar variant is pinned separately; this is the base-timeframe
    sibling (mutation survivor: flipping this raise to ``JobSpecError``
    survived)."""
    # A real ``testsrc`` dataset for another symbol so the pinned
    # manifest resolves, and the PARITY/1h copy under a foreign source
    # whose asset class fuzzy-matches the pinned source name — the same
    # trick as the intrabar test above.
    ohlcv_store.write_frame(
        tmp_path, "testsrc", "OTHER", "1h", _two_sided_frame(900),
        asset_class="equities",
    )
    ohlcv_store.write_frame(
        tmp_path, "othersrc", "PARITY", "1h", _two_sided_frame(900),
        asset_class="testsrc",
    )
    spec = rjob.JobSpec.model_validate(
        {
            "version": 1,
            "strategy": "example_sma",
            "engine": "platform",
            "params": {},
            "symbols": ["PARITY"],
            "timeframes": ["1h"],
            "range": {"from": "2024-01-01", "to": "2024-03-31"},
            "data": {
                "source": "testsrc",
                "manifest_sha": rjob.manifest_sha256(tmp_path, "testsrc"),
                "root": str(tmp_path),
            },
            "fills": "bid_ask",
        }
    )
    with pytest.raises(
        rjob.ManifestMismatchError, match="not pinned source data"
    ):
        rjob.run_job(spec, tmp_path / "out", data_dir=tmp_path)


def test_run_job_refuses_single_price_frame_under_fills_bid_ask(
    single_price_store,
):
    """``fills: bid_ask`` is enforced INSIDE ``run_job``, not only by the
    ``cell_job_spec`` probe: a direct ``run_job`` caller must still be
    refused before engine work — a bid_ask-labelled result published on
    single-price fills is the exact defect this guard exists for."""
    root = single_price_store
    spec = rjob.JobSpec.model_validate(
        {
            "version": 1,
            "strategy": "example_sma",
            "engine": "platform",
            "params": {},
            "symbols": ["PARITY"],
            "timeframes": ["1h"],
            "range": {"from": "2024-01-01", "to": "2024-03-31"},
            "data": {
                "source": "testsrc",
                "manifest_sha": rjob.manifest_sha256(root, "testsrc"),
                "root": str(root),
            },
            "fills": "bid_ask",
        }
    )
    with pytest.raises(rjob.ManifestMismatchError, match="two-sided frame"):
        rjob.run_job(spec, root / "out", data_dir=root)


def test_run_job_fails_when_dataset_rewrites_mid_run(
    store, tmp_path, monkeypatch
):
    """The post-run re-verify catches an in-place rewrite the manifest pin
    cannot see (a sibling cell's re-compaction keeps the manifest
    declaration identical while changing the file): fail loudly instead of
    persisting trades computed on data that changed under the engine."""
    data_root, _sha = store
    spec = cell_job_spec(**_cell_kwargs(data_root))
    assert spec is not None
    real_read = ohlcv_store.read_frame
    rewritten = False

    def _rewrite_once(entry, **kwargs):
        nonlocal rewritten
        if not rewritten:
            rewritten = True
            for path in list(entry.segments) or [entry.path]:
                path.write_bytes(path.read_bytes())
        return real_read(entry, **kwargs)

    monkeypatch.setattr(rjob.ohlcv_store, "read_frame", _rewrite_once)
    with pytest.raises(
        rjob.ManifestMismatchError, match="content changed during the run"
    ):
        rjob.run_job(spec, tmp_path / "out", data_dir=data_root)


def test_dataset_content_pin_fingerprints_the_read_files(store):
    """The content pin must actually fingerprint the files the engine
    reads — a pin that silently returns nothing makes the before/after
    compare vacuous (``{} == {}``) and re-opens the in-place-rewrite hole
    the re-verify exists for."""
    data_root, _sha = store
    pin = rjob._dataset_content_pin(
        data_root, "PARITY", "1h", "testsrc"
    )
    assert pin, "content pin came back empty for a stored dataset"
    for path, stat_pair in pin.items():
        assert path.startswith(str(data_root))
        # ``(mtime_ns, size)`` per segment; ``None`` only for unstattable
        # files, which never happens for a just-written store.
        assert stat_pair is not None
        mtime_ns, size = stat_pair
        assert mtime_ns > 0 and size > 0


def test_matrix_grid_warns_on_spec_inexpressible_cells(
    monkeypatch, tmp_path, caplog
):
    """``backtest_matrix`` logs the inexpressible-cell count at WARNING —
    the same loud-degradation contract ``grid_tester`` pins. A silent count
    would let a whole quick grid drift onto the unpinned legacy path
    unnoticed."""
    import logging

    import runner.backtest_matrix as matrix_module

    _write_data_dir_store("JGRIDMXW")

    class FakeEngine:
        name = "native"
        # #318: the fill default is adapter-declared; the double models the
        # native engine, which declares ``next_open``.
        default_signal_exit_fill = "next_open"

        def __init__(self):
            self.calls = 0

        def run(self, config, strategy_path, progress_callback=None):
            self.calls += 1
            return SimpleNamespace(stats={"total_trades": 0}, trades=[])

    engine = FakeEngine()
    monkeypatch.setattr(matrix_module, "probe_cell_job_spec", lambda **kw: (None, "test_forced"))
    monkeypatch.setattr(matrix_module, "get_engine", lambda name: engine)
    monkeypatch.setattr(
        matrix_module, "GRID_RESULTS_DIR", tmp_path / "grid_results"
    )
    monkeypatch.setattr(matrix_module, "save_grid_result", lambda **kw: None)

    with caplog.at_level(logging.INFO, logger="runner.matrix"):
        result = matrix_module.run_strategy_grid(
            strategy_slug="example_sma",
            symbols=["JGRIDMXW"],
            timeframes=["1h"],
            start="2024-01-01",
            end="2024-03-31",
            engine_name="native",
        )

    assert engine.calls == 1
    cell = result["results"]["JGRIDMXW"]["1h"]
    assert cell["spec_inexpressible"] is True
    assert any(
        "spec-inexpressible" in record.getMessage()
        and record.levelno == logging.WARNING
        for record in caplog.records
    )


# ─── Persisted artifact parity: legacy vs job path ────────────────────────────

#: ``meta.data`` keys ``runner.job._annotate_result``/``_record_price_basis``
#: add on top of what the grid cell's direct engine path ever wrote. They are
#: provenance, not market data — every OTHER meta.data key must match the
#: legacy artifact key-for-key.
_JOB_PROVENANCE_META_KEYS = frozenset(
    {
        "pnl_basis",
        "risk_config",
        "execution_context",
        "job_spec",
        "universe_provenance",
    }
)


def _cell_sqlite_snapshot(run_id: str):
    """(BacktestRecord dump, TradeRecord dumps, EquityPoint dumps) for a cell."""
    from sqlmodel import select

    from shared.db.core import get_session
    from shared.db.models import BacktestRecord, EquityPoint, TradeRecord

    with get_session() as session:
        record = session.get(BacktestRecord, run_id)
        assert record is not None
        trades = session.exec(
            select(TradeRecord).where(TradeRecord.backtest_id == run_id)
        ).all()
        equity = session.exec(
            select(EquityPoint).where(EquityPoint.backtest_id == run_id)
        ).all()
    record_dump = record.model_dump()
    # created_at is the wall-clock stamp of each run; data carries the job
    # provenance block compared separately below.
    record_dump.pop("created_at")
    record_data = record_dump.pop("data")
    trade_dumps = [
        {k: v for k, v in t.model_dump().items() if k != "id"} for t in trades
    ]
    equity_dumps = [
        {k: v for k, v in e.model_dump().items() if k != "id"} for e in equity
    ]
    return record_dump, record_data, trade_dumps, equity_dumps


@pytest.mark.parametrize(
    "asset_class,symbol",
    [
        ("equities", "PARITY"),
        # The manifest's asset_class disagrees with what the symbol-shape
        # heuristics guess for "PARITY" (non-crypto shape -> 252). The
        # legacy cell path never sees the manifest class, so a routed cell
        # must persist the SAME annualisation — not the manifest's 365.
        ("crypto", "PARITY"),
    ],
)
def test_backtest_grid_cell_artifact_and_sqlite_match_legacy(
    asset_class, symbol, tmp_path, monkeypatch, isolated_db
):
    """The SAME grid cell run through the legacy engine path and through
    ``run_job`` must persist the same ``{run_id}.trades.json`` payload and
    the same SQLite rows — the job path may only ADD provenance.

    Legacy is forced by making ``cell_job_spec`` return ``None``; both runs
    share ``build_run_id``, so they write the same artifact name (different
    output dirs) and the same ``backtests.id`` row (snapshot between runs).
    """
    import runner.backtest_grid as bg

    data_root = tmp_path / "store"
    ohlcv_store.write_frame(
        data_root, "testsrc", symbol, "1h", _two_sided_frame(),
        asset_class=asset_class,
    )
    strategy_path = str(rjob.resolve_strategy_path("example_sma"))
    monkeypatch.setattr(bg, "ensure_backtest_data", lambda **kwargs: {})

    def _run_cell(output_dir: Path) -> dict:
        request = bg.CellRequest(
            strategy=strategy_path,
            symbol=symbol,
            timeframe="1h",
            start="2024-01-01",
            end="2024-06-30",
            engine="native",
            capital=100_000.0,
            risk_pct=0.01,
            params={"fees": "zero"},
            output_dir=output_dir,
            data_dir=str(data_root),
            save_sqlite=True,
        )
        return bg.run_one_backtest_in_process(request)

    run_id = bg.build_run_id(strategy_path, symbol, "1h")
    real_cell_job_spec = bg.probe_cell_job_spec

    # ── Legacy path ────────────────────────────────────────────────────
    monkeypatch.setattr(bg, "probe_cell_job_spec", lambda **kwargs: (None, "test_forced"))
    legacy_record = _run_cell(tmp_path / "legacy")
    assert legacy_record["status"] == "ok", legacy_record.get("error")
    legacy_payload = json.loads(Path(legacy_record["output"]).read_text())
    legacy_sqlite = _cell_sqlite_snapshot(run_id)

    # ── Job path ───────────────────────────────────────────────────────
    # Re-set the real adapter (NOT monkeypatch.undo(): that would also
    # revert the isolated_db engine swap this test depends on).
    monkeypatch.setattr(bg, "probe_cell_job_spec", real_cell_job_spec)
    job_record = _run_cell(tmp_path / "job")
    assert job_record["status"] == "ok", job_record.get("error")
    job_payload = json.loads(Path(job_record["output"]).read_text())
    job_sqlite = _cell_sqlite_snapshot(run_id)

    # trades.json: trades, equity curve and every meta field except the
    # run timestamp and the provenance block are identical.
    assert legacy_payload["trades"] == job_payload["trades"]
    assert legacy_payload.get("equity_curve") == job_payload.get("equity_curve")
    # Venue resolution must see the SAME inputs on both artifacts — the
    # routed artifact's provenance block may carry venue keys, but the
    # stripped ``execution_context`` plus identical ``meta.data``
    # fallbacks must resolve identically (annualisation parity).
    from runner.stats import _result_venue_context
    from shared.models import BacktestResult

    assert _result_venue_context(
        BacktestResult.load(legacy_record["output"])
    ) == _result_venue_context(BacktestResult.load(job_record["output"]))
    # The top-level venue FALLBACKS ``_result_venue_context``/
    # ``book_asset_class`` read (``asset_class``/``source``/``data_dir``)
    # must also match — the ``execution_context`` strip does not touch
    # them, so a routed artifact carrying one the legacy artifact lacks
    # would silently switch the annualisation convention.
    for key in ("asset_class", "source", "data_dir"):
        assert (
            job_payload["meta"]["data"].get(key)
            == legacy_payload["meta"]["data"].get(key)
        ), key
    legacy_meta = dict(legacy_payload["meta"])
    job_meta = dict(job_payload["meta"])
    legacy_meta.pop("created_at")
    job_meta.pop("created_at")
    legacy_data = legacy_meta.pop("data")
    job_data = job_meta.pop("data")
    # Routing-provenance stamps are cell-runner metadata, not market data:
    # the forced-legacy run is spec-inexpressible by construction while
    # the routed run is pinned, so the markers — and the inexpressibility
    # reason recorded next to them — legitimately differ.
    for marker in (
        "pin_fallback",
        "spec_inexpressible",
        "spec_inexpressible_reason",
        "subprocess_unpinned",
        "reused_unpinned",
    ):
        legacy_data.pop(marker, None)
        job_data.pop(marker, None)
    assert legacy_meta == job_meta
    for key, value in legacy_data.items():
        assert job_data.get(key) == value, key
    assert set(job_data) - set(legacy_data) <= _JOB_PROVENANCE_META_KEYS

    # stats: the job path may only ADD the realized price_basis record.
    for key, value in legacy_payload.get("stats", {}).items():
        assert job_payload["stats"].get(key) == value, key
    assert set(job_payload.get("stats", {})) - set(
        legacy_payload.get("stats", {})
    ) <= {"price_basis"}

    # SQLite: trade rows and equity points are identical field-by-field;
    # the backtests row matches on every column but created_at/data, whose
    # shared keys are compared like the artifact's meta.data.
    (
        legacy_row,
        legacy_row_data,
        legacy_trades,
        legacy_equity,
    ) = legacy_sqlite
    (
        job_row,
        job_row_data,
        job_trades,
        job_equity,
    ) = job_sqlite
    assert legacy_trades == job_trades
    assert legacy_equity == job_equity
    for marker in (
        "pin_fallback",
        "spec_inexpressible",
        "spec_inexpressible_reason",
        "subprocess_unpinned",
        "reused_unpinned",
    ):
        legacy_row_data.pop(marker, None)
        job_row_data.pop(marker, None)
    for key, value in legacy_row_data.items():
        assert job_row_data.get(key) == value, key
    assert set(job_row_data) - set(legacy_row_data) <= (
        _JOB_PROVENANCE_META_KEYS | {"_backtest_config"}
    )
    legacy_stats_col = dict(legacy_row.pop("stats"))
    job_stats_col = dict(job_row.pop("stats"))
    for key, value in legacy_stats_col.items():
        assert job_stats_col.get(key) == value, key
    assert set(job_stats_col) - set(legacy_stats_col) <= {"price_basis"}
    assert legacy_row == job_row


# ─── backtest_matrix.run_strategy_grid routing ────────────────────────────────


def test_matrix_run_strategy_grid_routes_expressible_cell_through_run_job(
    monkeypatch, tmp_path
):
    """``backtest_matrix.run_strategy_grid`` (the multi-strategy wrapper's
    legacy quick grid) must express an eligible cell as a spec and run it
    through ``run_cell_job`` — the routing guard the mutation run flagged
    as untested."""
    import runner.backtest_matrix as matrix_module

    _write_data_dir_store()
    calls: list[rjob.JobSpec] = []
    real_run_cell_job = job_grid.run_cell_job

    def _spy(spec, **kwargs):
        calls.append(spec)
        return real_run_cell_job(spec, **kwargs)

    monkeypatch.setattr(matrix_module, "run_cell_job", _spy)
    monkeypatch.setattr(
        matrix_module, "GRID_RESULTS_DIR", tmp_path / "grid_results"
    )
    monkeypatch.setattr(matrix_module, "save_grid_result", lambda **kw: None)

    result = matrix_module.run_strategy_grid(
        strategy_slug="example_sma",
        symbols=["JGRID"],
        timeframes=["1h"],
        start="2024-01-01",
        end="2024-03-31",
        engine_name="native",
    )

    assert len(calls) == 1
    assert calls[0].strategy == "example_sma"
    assert calls[0].data.source == "jobgrid_src"
    # No fee declaration reaches the spec (the matrix signature has no
    # params), so the engine refuses the cell — the same all-error outcome
    # the legacy direct path produced.
    cell = result["results"]["JGRID"]["1h"]
    assert cell["status"] == "error"


def test_matrix_run_strategy_grid_never_calls_run_cell_job_for_fake_engine(
    monkeypatch, tmp_path
):
    """A cell the spec cannot express (non-native engine) must keep the
    legacy engine path — ``run_cell_job`` is never invoked."""
    from types import SimpleNamespace

    import runner.backtest_matrix as matrix_module

    _write_data_dir_store("JGRID3")

    class FakeEngine:
        name = "fake_engine"
        # #318: a non-native adapter must declare its own fill default —
        # without this the builder refuses the ``signal_exit_fill=None``
        # request before the legacy path can hand the cell to the engine.
        default_signal_exit_fill = "next_open"

        def run(self, config, strategy_path, progress_callback=None):
            raise RuntimeError("fake engine marker")

    strategy_file = tmp_path / "strategies" / "example_sma.py"
    strategy_file.parent.mkdir(parents=True, exist_ok=True)
    strategy_file.write_text("STRATEGY_META = {'name': 'example_sma'}\n")

    monkeypatch.setattr(
        matrix_module,
        "find_strategy_entry",
        lambda slug: SimpleNamespace(slug=slug, file_path=strategy_file),
    )
    monkeypatch.setattr(matrix_module, "get_engine", lambda name: FakeEngine())
    monkeypatch.setattr(
        matrix_module, "GRID_RESULTS_DIR", tmp_path / "grid_results"
    )
    monkeypatch.setattr(matrix_module, "save_grid_result", lambda **kw: None)

    def _no_run_cell_job(*args, **kwargs):  # pragma: no cover - must not be called
        raise AssertionError("run_cell_job must not run for a non-native engine")

    monkeypatch.setattr(matrix_module, "run_cell_job", _no_run_cell_job)

    result = matrix_module.run_strategy_grid(
        strategy_slug="example_sma",
        symbols=["JGRID3"],
        timeframes=["1h"],
        start="2024-01-01",
        end="2024-03-31",
        engine_name="fake_engine",
    )

    cell = result["results"]["JGRID3"]["1h"]
    assert cell["status"] == "error"
    assert "fake engine marker" in cell["error"]


def test_content_drift_is_a_distinct_manifest_mismatch_and_logs_at_error(caplog):
    """A dataset rewritten mid-run must not look like a manifest race: the
    drift error stays catchable as ``ManifestMismatchError`` (every cell
    fallback still works) but its fallback logs at ERROR."""
    import logging

    from runner.job import DatasetContentDriftError, ManifestMismatchError
    from runner.job_grid import log_pin_fallback

    assert issubclass(DatasetContentDriftError, ManifestMismatchError)
    log = logging.getLogger("test.pin_fallback")
    with caplog.at_level(logging.WARNING, logger="test.pin_fallback"):
        log_pin_fallback(log, "Grid", "EURUSD", "1h", DatasetContentDriftError("x"))
        log_pin_fallback(log, "Grid", "EURUSD", "1h", ManifestMismatchError("y"))
    levels = [(record.levelno, "drifted" in record.getMessage()) for record in caplog.records]
    assert levels == [(logging.ERROR, True), (logging.WARNING, False)]


def test_content_pin_check_raises_the_drift_error():
    from runner.job import DatasetContentDriftError, verify_dataset_content_pin

    with pytest.raises(DatasetContentDriftError):
        verify_dataset_content_pin(
            {"/a.parquet": (1, 10)},
            {"/a.parquet": (2, 10)},
            symbol="EURUSD",
            source="src",
        )
