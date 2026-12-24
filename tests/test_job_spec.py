"""Tests for the backtest job spec and ``run_job`` entry point (#487)."""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import pytest
import yaml
from pydantic import ValidationError

import runner.engines.native_adapter as native_adapter
import runner.job as rjob
from runner.daily_equity import attach_daily_equity
from runner.engines.base import BacktestConfig, resolve_strategy_parameters
from runner.engines.contract import (
    LOSS_BREAKER_EXPAND_MULTI_SYMBOL_MESSAGE,
    LOSS_BREAKER_SINGLE_SYMBOL_MESSAGE,
)
from runner.engines.native_adapter import NativeAdapter
from runner.job import (
    JobSpec,
    JobSpecError,
    ManifestMismatchError,
    expand_jobs,
    load_spec,
    manifest_sha256,
    resolve_strategy_path,
    run_job,
    run_jobs,
    verify_manifest_pin,
)
from runner.run_request import EngineRunRequest, build_engine_run
from shared import ohlcv_store
from shared.models import BacktestResult, Trade, TradeExit
from tests.helpers import (
    deterministic_ohlcv_frame,
    two_sided_ohlcv_frame,
    write_ohlcv,
)


def _deterministic_ohlcv(periods: int = 1500) -> pd.DataFrame:
    """Oscillating closes -> repeated SMA crossovers (same shape as the
    engine-contract fixture, sized for an hourly job-spec run)."""
    return deterministic_ohlcv_frame(periods=periods)


def _deterministic_two_sided_ohlcv(periods: int = 1500) -> pd.DataFrame:
    """The same price path as ``_deterministic_ohlcv`` on the BID side, with
    ``ask_*`` quotes half a spread above — the Dukascopy-style two-sided
    layout ``fills: bid_ask`` requires."""
    return two_sided_ohlcv_frame(deterministic_ohlcv_frame(periods=periods))


@pytest.fixture
def store(tmp_path: Path) -> tuple[Path, str]:
    """A tiny synthetic TWO-SIDED OHLCV store under tmp_path.

    ``fills: bid_ask`` is enforced, so every spec that runs against this
    store must find usable ``ask_*`` columns — the single-price variant is
    the ``single_price_store`` fixture below.
    """
    ohlcv_store.write_frame(
        tmp_path,
        "testsrc",
        "PARITY",
        "1h",
        _deterministic_two_sided_ohlcv(),
        asset_class="equities",
    )
    return tmp_path, manifest_sha256(tmp_path, "testsrc")


@pytest.fixture
def single_price_store(tmp_path: Path) -> tuple[Path, str]:
    """A single-price OHLCV store: plain OHLC, no ``ask_*`` columns."""
    write_ohlcv(
        tmp_path,
        "PARITY",
        _deterministic_ohlcv(),
        timeframe="1h",
        source="testsrc",
        asset_class="equities",
    )
    return tmp_path, manifest_sha256(tmp_path, "testsrc")


def _spec_payload(sha: str, **overrides) -> dict:
    payload = {
        "version": 1,
        "strategy": "example_sma",
        "engine": "platform",
        "params": {"fast_length": 5, "slow_length": 20},
        "symbols": ["PARITY"],
        "timeframes": ["H1"],
        "range": {"from": "2024-01-01", "to": "2024-12-31"},
        "data": {"source": "testsrc", "manifest_sha": sha},
        "fills": "bid_ask",
        "fees": "zero",
        "slippage": "none",
        "risk_per_trade_pct": 0.01,
    }
    payload.update(overrides)
    return payload


def _spec(sha: str, **overrides) -> JobSpec:
    return JobSpec.model_validate(_spec_payload(sha, **overrides))


# ─── Spec validation ─────────────────────────────────────────────────────────


def test_valid_spec_normalizes_symbols_and_timeframes(store):
    _data_root, sha = store
    spec = _spec(
        sha,
        symbols=["parity"],
        timeframes=["M15", "h1", "H1"],
    )
    # File-token and alias spellings resolve to the execution vocabulary;
    # duplicates collapse.
    assert spec.symbols == ["PARITY"]
    assert spec.timeframes == ["15m", "1h"]
    assert spec.is_single_job is False
    assert spec.range.start.isoformat() == "2024-01-01"
    assert spec.range.end.isoformat() == "2024-12-31"


def test_single_job_spec_flag(store):
    _data_root, sha = store
    spec = _spec(sha)
    assert spec.is_single_job is True
    assert len(expand_jobs(spec)) == 1


def test_symbols_mode_together_keeps_symbol_list_in_one_job(store):
    """Portfolio-style strategies need one job over several symbols (#556)."""
    _data_root, sha = store
    spec = _spec(
        sha,
        symbols=["PARITY", "PARITY2"],
        symbols_mode="together",
    )

    assert spec.is_single_job is True
    jobs = expand_jobs(spec)
    assert len(jobs) == 1
    assert jobs[0].symbols == ["PARITY", "PARITY2"]
    assert jobs[0].timeframes == ["1h"]


def test_symbols_mode_expands_by_default(store):
    _data_root, sha = store
    spec = _spec(sha, symbols=["PARITY", "PARITY2"])

    assert spec.is_single_job is False
    assert [job.symbols for job in expand_jobs(spec)] == [["PARITY"], ["PARITY2"]]


def test_symbols_mode_expand_normalizes_to_none(store):
    """An explicit ``symbols_mode: expand`` is the same spec as omitting it:
    it normalizes to ``None`` and therefore stays out of the canonical job
    payload — otherwise writing the default out would move every job's
    output-dir digest, forking it from the spec that leaves the field out
    (#566)."""
    _data_root, sha = store
    explicit = _spec(sha, symbols=["PARITY", "PARITY2"], symbols_mode="expand")
    omitted = _spec(sha, symbols=["PARITY", "PARITY2"])

    assert explicit.symbols_mode is None
    # Same expansion: one single-symbol job per symbol.
    assert [job.symbols for job in expand_jobs(explicit)] == [["PARITY"], ["PARITY2"]]
    assert rjob._canonical_job_payload(expand_jobs(explicit)[0]) == (
        rjob._canonical_job_payload(expand_jobs(omitted)[0])
    )


@pytest.mark.parametrize("mode", ["basket", "expand,together", "single", "1"])
def test_symbols_mode_rejects_unknown_values(store, mode):
    """Only ``expand``/``together`` (and their case/whitespace spellings)
    are valid — an unrecognised mode must fail validation instead of being
    silently treated as ``together`` and running a basket job."""
    _data_root, sha = store
    with pytest.raises(ValidationError, match="symbols_mode must be"):
        _spec(sha, symbols=["PARITY", "PARITY2"], symbols_mode=mode)


@pytest.mark.parametrize(
    ("mode", "expected"),
    [("TOGETHER", "together"), (" Together ", "together"), ("EXPAND", None), ("Expand ", None)],
)
def test_symbols_mode_is_case_and_whitespace_insensitive(store, mode, expected):
    """The validator strips and lowercases before matching; the normalized
    value is what the rest of the spec (and the canonical payload) sees."""
    _data_root, sha = store
    spec = _spec(sha, symbols=["PARITY", "PARITY2"], symbols_mode=mode)
    assert spec.symbols_mode == expected


def test_symbols_mode_together_normalizes_symbol_order(store):
    """``together`` sorts the basket: [B, A] and [A, B] are the same job —
    the dedupe marker and output digest must not fork on list order (#556)."""
    _data_root, sha = store
    spec_ba = _spec(sha, symbols=["PARITY2", "PARITY"], symbols_mode="together")
    spec_ab = _spec(sha, symbols=["PARITY", "PARITY2"], symbols_mode="together")

    assert spec_ba.symbols == ["PARITY", "PARITY2"]
    assert spec_ab.symbols == ["PARITY", "PARITY2"]
    assert rjob._canonical_job_payload(expand_jobs(spec_ba)[0]) == (
        rjob._canonical_job_payload(expand_jobs(spec_ab)[0])
    )


@pytest.mark.parametrize(
    "cap",
    [
        {"fixed_risk_max_total_exposure": 0.5},
        {"fixed_risk_max_positions": 2},
    ],
)
def test_symbols_mode_together_multi_symbol_refuses_fixed_risk_caps(store, cap):
    """Each basket member gets its own engine and RiskEngine; the
    shared-equity replay re-scales quantities but never re-imposes an
    aggregate ceiling, so a multi-symbol ``together`` job would silently
    exceed the declared cap. Refuse until an account-level cap exists."""
    _data_root, sha = store
    with pytest.raises(ValidationError, match="fixed_risk"):
        _spec(
            sha,
            symbols=["PARITY", "PARITY2"],
            symbols_mode="together",
            **cap,
        )


def test_symbols_mode_together_single_symbol_allows_fixed_risk_caps(store):
    """One symbol means one engine: the cap is exact, not per-symbol."""
    _data_root, sha = store
    spec = _spec(
        sha,
        symbols=["PARITY"],
        symbols_mode="together",
        fixed_risk_max_total_exposure=0.5,
        fixed_risk_max_positions=2,
    )
    assert spec.fixed_risk_max_total_exposure == 0.5
    assert spec.fixed_risk_max_positions == 2


def test_expand_mode_multi_symbol_allows_fixed_risk_caps(store):
    """Expand mode runs one single-symbol job per spec job — the cap applies
    to the only engine in each job, so the combination stays legal."""
    _data_root, sha = store
    spec = _spec(
        sha,
        symbols=["PARITY", "PARITY2"],
        fixed_risk_max_positions=2,
    )
    assert len(expand_jobs(spec)) == 2


@pytest.mark.parametrize(
    "overrides",
    [
        {"version": 2},
        {"engine": "vectorbt"},
        {"fills": "mid"},
        {"timeframes": ["MN1"]},  # store-only monthly: not executable
        {"timeframes": ["bogus"]},
        {"symbols": []},
        {"symbols": ["BAD/SYMBOL"]},
        {"modeling_resolution": "bogus"},
        {"params": [1, 2]},
        {"params": "fast=5"},
        {"fees": "lots"},
        {"fees": {"bogus": 1.0}},
        {"fees": {}},
        {"fees": {"rate": -0.1}},
        {"fees": {"rate": True}},
        {"slippage": "none", "slippage_bps": 5.0},
        {"slippage": "auto", "slippage_bps": 5.0},
        {"slippage_bps": -1.0},
        # The engine refuses these at run time; the spec must refuse them
        # up front (#635 exposes the fields on the viewer request).
        {"slippage": "none", "slippage_default_bps": 5.0},
        {"slippage": "zero", "slippage_default_bps": 5.0},
        {"slippage": "bps", "slippage_bps": 5.0, "slippage_default_bps": 2.0},
        {"slippage_bps": 5.0, "slippage_default_bps": 2.0},
        {"slippage_default_bps": -1.0},
        # ``slippage: "bps"`` without ``slippage_bps`` has no bps to fix ---
        # the engine silently falls back to DEFAULT_SLIPPAGE_BPS instead.
        {"slippage": "bps"},
        {"signal_exit_fill": "market"},
        {"signal_exit_fill": "open"},  # removed lookahead mode (#153)
        {"rules": "refuse"},
        {"rules": {"unknown_rule": {}}},
        {"rules": {"broker_volume": {"mode": "bogus"}}},
        {"rules": {"broker_volume": {"min_volume": -1}}},
        {"rules": {"broker_volume": {"volume_step": 0}}},
        {"rules": {"broker_volume": {"extra_key": 1}}},
        {"unexpected_key": True},
    ],
)
def test_bad_specs_rejected(store, overrides):
    _data_root, sha = store
    payload = _spec_payload(sha, **overrides)
    # data.manifest_sha must stay a valid digest so each case fails on ITS
    # own field, not on an earlier validation error.
    with pytest.raises(ValidationError):
        JobSpec.model_validate(payload)


def test_loss_breaker_rule_on_a_multi_symbol_expand_spec_is_refused(store):
    # #603: expand mode splits the spec into one-symbol jobs, each running
    # the breaker on its standalone curve against the full capital. Combined
    # into a portfolio (``optimize_portfolio_job_specs``) those per-job
    # breakers under-trip the account, so the spec is refused and pointed at
    # ``symbols_mode: together``, which gets the account scope.
    _data_root, sha = store
    for mode in (None, "expand"):
        payload = _spec_payload(
            sha,
            symbols=["PARITY", "OTHER"],
            rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
        )
        if mode is not None:
            payload["symbols_mode"] = mode
        with pytest.raises(ValidationError) as error:
            JobSpec.model_validate(payload)
        assert LOSS_BREAKER_EXPAND_MULTI_SYMBOL_MESSAGE in str(error.value)


def test_expand_jobs_rechecks_the_expand_mode_loss_breaker_refusal(store):
    # ``model_copy`` skips validators: a spec built without them must still
    # not expand into per-symbol breakers.
    _data_root, sha = store
    spec = JobSpec.model_validate(
        _spec_payload(
            sha,
            symbols=["PARITY", "OTHER"],
            rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
            symbols_mode="together",
        )
    )
    unvalidated = spec.model_copy(update={"symbols_mode": None})
    with pytest.raises(ValueError, match="needs symbols_mode: together"):
        expand_jobs(unvalidated)


def test_loss_breaker_rule_on_a_together_spec_keeps_one_basket_job(store):
    # #608 x #603: a `together` job keeps the whole basket in ONE
    # multi-symbol job, so the rule must survive expansion unrefused and
    # reach `NativeAdapter`, which gates it on the account curve.
    _data_root, sha = store
    payload = _spec_payload(
        sha,
        symbols=["PARITY", "OTHER"],
        symbols_mode="together",
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
    )
    spec = JobSpec.model_validate(payload)
    jobs = expand_jobs(spec)
    assert len(jobs) == 1
    assert jobs[0].symbols == ["OTHER", "PARITY"]
    assert jobs[0].rules is not None
    assert jobs[0].rules.loss_breaker is not None


def test_disabled_loss_breaker_rule_on_a_multi_symbol_expand_spec_is_refused(store):
    # An `enabled: false` block still publishes per-symbol observations as
    # if each symbol were the account — the same shape, the same refusal.
    _data_root, sha = store
    payload = _spec_payload(
        sha,
        symbols=["PARITY", "OTHER"],
        rules={"loss_breaker": {"enabled": False}},
    )
    with pytest.raises(ValidationError, match="needs symbols_mode: together"):
        JobSpec.model_validate(payload)


def test_single_symbol_loss_breaker_spec_still_validates(store):
    # The refusal is scoped to multi-symbol specs: a single-symbol ruled
    # spec is the supported shape and must validate (and expand to one
    # job carrying the rule).
    _data_root, sha = store
    payload = _spec_payload(
        sha,
        symbols=["PARITY"],
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
    )
    spec = JobSpec.model_validate(payload)
    assert spec.rules is not None
    assert spec.rules.loss_breaker is not None
    assert len(expand_jobs(spec)) == 1
    assert expand_jobs(spec)[0].rules is not None
    assert expand_jobs(spec)[0].rules.loss_breaker is not None


def test_missing_required_fields_rejected(store):
    _data_root, sha = store
    payload = _spec_payload(sha)
    del payload["version"]
    with pytest.raises(ValidationError):
        JobSpec.model_validate(payload)
    payload = _spec_payload(sha)
    del payload["data"]
    with pytest.raises(ValidationError):
        JobSpec.model_validate(payload)


def test_range_order_validated(store):
    _data_root, sha = store
    payload = _spec_payload(
        sha, range={"from": "2024-12-31", "to": "2024-01-01"}
    )
    with pytest.raises(ValidationError, match="must not be after"):
        JobSpec.model_validate(payload)


def test_warmup_start_validated(store):
    _data_root, sha = store
    spec = _spec(sha, warmup_start="2023-12-01")
    assert spec.warmup_start == "2023-12-01"
    # Empty stays empty (feature off).
    assert _spec(sha).warmup_start == ""
    with pytest.raises(ValidationError, match="warmup_start"):
        _spec(sha, warmup_start="not-a-date")
    with pytest.raises(ValidationError, match="must not be after"):
        _spec(sha, warmup_start="2025-01-01")


def test_range_order_allows_single_day(store):
    """``from == to`` is a valid one-day range — only ``from > to`` is
    rejected. Kills the mutant that flipped the comparison to ``>=`` and
    refused every degenerate single-day window."""
    _data_root, sha = store
    spec = _spec(sha, range={"from": "2024-01-10", "to": "2024-01-10"})
    assert spec.range.start == spec.range.end


def test_manifest_sha_must_be_hex_digest(store):
    _data_root, _sha = store
    payload = _spec_payload("not-a-hash")
    with pytest.raises(ValidationError, match="manifest_sha"):
        JobSpec.model_validate(payload)


def test_fees_mapping_accepted(store):
    _data_root, sha = store
    spec = _spec(sha, fees={"rate": 0.0005, "flat_per_trade": 1.0})
    assert spec.fees == {"rate": 0.0005, "flat_per_trade": 1.0}


def test_load_spec_yaml_and_json(store, tmp_path):
    _data_root, sha = store
    yaml_path = tmp_path / "job.yaml"
    yaml_path.write_text(yaml.safe_dump(_spec_payload(sha)), encoding="utf-8")
    spec = load_spec(yaml_path)
    assert spec.strategy == "example_sma"

    json_path = tmp_path / "job.json"
    json_path.write_text(json.dumps(_spec_payload(sha)), encoding="utf-8")
    assert load_spec(json_path).data.source == "testsrc"


def test_load_spec_rejects_garbage(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("- just\n- a\n- list\n", encoding="utf-8")
    with pytest.raises(JobSpecError):
        load_spec(bad)
    bad.write_text("strategy: [unclosed\n", encoding="utf-8")
    with pytest.raises(JobSpecError):
        load_spec(bad)


def test_load_spec_routes_a_multi_symbol_loss_breaker_to_together(store, tmp_path):
    # The production path a caller actually takes — a YAML spec file
    # through ``load_spec``: expand mode is refused, ``together`` loads as
    # one basket job carrying the rule.
    _data_root, sha = store
    payload = _spec_payload(
        sha,
        symbols=["PARITY", "OTHER"],
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
    )
    spec_path = tmp_path / "multi_symbol_breaker.yaml"
    spec_path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    with pytest.raises(JobSpecError, match="needs symbols_mode: together"):
        load_spec(spec_path)
    payload["symbols_mode"] = "together"
    spec_path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    assert len(expand_jobs(load_spec(spec_path))) == 1


def test_only_a_bare_multi_symbol_engine_is_refused():
    # #603 lifted the spec/adapter refusals — the account scope now runs
    # on the shared-equity replay. The ONE remaining refusal is a bare
    # multi-symbol ``TradeEngine``: one engine cannot see the account
    # curve, so it must not pretend to. ``LOSS_BREAKER_SINGLE_SYMBOL_MESSAGE``
    # is that engine-level refusal's single wording.
    config = BacktestConfig(
        strategy_name="two_symbol_decline",
        symbols=["AAA", "BBB"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-03",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        parameters={"slippage": "none"},
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
    )
    # The adapter validates and would run it (its engines each get ONE
    # symbol); only a direct multi-symbol TradeEngine refuses — at
    # construction, where the resolver runs.
    adapter = NativeAdapter()
    assert adapter.validate_config(config) == []
    from runner.engine_pkg.trading_engine import TradeEngine

    with pytest.raises(ValueError) as engine_error:
        TradeEngine(config, symbol="AAA")
    assert str(engine_error.value) == LOSS_BREAKER_SINGLE_SYMBOL_MESSAGE


def test_loss_breaker_single_symbol_message_exact_text():
    # Mutation survivor #26: the test above only checks that the raised
    # message equals the constant. This test pins the EXACT literal text
    # so that any drift between the constant and the docs is caught.
    expected = (
        "rules.loss_breaker requires a single-symbol TradeEngine: the engine "
        "measures the breaker on its own equity curve against the full "
        "initial_capital, which under-trips on a portfolio — run through "
        "NativeAdapter, which evaluates the account scope on the "
        "shared-equity replay (#603)"
    )
    assert LOSS_BREAKER_SINGLE_SYMBOL_MESSAGE == expected


# ─── Expansion ───────────────────────────────────────────────────────────────


def test_expand_jobs_matrix_order_and_single_fields(store):
    _data_root, sha = store
    spec = _spec(
        sha,
        symbols=["AAA", "BBB"],
        timeframes=["M15", "H1"],
        params=[{"p": 1}, {"p": 2}],
    )
    jobs = expand_jobs(spec)
    assert len(jobs) == 8
    # params outermost, then symbol, then timeframe
    assert [(j.params, j.symbols[0], j.timeframes[0]) for j in jobs[:4]] == [
        ({"p": 1}, "AAA", "15m"),
        ({"p": 1}, "AAA", "1h"),
        ({"p": 1}, "BBB", "15m"),
        ({"p": 1}, "BBB", "1h"),
    ]
    assert jobs[4].params == {"p": 2}
    for job in jobs:
        assert len(job.symbols) == 1
        assert len(job.timeframes) == 1
        assert isinstance(job.params, dict)


def test_expand_jobs_dedupes_identical_combinations(store):
    _data_root, sha = store
    spec = _spec(
        sha,
        symbols=["AAA", "aaa"],
        timeframes=["H1", "1h"],
        params=[{"p": 1}, {"p": 1}],
    )
    jobs = expand_jobs(spec)
    assert len(jobs) == 1
    assert jobs[0].symbols == ["AAA"]
    assert jobs[0].timeframes == ["1h"]


def test_run_job_rejects_multi_job_spec(store, tmp_path):
    _data_root, sha = store
    spec = _spec(sha, symbols=["AAA", "BBB"])
    with pytest.raises(JobSpecError, match="exactly one job"):
        run_job(spec, tmp_path / "out", data_dir=_data_root)
    assert not (tmp_path / "out").exists()


# ─── Manifest pinning ────────────────────────────────────────────────────────


def test_manifest_sha256_and_verify(store):
    data_root, sha = store
    manifest = ohlcv_store.manifest_path(data_root, "testsrc")
    assert sha == hashlib.sha256(manifest.read_bytes()).hexdigest()
    verify_manifest_pin(data_root, "testsrc", sha)  # no raise


def test_manifest_mismatch_fails_loudly(store):
    data_root, _sha = store
    # Rewrite the manifest with an extra declared symbol: same file, new hash.
    manifest = ohlcv_store.read_manifest(data_root, "testsrc")
    manifest["FAKE"] = {"files": {}}
    ohlcv_store.write_manifest(data_root, "testsrc", manifest)
    with pytest.raises(ManifestMismatchError, match="manifest mismatch"):
        verify_manifest_pin(data_root, "testsrc", _sha)


def test_run_job_manifest_mismatch_before_engine(store, tmp_path):
    data_root, _sha = store
    spec = _spec("0" * 64)
    out = tmp_path / "out"
    with pytest.raises(ManifestMismatchError):
        run_job(spec, out, data_dir=data_root)
    assert not out.exists()


def test_run_job_missing_dataset_under_pinned_source(store, tmp_path):
    data_root, sha = store
    spec = _spec(sha, symbols=["NOTTHERE"])
    with pytest.raises(JobSpecError, match=r"no .* dataset"):
        run_job(spec, tmp_path / "out", data_dir=data_root)


# ─── Engine gate ─────────────────────────────────────────────────────────────


def test_run_job_mt5_raises_not_implemented(store, tmp_path):
    _data_root, sha = store
    spec = _spec(sha, engine="mt5")
    with pytest.raises(NotImplementedError, match="#477"):
        run_job(spec, tmp_path / "out", data_dir=_data_root)


# ─── End-to-end ──────────────────────────────────────────────────────────────


def test_run_job_writes_exactly_the_dispatchers_expected_outputs(store, tmp_path):
    """The dispatcher's artifact check expects exactly the files ``run_job`` writes.

    ``scripts/dispatch_backtest_job.py`` refuses a job directory with a missing
    or unexpected file, so a new, renamed or dropped ``run_job`` output must
    fail here, not after a full workflow run.
    """
    from scripts import dispatch_backtest_job as dj

    data_root, sha = store
    result = run_job(_spec(sha), tmp_path / "out", data_dir=data_root)

    written = {path.name for path in result.directory.iterdir()}
    assert written == set(dj._JOB_OUTPUT_NAMES)


def test_run_job_end_to_end_writes_contract_outputs(store, tmp_path):
    data_root, sha = store
    spec = _spec(sha)
    result = run_job(spec, tmp_path / "out", data_dir=data_root)

    assert result.trade_count > 0
    for path in (
        result.trades_path,
        result.stats_path,
        result.result_path,
        result.spec_path,
    ):
        assert path.is_file(), path

    frame = pd.read_parquet(result.trades_path)
    assert len(frame) == result.trade_count
    for column in (
        "trade_id",
        "symbol",
        "direction",
        "entry_time",
        "entry_price",
        "quantity",
        "exit_time",
        "exit_price",
        "pnl",
    ):
        assert column in frame.columns
    assert set(frame["direction"]) <= {"LONG", "SHORT"}
    assert frame["entry_time"].dt.tz is not None

    stats = json.loads(result.stats_path.read_text(encoding="utf-8"))
    for key in ("total_trades", "win_rate", "profit_factor", "sharpe_ratio"):
        assert key in stats
    assert stats["total_trades"] == result.trade_count

    job_doc = json.loads(result.spec_path.read_text(encoding="utf-8"))
    assert job_doc["data"]["manifest_sha"] == sha
    assert job_doc["fills"] == "bid_ask"
    assert job_doc["engine"] == "platform"

    full = json.loads(result.result_path.read_text(encoding="utf-8"))
    assert full["meta"]["data"]["job_spec"]["data"]["source"] == "testsrc"
    assert full["stats"]["total_trades"] == result.trade_count


def test_run_job_slippage_embedded_recorded_for_native(store, tmp_path):
    """``pnl_basis.slippage_embedded`` must reflect the engine that ran:
    ``platform`` resolves to the native engine, which embeds its slippage
    model in fill prices, so the persisted flag is True. Kills the mutant
    that hard-codes it False and would misreport gross-vs-net PnL."""
    data_root, sha = store
    result = run_job(_spec(sha), tmp_path / "out", data_dir=data_root)
    full = json.loads(result.result_path.read_text(encoding="utf-8"))
    pnl_basis = full["meta"]["data"]["pnl_basis"]
    assert pnl_basis["slippage_embedded"] is True
    assert pnl_basis["pnl"] == "gross"
    assert pnl_basis["net_pnl"] == "net_after_fees"


def test_run_job_slippage_embedded_is_capability_not_application(store, tmp_path):
    """A deliberate gross run keeps the flag; the recorded model is ``none``."""
    data_root, sha = store
    spec = _spec(sha, slippage="none")
    result = run_job(spec, tmp_path / "out", data_dir=data_root)
    data = json.loads(result.result_path.read_text(encoding="utf-8"))["meta"]["data"]
    assert data["pnl_basis"]["slippage_embedded"] is True
    models = data["slippage"]["models"]
    assert models and {model["model"] for model in models.values()} == {"none"}


def test_run_job_refuses_declared_slippage_on_a_gross_engine(
    store, tmp_path, monkeypatch
):
    """An engine that does not declare the capability must not run the job
    gross while the spec declares a slippage model."""
    from runner.engines.native_adapter import NativeAdapter

    class _GrossEngine(NativeAdapter):
        default_signal_exit_fill = "next_open"

    monkeypatch.setattr("runner.run_request.get_engine", lambda _name: _GrossEngine())
    data_root, sha = store
    spec = _spec(sha, slippage="bps", slippage_bps=5.0)
    with pytest.raises(ValueError, match="does not model slippage"):
        run_job(spec, tmp_path / "out", data_dir=data_root)
    assert not (tmp_path / "out").exists()


def test_run_jobs_writes_summary_and_runs_matrix(store, tmp_path):
    data_root, sha = store
    spec = _spec(
        sha,
        timeframes=["H1"],
        params=[{"fast_length": 5, "slow_length": 20}],
    )
    results = run_jobs([spec], tmp_path / "out", data_dir=data_root)
    assert len(results) == 1
    summary = json.loads(
        (tmp_path / "out" / "summary.json").read_text(encoding="utf-8")
    )
    assert len(summary["jobs"]) == 1
    assert summary["jobs"][0]["trade_count"] == results[0].trade_count
    # Every entry names its whole symbol list; ``symbol`` stays the first.
    assert summary["jobs"][0]["symbols"] == ["PARITY"]
    assert summary["jobs"][0]["symbol"] == "PARITY"


def test_cli_manifest_sha_and_expand(store, tmp_path, capsys):
    data_root, sha = store
    spec_path = tmp_path / "job.yaml"
    spec_path.write_text(yaml.safe_dump(_spec_payload(sha)), encoding="utf-8")

    assert (
        rjob.main(
            ["manifest-sha", "--source", "testsrc", "--data-dir", str(data_root)]
        )
        == 0
    )
    assert capsys.readouterr().out.strip() == sha

    assert rjob.main(["expand", "--spec", str(spec_path)]) == 0
    jobs = json.loads(capsys.readouterr().out)
    assert len(jobs) == 1
    assert jobs[0]["data"]["manifest_sha"] == sha


def test_cli_run_end_to_end(store, tmp_path, capsys):
    data_root, sha = store
    spec_path = tmp_path / "job.yaml"
    spec_path.write_text(yaml.safe_dump(_spec_payload(sha)), encoding="utf-8")
    out = tmp_path / "cli-out"
    assert (
        rjob.main(
            [
                "run",
                "--spec",
                str(spec_path),
                "--out",
                str(out),
                "--data-dir",
                str(data_root),
            ]
        )
        == 0
    )
    printed = json.loads(capsys.readouterr().out)
    assert printed[0]["trades"] > 0
    assert (out / "summary.json").is_file()


# ─── Spec → engine wiring (money path) ───────────────────────────────────────
#
# Every spec field that steers the native engine must reach it intact. The
# spy captures the ``BacktestConfig`` ``engine.run`` actually receives, so a
# field dropped or altered in ``run_job`` fails here even when the persisted
# meta would coincidentally agree.


def _spy_on_native_run(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Capture the ``BacktestConfig`` handed to ``NativeAdapter.run``."""
    captured: dict = {}
    original_run = NativeAdapter.run

    def _spy(self, config, strategy_path, progress_callback=None):
        captured["config"] = config
        return original_run(self, config, strategy_path, progress_callback)

    monkeypatch.setattr(NativeAdapter, "run", _spy)
    return captured


def test_run_job_engine_config_carries_spec_fields(store, tmp_path, monkeypatch):
    data_root, sha = store
    captured = _spy_on_native_run(monkeypatch)
    spec = _spec(
        sha,
        initial_capital=50_000.0,
        risk_per_trade_pct=0.02,
        max_position_exposure_pct=0.2,
        max_leverage=3.0,
        modeling_resolution="15m",
        warmup_start="2023-12-01",
        fees={"rate": 0.001, "flat_per_trade": 0.25},
        slippage="bps",
        slippage_bps=5.0,
    )
    result = run_job(spec, tmp_path / "out", data_dir=data_root)

    config = captured["config"]
    assert config.strategy_name == "example_sma"
    assert config.symbols == ["PARITY"]
    assert config.timeframe == "1h"
    assert config.start_date == "2024-01-01"
    assert config.end_date == "2024-12-31"
    assert config.initial_capital == 50_000.0
    assert config.risk_per_trade_pct == 0.02
    assert config.max_position_exposure_pct == 0.2
    assert config.max_leverage == 3.0
    assert config.modeling_resolution == "15m"
    assert config.warmup_start == "2023-12-01"
    # The pinned source is what the engine reads — not "every source wins".
    assert config.data_source == "testsrc"
    parameters = config.parameters
    assert parameters["fee_rate"] == 0.001
    assert parameters["fee_flat_per_trade"] == 0.25
    assert parameters["slippage"] == "bps"
    assert parameters["slippage_bps"] == 5.0
    # Spec params still merge over strategy defaults.
    assert parameters["fast_length"] == 5
    assert parameters["slow_length"] == 20

    # Trade-level effect: the declared fee rate actually costs money.
    frame = pd.read_parquet(result.trades_path)
    assert len(frame) > 0
    assert frame["fees"].sum() > 0
    assert (frame["net_pnl"] < frame["pnl"]).any()

    # And the resolved slippage model is the declared fixed bps, recorded
    # per symbol with the realized fill basis.
    full = json.loads(result.result_path.read_text(encoding="utf-8"))
    model = full["meta"]["data"]["slippage"]["models"]["PARITY"]
    assert model["model"] == "fixed_bps"
    assert model["bps"] == 5.0
    assert model["price_basis"] == "bid_ask"
    assert full["meta"]["data"]["execution_context"]["data_source"] == "testsrc"


def test_run_job_symbols_mode_together_runs_one_multi_symbol_job(
    store, tmp_path, monkeypatch
):
    data_root, _sha = store
    ohlcv_store.write_frame(
        data_root,
        "testsrc",
        "PARITY2",
        "1h",
        _deterministic_two_sided_ohlcv(),
        asset_class="equities",
    )
    sha = manifest_sha256(data_root, "testsrc")
    captured = _spy_on_native_run(monkeypatch)
    spec = _spec(
        sha,
        symbols=["PARITY", "PARITY2"],
        symbols_mode="together",
        fees="zero",
        slippage="none",
    )

    result = run_job(spec, tmp_path / "out", data_dir=data_root)

    assert captured["config"].symbols == ["PARITY", "PARITY2"]
    job_json = json.loads(result.spec_path.read_text(encoding="utf-8"))
    assert job_json["symbols"] == ["PARITY", "PARITY2"]
    assert job_json["symbols_mode"] == "together"


def test_run_job_symbols_mode_together_gates_the_account_loss_breaker(
    store, tmp_path, monkeypatch
):
    """#603 on the ``together`` path: ``rules.loss_breaker`` reaches the
    multi-symbol engine config, the adapter runs the ACCOUNT scope on the
    shared-equity replay, and its trips land in result.json and are counted
    in stats.json."""
    data_root, _sha = store
    ohlcv_store.write_frame(
        data_root,
        "testsrc",
        "PARITY2",
        "1h",
        _deterministic_two_sided_ohlcv(),
        asset_class="equities",
    )
    sha = manifest_sha256(data_root, "testsrc")
    captured = _spy_on_native_run(monkeypatch)
    spec = _spec(
        sha,
        symbols=["PARITY", "PARITY2"],
        symbols_mode="together",
        rules={"loss_breaker": {"daily_loss_fraction": 0.0001}},
    )

    result = run_job(spec, tmp_path / "out", data_dir=data_root)

    assert list(captured["config"].symbols) == ["PARITY", "PARITY2"]
    assert captured["config"].rules.loss_breaker is not None
    payload = json.loads(result.result_path.read_text(encoding="utf-8"))
    account = payload["meta"]["data"]["rules"]["loss_breaker"]["account"]
    assert account["trips"] >= 1
    stats = json.loads(result.stats_path.read_text(encoding="utf-8"))
    assert stats["loss_breaker_trips"] >= account["trips"]


def test_run_job_symbols_mode_together_publishes_broker_volume_stats(
    store, tmp_path, monkeypatch
):
    """#431 on the ``together`` path: ``rules.broker_volume`` reaches the
    engine config, the summed ``broker_volume_refusals`` count lands in
    stats.json, and the shared-equity replay's ``broker_volume_dropped``
    counter is published for the basket."""
    data_root, _sha = store
    ohlcv_store.write_frame(
        data_root,
        "testsrc",
        "PARITY2",
        "1h",
        _deterministic_two_sided_ohlcv(),
        asset_class="equities",
    )
    sha = manifest_sha256(data_root, "testsrc")
    captured = _spy_on_native_run(monkeypatch)
    spec = _spec(
        sha,
        symbols=["PARITY", "PARITY2"],
        symbols_mode="together",
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 1e9,
                "volume_step": 0.1,
            }
        },
    )

    result = run_job(spec, tmp_path / "out", data_dir=data_root)

    rules = captured["config"].rules
    assert rules is not None
    assert rules.broker_volume is not None
    assert rules.broker_volume.mode == "refuse"
    stats = json.loads(result.stats_path.read_text(encoding="utf-8"))
    # Every entry is below the absurd minimum, so each attempted entry
    # counts as a refusal across both symbols' engines.
    assert stats["broker_volume_refusals"] > 0
    assert "broker_volume_dropped" in stats


def test_run_job_symbols_mode_together_matches_direct_engine_run(
    store, tmp_path
):
    """Differential (#556): a ``symbols_mode: together`` job must produce the
    same trades and equity curve as the direct engine invocation a portfolio
    runner would have made with the same resolved config — the spec path
    changes plumbing and provenance, never results."""
    data_root, _sha = store
    ohlcv_store.write_frame(
        data_root,
        "testsrc",
        "PARITY2",
        "1h",
        _deterministic_two_sided_ohlcv(),
        asset_class="equities",
    )
    sha = manifest_sha256(data_root, "testsrc")
    spec = _spec(
        sha,
        symbols=["PARITY", "PARITY2"],
        symbols_mode="together",
        fees="zero",
        slippage="none",
    )

    job_result = run_job(spec, tmp_path / "job", data_dir=data_root)
    job_full = BacktestResult.load(job_result.result_path)

    # The legacy path: the same request a portfolio runner would hand to the
    # shared builder directly — spec params + declared cost model on top of
    # strategy defaults, JobSpec's own defaults for everything else.
    strategy_path = resolve_strategy_path("example_sma")
    parameters = {
        **resolve_strategy_parameters(
            strategy_path, {"fast_length": 5, "slow_length": 20}
        ),
        "fees": "zero",
        "slippage": "none",
    }
    _engine, config = build_engine_run(
        EngineRunRequest(
            engine_name="native",
            strategy_name="example_sma",
            symbols=("PARITY", "PARITY2"),
            timeframe="1h",
            start_date="2024-01-01",
            end_date="2024-12-31",
            initial_capital=100_000.0,
            risk_per_trade_pct=0.01,
            modeling_resolution="open_close",
            data_dir=str(data_root),
            data_source="testsrc",
            parameters=parameters,
        )
    )
    direct = NativeAdapter().run(config, str(strategy_path))
    # run_job's only equity-curve transformation is the shared daily-equity
    # attachment every persisted backtest gets; apply the same step to the
    # direct result before comparing.
    attach_daily_equity(direct, start="2024-01-01", end="2024-12-31")

    assert job_full.trades == direct.trades
    assert job_full.equity_curve == direct.equity_curve
    # run_job layers canonical stats and provenance over the engine's own
    # stats; every engine stat key must still be present with its value.
    for key, value in direct.stats.items():
        assert job_full.stats.get(key) == value


def test_run_job_engine_config_carries_risk_guard_fields(store, tmp_path, monkeypatch):
    """The optimizer's runtime snapshot fields must survive the spec path."""
    data_root, sha = store
    captured = _spy_on_native_run(monkeypatch)
    spec = _spec(
        sha,
        allow_fallback_stop=False,
        reject_missing_stop=True,
        require_explicit_column_roles=True,
        fixed_risk_max_total_exposure=0.5,
        fixed_risk_max_positions=3,
    )

    run_job(spec, tmp_path / "out", data_dir=data_root)

    config = captured["config"]
    assert config.allow_fallback_stop is False
    assert config.reject_missing_stop is True
    assert config.require_explicit_column_roles is True
    assert config.fixed_risk_max_total_exposure == 0.5
    assert config.fixed_risk_max_positions == 3


def test_run_job_rules_reach_engine_config(store, tmp_path, monkeypatch):
    """#431: the spec's ``rules`` section lands on the ``BacktestConfig`` the
    engine runs with, and the refusal counter is published in stats.json."""
    data_root, sha = store
    captured = _spy_on_native_run(monkeypatch)
    spec = _spec(
        sha,
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 0.5,
                "volume_step": 0.1,
            }
        },
    )
    result = run_job(spec, tmp_path / "out", data_dir=data_root)

    rules = captured["config"].rules
    assert rules is not None
    assert rules.broker_volume is not None
    assert rules.broker_volume.mode == "refuse"
    assert rules.broker_volume.min_volume == 0.5
    assert rules.broker_volume.volume_step == 0.1

    # The resolved single-job spec (job.json) echoes the rules block, and
    # stats.json carries the refusal counter on every run.
    job_json = json.loads(result.spec_path.read_text(encoding="utf-8"))
    assert job_json["rules"]["broker_volume"]["mode"] == "refuse"
    stats = json.loads(result.stats_path.read_text(encoding="utf-8"))
    assert "broker_volume_refusals" in stats


def test_run_job_without_rules_leaves_engine_rules_unset(
    store, tmp_path, monkeypatch
):
    """Default (no ``rules``) is today's behaviour: ``config.rules`` stays
    ``None`` and nothing about sizing changes."""
    data_root, sha = store
    captured = _spy_on_native_run(monkeypatch)
    result = run_job(_spec(sha), tmp_path / "out", data_dir=data_root)
    assert captured["config"].rules is None
    # Rule-free stats stay byte-identical: no refusals key is published.
    stats = json.loads(result.stats_path.read_text(encoding="utf-8"))
    assert "broker_volume_refusals" not in stats


def test_run_job_signal_exit_fill_spec_field(store, tmp_path, monkeypatch):
    """``signal_exit_fill`` is an optional spec field (#541 deferred item):
    unset resolves to the engine default (``next_open`` on native); an
    explicit value reaches the ``BacktestConfig`` the engine runs with."""
    data_root, sha = store
    captured = _spy_on_native_run(monkeypatch)

    run_job(_spec(sha), tmp_path / "default", data_dir=data_root)
    assert captured["config"].signal_exit_fill == "next_open"

    run_job(
        _spec(sha, signal_exit_fill="close"),
        tmp_path / "explicit",
        data_dir=data_root,
    )
    assert captured["config"].signal_exit_fill == "close"


def test_run_job_spec_cost_model_beats_strategy_parameter_defaults(
    store, tmp_path, monkeypatch
):
    """A strategy ``STRATEGY_META.parameters`` entry must never override the
    spec's declared cost model — spec wins, same as ``runner.cli`` flag >
    strategy default precedence."""
    data_root, sha = store
    strategies_dir = tmp_path / "strategies"
    strategy_dir = strategies_dir / "cost_param"
    strategy_dir.mkdir(parents=True)
    (strategy_dir / "cost_param.py").write_text(
        "STRATEGY_META = {\n"
        '    "name": "cost_param",\n'
        '    "parameters": {\n'
        '        "fast_length": 5, "slow_length": 20,\n'
        '        "slippage": "none", "slippage_bps": 50.0,\n'
        '        "fee_rate": 0.5,\n'
        "    },\n"
        "}\n"
        "import pandas as pd\n"
        "def generate_signals(df, params):\n"
        "    close = df['close']\n"
        "    fast = close.ewm(span=int(params.get('fast_length', 5)), adjust=False).mean()\n"
        "    slow = close.ewm(span=int(params.get('slow_length', 20)), adjust=False).mean()\n"
        "    entries = (fast > slow) & (fast.shift(1) <= slow.shift(1))\n"
        "    exits = (fast < slow) & (fast.shift(1) >= slow.shift(1))\n"
        "    return entries, exits, {}, []\n",
        encoding="utf-8",
    )
    captured = _spy_on_native_run(monkeypatch)
    spec = _spec(
        sha,
        strategy="cost_param",
        fees={"rate": 0.001},
        slippage="bps",
        slippage_bps=5.0,
    )
    run_job(
        spec,
        tmp_path / "out",
        data_dir=data_root,
        strategies_dir=strategies_dir,
    )
    parameters = captured["config"].parameters
    # The spec's declared cost model wins over the strategy's defaults.
    assert parameters["slippage"] == "bps"
    assert parameters["slippage_bps"] == 5.0
    assert parameters["fee_rate"] == 0.001
    assert "fee_flat_per_trade" not in parameters


def test_run_jobs_params_grid_gets_distinct_directories(store, tmp_path):
    """Two param sets must never collide on one output directory — the
    content digest in the dir name is what keeps grid jobs apart."""
    data_root, sha = store
    spec = _spec(
        sha,
        params=[
            {"fast_length": 5, "slow_length": 20},
            {"fast_length": 8, "slow_length": 25},
        ],
    )
    results = run_jobs([spec], tmp_path / "out", data_dir=data_root)
    assert len(results) == 2
    assert results[0].directory != results[1].directory
    assert results[0].directory.is_dir()
    assert results[1].directory.is_dir()


def test_trades_frame_partial_exit_weights_exit_price():
    """A TP-ladder trade collapses to one row whose ``exit_price`` is the
    quantity-weighted mean of its exit legs, not the last leg's price."""
    trade = Trade(
        id=7,
        symbol="PARITY",
        direction="LONG",
        entry_time="2024-01-02T00:00:00+00:00",
        entry_price=100.0,
        quantity=10.0,
        exits=[
            TradeExit(
                time="2024-01-03T00:00:00+00:00",
                price=101.0,
                quantity=6.0,
                reason="tp1",
            ),
            TradeExit(
                time="2024-01-05T00:00:00+00:00",
                price=103.0,
                quantity=4.0,
                reason="tp2",
            ),
        ],
        pnl=28.0,
        exit_reason="tp2",
        fees=1.5,
        net_pnl=26.5,
        holding_bars=3,
    )
    frame = rjob._trades_frame([trade])
    assert len(frame) == 1
    row = frame.iloc[0]
    assert row["exit_count"] == 2
    assert row["exit_price"] == pytest.approx((101.0 * 6.0 + 103.0 * 4.0) / 10.0)
    assert row["exit_time"] == pd.Timestamp("2024-01-05T00:00:00+00:00")
    assert row["exit_reason"] == "tp2"
    assert row["fees"] == 1.5


def test_run_job_refuses_signal_processor_strategy(store, tmp_path):
    data_root, sha = store
    strategies_dir = tmp_path / "strategies"
    strategy_dir = strategies_dir / "sigproc"
    strategy_dir.mkdir(parents=True)
    (strategy_dir / "sigproc.py").write_text(
        "STRATEGY_META = {\"name\": \"sigproc\", \"strategy_type\": \"signal processor\"}\n"
        "def process_signal(signal):\n"
        "    return signal\n",
        encoding="utf-8",
    )
    spec = _spec(sha, strategy="sigproc")
    with pytest.raises(JobSpecError, match="signal_processor"):
        run_job(
            spec,
            tmp_path / "out",
            data_dir=data_root,
            strategies_dir=strategies_dir,
        )
    assert not (tmp_path / "out").exists()


def test_run_job_rejects_arbitrary_strategy_path(store, tmp_path):
    """``strategy`` must name a registered strategy — an existing ``.py``
    file outside the strategies tree is refused, not executed."""
    _data_root, sha = store
    rogue = tmp_path / "rogue.py"
    rogue.write_text("STRATEGY_META = {}\n", encoding="utf-8")
    spec = _spec(sha, strategy=str(rogue))
    with pytest.raises(JobSpecError, match="not a registered strategy"):
        run_job(spec, tmp_path / "out", data_dir=_data_root)


def test_manifest_sha_uppercase_normalizes_to_lowercase(store):
    _data_root, sha = store
    spec = _spec(sha.upper())
    assert spec.data.manifest_sha == sha


# ─── fills: bid_ask enforcement ──────────────────────────────────────────────


def test_run_job_refuses_single_price_frame(single_price_store, tmp_path, monkeypatch):
    """``fills: bid_ask`` is a contract: a frame with no usable ``ask_*``
    columns must be refused BEFORE the engine runs — never a silent
    degrade to bid == ask under a bid_ask label."""
    data_root, sha = single_price_store

    def _engine_must_not_run(self, config, strategy_path, progress_callback=None):
        raise AssertionError("engine.run must not be reached")

    monkeypatch.setattr(NativeAdapter, "run", _engine_must_not_run)
    spec = _spec(sha)
    with pytest.raises(JobSpecError, match="two-sided"):
        run_job(spec, tmp_path / "out", data_dir=data_root)
    assert not (tmp_path / "out").exists()


def test_run_job_refuses_all_nan_ask_columns(tmp_path):
    """Ask columns that exist but hold only NaN price exactly like a
    single-price feed — ``frame_has_ask_side`` requires a usable value."""
    frame = _deterministic_two_sided_ohlcv()
    for column in ("ask_open", "ask_high", "ask_low", "ask_close"):
        frame[column] = float("nan")
    ohlcv_store.write_frame(
        tmp_path, "testsrc", "PARITY", "1h", frame, asset_class="equities"
    )
    sha = manifest_sha256(tmp_path, "testsrc")
    spec = _spec(sha)
    with pytest.raises(JobSpecError, match="two-sided"):
        run_job(spec, tmp_path / "out", data_dir=tmp_path)
    assert not (tmp_path / "out").exists()


def test_run_job_refuses_empty_window_frame(store, tmp_path, monkeypatch):
    """``fills: bid_ask`` probes the exact window the engine loads: a window
    with zero bars carries no ask side — refuse BEFORE engine work rather
    than letting the engine fail on an empty frame."""
    data_root, sha = store

    def _engine_must_not_run(self, config, strategy_path, progress_callback=None):
        raise AssertionError("engine.run must not be reached")

    monkeypatch.setattr(NativeAdapter, "run", _engine_must_not_run)
    spec = _spec(sha, range={"from": "2030-01-01", "to": "2030-02-01"})
    with pytest.raises(JobSpecError, match="two-sided"):
        run_job(spec, tmp_path / "out", data_dir=data_root)
    assert not (tmp_path / "out").exists()


def test_run_job_two_sided_run_records_price_basis(store, tmp_path):
    """A completed job's stats.json carries the realized price basis — the
    fills: bid_ask claim is verifiable, not just declared."""
    data_root, sha = store
    result = run_job(_spec(sha), tmp_path / "out", data_dir=data_root)
    stats = json.loads(result.stats_path.read_text(encoding="utf-8"))
    assert stats["price_basis"] == {"PARITY": "bid_ask"}
    # attach_daily_equity / canonical stats still land alongside it.
    assert "daily_return_count" in stats
    assert stats["total_trades"] == result.trade_count


# ─── Output integrity (code-review SHOULD-FIX round) ─────────────────────────


def test_run_job_writes_artifacts_atomically(store, tmp_path, monkeypatch):
    """trades.parquet, stats.json and job.json must go through the shared
    atomic writers — a crash mid-write must never leave a partial artifact
    a later read could misinterpret."""
    data_root, sha = store
    calls: list[tuple[str, str]] = []
    real_text = rjob.write_text_atomically
    real_parquet = rjob.write_parquet_atomically

    def _spy_text(path, text):
        calls.append(("text", Path(path).name))
        return real_text(path, text)

    def _spy_parquet(path, frame):
        calls.append(("parquet", Path(path).name))
        return real_parquet(path, frame)

    monkeypatch.setattr(rjob, "write_text_atomically", _spy_text)
    monkeypatch.setattr(rjob, "write_parquet_atomically", _spy_parquet)

    result = run_job(_spec(sha), tmp_path / "out", data_dir=data_root)

    by_name = {name: kind for kind, name in calls}
    assert by_name.get("trades.parquet") == "parquet"
    assert by_name.get("stats.json") == "text"
    assert by_name.get("job.json") == "text"
    for path in (
        result.trades_path,
        result.stats_path,
        result.spec_path,
        result.result_path,
    ):
        assert path.is_file(), path


def test_run_job_crash_mid_write_keeps_previous_generation(
    store, tmp_path, monkeypatch
):
    """#671 item 3: a run killed while writing its outputs must never leave
    a complete set of file names over an older generation's outputs — the
    directory is staged and swapped in as a whole."""
    data_root, sha = store
    first = run_job(_spec(sha), tmp_path / "out", data_dir=data_root)
    before = {
        p.name: p.read_bytes() for p in first.directory.iterdir()
    }
    assert set(before) == {"trades.parquet", "stats.json", "result.json", "job.json"}

    real_text = rjob.write_text_atomically

    def _crash_on_job_json(path, text):
        if Path(path).name == "job.json":
            raise RuntimeError("killed mid-write")
        return real_text(path, text)

    monkeypatch.setattr(rjob, "write_text_atomically", _crash_on_job_json)
    with pytest.raises(RuntimeError, match="killed mid-write"):
        run_job(_spec(sha), tmp_path / "out", data_dir=data_root)

    assert {p.name: p.read_bytes() for p in first.directory.iterdir()} == before
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == [
        first.directory.name
    ]


def test_run_job_rerun_replaces_directory_wholesale(store, tmp_path):
    """A second run into the same job directory replaces the old generation
    as a whole: no stray file from the earlier run survives."""
    data_root, sha = store
    first = run_job(_spec(sha), tmp_path / "out", data_dir=data_root)
    (first.directory / "stray.txt").write_text("old generation", encoding="utf-8")

    second = run_job(_spec(sha), tmp_path / "out", data_dir=data_root)

    assert second.directory == first.directory
    assert sorted(p.name for p in second.directory.iterdir()) == [
        "job.json",
        "result.json",
        "stats.json",
        "trades.parquet",
    ]
    assert second.trades_path.is_file()


def test_run_job_records_strategy_sha256(store, tmp_path):
    """The artifact pins the strategy file's content hash next to its path,
    so a modified strategy cannot pass as the same run."""
    data_root, sha = store
    result = run_job(_spec(sha), tmp_path / "out", data_dir=data_root)
    full = json.loads(result.result_path.read_text(encoding="utf-8"))
    job_meta = full["meta"]["data"]["job_spec"]
    strategy_path = rjob.resolve_strategy_path("example_sma")
    expected = hashlib.sha256(strategy_path.read_bytes()).hexdigest()
    assert job_meta["strategy_sha256"] == expected
    assert job_meta["strategy_path"] == str(strategy_path)


def test_job_dir_name_digest_is_16_hex(store):
    """The output-directory digest is 16 hex chars — 8 chars (32 bits) hits
    the birthday bound around ~77k jobs, which large grids can exceed."""
    import re

    _data_root, sha = store
    job = expand_jobs(_spec(sha))[0]
    strategy_path = rjob.resolve_strategy_path(job.strategy)
    name = rjob._job_dir_name(job, strategy_path)
    digest = name.rsplit("__", 1)[1]
    assert re.fullmatch(r"[0-9a-f]{16}", digest), name


def test_job_dir_name_stays_under_name_max_for_a_large_together_basket(store):
    """A together basket joins its symbols into the directory name; a large
    basket must not exceed NAME_MAX (255) and fail only after the engine ran.
    The digest stays the uniqueness key."""
    _data_root, sha = store
    symbols = [f"SYM{index:03d}" for index in range(40)]
    job = expand_jobs(_spec(sha, symbols=symbols, symbols_mode="together"))[0]
    strategy_path = rjob.resolve_strategy_path(job.strategy)
    name = rjob._job_dir_name(job, strategy_path)
    assert len(name.encode("utf-8")) <= 255, name
    other = expand_jobs(
        _spec(sha, symbols=[*symbols[:-1], "SYM999"], symbols_mode="together")
    )[0]
    assert rjob._job_dir_name(other, strategy_path) != name


def test_run_job_together_refuses_single_price_second_member(
    store, tmp_path, monkeypatch
):
    """Every basket member is probed for ``fills: bid_ask``, not just the
    first: a single-price second member must refuse before the engine runs."""
    data_root, _sha = store
    write_ohlcv(
        data_root,
        "PARITY2",
        _deterministic_ohlcv(),
        timeframe="1h",
        source="testsrc",
        asset_class="equities",
    )
    sha = manifest_sha256(data_root, "testsrc")

    def _engine_must_not_run(*_a, **_k):
        raise AssertionError("engine ran despite a single-price basket member")

    monkeypatch.setattr(NativeAdapter, "run", _engine_must_not_run)
    spec = _spec(sha, symbols=["PARITY", "PARITY2"], symbols_mode="together")
    with pytest.raises(JobSpecError, match=r"PARITY2.*two-sided|two-sided.*PARITY2"):
        run_job(spec, tmp_path / "out", data_dir=data_root)
    assert not (tmp_path / "out").exists()


def test_run_job_together_refuses_missing_second_member_dataset(store, tmp_path):
    """Every basket member is probed for its dataset under the pinned source."""
    data_root, sha = store
    spec = _spec(sha, symbols=["PARITY", "ZZMISSING"], symbols_mode="together")
    with pytest.raises(JobSpecError, match=r"no ZZMISSING/1h dataset"):
        run_job(spec, tmp_path / "out", data_dir=data_root)
    assert not (tmp_path / "out").exists()


def test_run_job_refuses_cross_source_resolution(store, tmp_path):
    """``find_dataset``'s ``data_source`` filter also matches asset class and
    region, so a dataset stored under another source can win the lookup. The
    manifest pin only covers the named source directory, so a cross-source
    hit must refuse before the engine reads unpinned data."""
    data_root, sha = store
    ohlcv_store.write_frame(
        data_root,
        "othersrc",
        "PARITY2",
        "1h",
        _deterministic_two_sided_ohlcv(),
        asset_class="testsrc",
    )
    spec = _spec(sha, symbols=["PARITY2"])
    with pytest.raises(
        JobSpecError, match=r"resolved PARITY2 to a dataset under source 'othersrc'"
    ):
        run_job(spec, tmp_path / "out", data_dir=data_root)
    assert not (tmp_path / "out").exists()


def test_job_dir_name_keeps_a_token_of_exactly_the_limit(store):
    """The 120-char cap is inclusive: a joined token of exactly 120 chars
    stays verbatim, one char more collapses to the ``..._and_N_more`` form."""
    _data_root, sha = store
    at_limit = [f"SYM{index:02d}" for index in range(19)] + ["SYM019"]
    assert len("_".join(at_limit)) == 120
    over_limit = [f"SYM{index:02d}" for index in range(19)] + ["SYM0199"]
    assert len("_".join(over_limit)) == 121

    job = expand_jobs(_spec(sha, symbols=at_limit, symbols_mode="together"))[0]
    strategy_path = rjob.resolve_strategy_path(job.strategy)
    assert "_".join(job.symbols) in rjob._job_dir_name(job, strategy_path)

    job_over = expand_jobs(_spec(sha, symbols=over_limit, symbols_mode="together"))[0]
    assert "_and_19_more" in rjob._job_dir_name(job_over, strategy_path)


def test_job_payload_excludes_unset_optional_fields(store):
    """Unset optional spec fields must not enter the canonical payload:
    ``None``-valued keys would change every job's output-dir digest whenever
    a new optional field is added to ``JobSpec`` (#566)."""
    _data_root, sha = store
    job = expand_jobs(_spec(sha))[0]
    payload = json.loads(rjob._canonical_job_payload(job))
    assert payload, "canonical payload must not be empty"
    assert all(value is not None for value in payload.values())


def test_job_payload_keeps_explicit_falsy_values(store):
    """Only ``None`` is "unset": an explicit ``0.0`` must stay in the digest
    payload, or adding/removing it would silently move the job dir."""
    _data_root, sha = store
    job = expand_jobs(
        _spec(sha, risk_per_trade_pct=0.0, slippage="bps", slippage_bps=0.0)
    )[0]
    payload = json.loads(rjob._canonical_job_payload(job))
    assert payload["risk_per_trade_pct"] == 0.0
    assert payload["slippage_bps"] == 0.0


def test_run_jobs_dedupes_identical_jobs_across_specs(store, tmp_path):
    """Two specs that expand to the same single job must run once — the
    second would otherwise overwrite the first's output directory while
    both JobResults pointed at it."""
    data_root, sha = store
    spec_a = JobSpec.model_validate(_spec_payload(sha))
    spec_b = JobSpec.model_validate(_spec_payload(sha))
    results = run_jobs([spec_a, spec_b], tmp_path / "out", data_dir=data_root)
    assert len(results) == 1
    summary = json.loads(
        (tmp_path / "out" / "summary.json").read_text(encoding="utf-8")
    )
    assert len(summary["jobs"]) == 1
    assert summary["run_status"] == "completed"


def test_run_jobs_writes_summary_on_partial_failure(store, tmp_path):
    """A job failing mid-set must still leave a summary.json that records
    which jobs succeeded and which failed — never a silent partial tree."""
    data_root, sha = store
    good = _spec(sha)
    bad = _spec("0" * 64)  # manifest pin mismatch -> run_job raises

    with pytest.raises(ManifestMismatchError):
        run_jobs([good, bad], tmp_path / "out", data_dir=data_root)

    summary = json.loads(
        (tmp_path / "out" / "summary.json").read_text(encoding="utf-8")
    )
    assert summary["run_status"] == "failed"
    assert len(summary["jobs"]) == 1
    assert summary["jobs"][0]["trade_count"] > 0
    assert len(summary["failed_jobs"]) == 1
    failed = summary["failed_jobs"][0]
    assert failed["status"] == "failed"
    assert "manifest" in failed["error"].lower() or "mismatch" in failed["error"].lower()
    assert failed["symbol"] == "PARITY"
    assert failed["symbols"] == ["PARITY"]
    assert failed["timeframe"] == "1h"


# ─── Differential: job path vs legacy hand-built engine run (#556) ────────────


def _legacy_cli_style_run(data_root: Path, strategy_path: Path):
    """The pre-#556 ``runner.cli cmd_run`` engine path, replicated literally.

    Strategy defaults + param overrides resolved, fee/slippage params merged
    on top, then a hand-built ``BacktestConfig`` and ``engine.run`` — no job
    spec anywhere in sight. This is the "old path" half of the differential:
    whatever the shared builder refactor changes, this replica of today's
    inline construction is the reference the new path must match.
    """
    from runner.daily_equity import attach_daily_equity
    from runner.engines.base import (
        BacktestConfig,
        resolve_strategy_parameters,
    )
    from runner.engines.contract import SIGNAL_EXIT_FILL_NEXT_OPEN
    from runner.engines.registry import get_engine
    from runner.stats import merge_canonical_stats

    parameters = resolve_strategy_parameters(
        strategy_path, {"fast_length": 5, "slow_length": 20}
    )
    parameters = {**parameters, "fees": "zero", "slippage": "none"}
    engine = get_engine("native")
    config = BacktestConfig(
        strategy_name="example_sma",
        symbols=["PARITY"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-12-31",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        modeling_resolution="open_close",
        signal_exit_fill=SIGNAL_EXIT_FILL_NEXT_OPEN,
        data_dir=str(data_root),
        parameters=parameters,
    )
    result = engine.run(config, str(strategy_path))
    attach_daily_equity(result, start="2024-01-01", end="2024-12-31")
    merge_canonical_stats(result)
    return result


def _trade_signature(trades) -> list[tuple]:
    """Every economically meaningful trade field, exit legs included."""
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
        for trade in trades
    ]


_DIFFERENTIAL_STAT_KEYS = (
    "total_trades",
    "winners",
    "losers",
    "win_rate",
    "profit_factor",
    "total_pnl",
    "avg_winner",
    "avg_loser",
    "max_drawdown_pct",
    "sharpe_ratio",
    "sortino_ratio",
    "calmar_ratio",
    "cagr",
    "total_return",
    "psr",
    "p_value",
    "daily_return_count",
)


def test_run_job_matches_legacy_cli_style_engine_run(store, tmp_path):
    """Differential for #556: the spec/run_job path and the legacy
    hand-built ``BacktestConfig`` path must produce identical trades and
    canonical stats on the same data. Passes on the unfixed code — it pins
    the equivalence the shared-builder refactor must preserve."""
    from shared.models import BacktestResult

    data_root, sha = store
    job_result = run_job(_spec(sha), tmp_path / "job_out", data_dir=data_root)
    job_full = BacktestResult.load(job_result.result_path)

    legacy = _legacy_cli_style_run(
        data_root, rjob.resolve_strategy_path("example_sma")
    )

    assert len(job_full.trades) == len(legacy.trades)
    assert _trade_signature(job_full.trades) == _trade_signature(legacy.trades)
    for key in _DIFFERENTIAL_STAT_KEYS:
        job_value = job_full.stats.get(key)
        legacy_value = legacy.stats.get(key)
        if job_value is None or legacy_value is None:
            assert job_value == legacy_value, key
        else:
            assert job_value == pytest.approx(
                legacy_value, rel=1e-12, abs=1e-12
            ), key
    assert len(job_full.equity_curve) == len(legacy.equity_curve)


# ─── Sub-day (datetime) ranges (#556) ────────────────────────────────────────
#
# ``range.from``/``range.to`` accept a whole date (the original form) or an
# ISO-8601 UTC datetime for the optimizer/walk-forward windows that start
# and end inside a day. A date-only spec must keep its exact meaning,
# serialised form and job identity — pinned below against values computed
# on the parent commit.


def test_range_accepts_utc_datetimes(store):
    _data_root, sha = store
    spec = _spec(
        sha,
        range={"from": "2024-01-10T13:30:00Z", "to": "2024-01-10T15:45:00+00:00"},
    )
    assert spec.range.start == datetime(2024, 1, 10, 13, 30, tzinfo=timezone.utc)
    assert spec.range.end == datetime(2024, 1, 10, 15, 45, tzinfo=timezone.utc)
    # The JSON serialised form carries the canonical UTC instant.
    assert spec.model_dump(mode="json", by_alias=True)["range"] == {
        "from": "2024-01-10T13:30:00Z",
        "to": "2024-01-10T15:45:00Z",
    }


def test_range_accepts_mixed_date_and_datetime_bounds(store):
    _data_root, sha = store
    spec = _spec(
        sha, range={"from": "2024-01-10", "to": "2024-01-10T15:45:00Z"}
    )
    # A date bound stays a ``date`` (whole-day semantics); a datetime bound
    # stays an aware UTC ``datetime``.
    assert type(spec.range.start) is date
    assert spec.range.end == datetime(2024, 1, 10, 15, 45, tzinfo=timezone.utc)
    # Ordering is by instant across the two forms.
    assert _spec(
        sha, range={"from": "2024-01-10T23:00:00Z", "to": "2024-01-11"}
    )
    with pytest.raises(ValidationError, match="must not be after"):
        _spec(sha, range={"from": "2024-01-11T00:00:00Z", "to": "2024-01-10"})


@pytest.mark.parametrize(
    "bound",
    [
        "2024-01-10T13:30:00",  # naive
        "2024-01-10 13:30:00",  # naive, space separator
        "2024-01-10T13:30:00+02:00",  # non-UTC offset
        "2024-01-10T13:30:00-05:00",
    ],
)
def test_range_refuses_non_utc_datetimes(store, bound):
    _data_root, sha = store
    for key in ("from", "to"):
        other = "2024-12-31" if key == "from" else "2024-01-01"
        with pytest.raises(ValidationError, match="UTC"):
            _spec(sha, range={key: bound, ("to" if key == "from" else "from"): other})


def test_range_refuses_zero_width_instant_window(store):
    """``from == to`` stays valid for whole dates (one day) but a window
    that resolves to a single instant is refused: ``attach_daily_equity``
    rejects equal bounds, so the spec boundary must fail first."""
    _data_root, sha = store
    _spec(sha, range={"from": "2024-01-10", "to": "2024-01-10"})
    with pytest.raises(ValidationError, match="non-empty"):
        _spec(
            sha,
            range={"from": "2024-01-10T13:00:00Z", "to": "2024-01-10T13:00:00Z"},
        )
    # A date ``to`` still covers its whole day, so this one is a real window.
    _spec(sha, range={"from": "2024-01-10T13:00:00Z", "to": "2024-01-10"})
    # ...but a datetime ``to`` at the same instant is not.
    with pytest.raises(ValidationError, match="non-empty"):
        _spec(sha, range={"from": "2024-01-10", "to": "2024-01-10T00:00:00Z"})


def test_warmup_start_with_datetime_range(store):
    _data_root, sha = store
    rng = {"from": "2024-01-10T13:30:00Z", "to": "2024-01-10T15:45:00Z"}
    spec = _spec(sha, warmup_start="2024-01-09", range=rng)
    assert spec.warmup_start == "2024-01-09"
    # warmup_start is a whole date: the same day as a sub-day range.from is
    # still "before" it (midnight < 13:30) and loads the warmup bars.
    assert _spec(sha, warmup_start="2024-01-10", range=rng)
    with pytest.raises(ValidationError, match="must not be after"):
        _spec(sha, warmup_start="2024-01-11", range=rng)


def test_date_only_range_keeps_parent_commit_job_identity(store):
    """Backward compatibility pin (#556): a date-only spec must keep its
    current meaning, serialised form, canonical payload, job hash and
    result-dir name. The expected values were computed on the parent
    commit (fd1e1b6) before ``range`` learned datetimes."""
    _data_root, _sha = store
    job = expand_jobs(_spec("0" * 64))[0]
    canonical = rjob._canonical_job_payload(job)
    assert (
        hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        == "fa6a76bf4f5a7bda583b72f380e9d761a8c4203f39dee9d55fe7636459a9a4aa"
    )
    assert json.loads(canonical)["range"] == {
        "from": "2024-01-01",
        "to": "2024-12-31",
    }
    assert job.model_dump(mode="json", by_alias=True)["range"] == {
        "from": "2024-01-01",
        "to": "2024-12-31",
    }
    strategy_path = rjob.resolve_strategy_path(job.strategy)
    assert rjob._job_dir_name(job, strategy_path).endswith("__fa6a76bf4f5a7bda")


def test_datetime_range_gets_its_own_job_identity(store):
    """A sub-day window is a different job: the canonical payload (and so
    the output-dir digest) must differ from any whole-date spec."""
    _data_root, _sha = store
    date_job = expand_jobs(_spec("0" * 64))[0]
    dt_job = expand_jobs(
        _spec(
            "0" * 64,
            range={"from": "2024-01-10T13:00:00Z", "to": "2024-01-10T15:00:00Z"},
        )
    )[0]
    assert rjob._canonical_job_payload(dt_job) != rjob._canonical_job_payload(
        date_job
    )


def test_run_job_applies_datetime_range_at_bar_open_granularity(
    store, tmp_path, monkeypatch
):
    """A datetime range filters the loaded bars by their open ``timestamp``:
    inclusive on both ends, exactly like the date convention. On the
    synthetic 1h store, ``13:00Z..15:00Z`` loads the bars opening at
    13:00, 14:00 and 15:00 — the 15:00 bar (which covers 15:00-16:00) is
    inside, the 16:00 bar is not."""
    data_root, sha = store
    reads: list[tuple[str, str, pd.DataFrame]] = []
    real_read_frame = ohlcv_store.read_frame

    def _spy(entry, **kwargs):
        frame = real_read_frame(entry, **kwargs)
        reads.append((str(kwargs.get("start")), str(kwargs.get("end")), frame))
        return frame

    monkeypatch.setattr(ohlcv_store, "read_frame", _spy)
    spec = _spec(
        sha,
        range={"from": "2024-01-10T13:00:00Z", "to": "2024-01-10T15:00:00Z"},
    )
    result = run_job(spec, tmp_path / "out", data_dir=data_root)

    # Every data read (the fills probe AND the engine's own load) must carry
    # the full sub-day bounds — nothing may silently truncate to a date.
    assert reads, "expected read_frame calls"
    for start, end, _frame in reads:
        assert "T" in start
        assert "T" in end
        assert start == "2024-01-10T13:00:00+00:00"
        assert end == "2024-01-10T15:00:00+00:00"

    # The probe frame IS the loaded window (no warmup_start): bars are
    # selected by open timestamp, inclusive of both bounds.
    probe = reads[0][2]
    stamps = list(pd.to_datetime(probe["timestamp"], utc=True))
    assert stamps == list(
        pd.date_range("2024-01-10T13:00:00Z", "2024-01-10T15:00:00Z", freq="1h")
    )

    full = json.loads(result.result_path.read_text(encoding="utf-8"))
    assert full["meta"]["total_bars"] == 3
    job_doc = json.loads(result.spec_path.read_text(encoding="utf-8"))
    assert job_doc["range"] == {
        "from": "2024-01-10T13:00:00Z",
        "to": "2024-01-10T15:00:00Z",
    }


def _write_intrabar_probe_strategy(strategies_dir: Path) -> None:
    strategy_dir = strategies_dir / "intrabar_probe"
    strategy_dir.mkdir(parents=True)
    (strategy_dir / "intrabar_probe.py").write_text(
        "STRATEGY_META = {'name': 'intrabar_probe', 'parameters': {}}\n"
        "import pandas as pd\n"
        "\n"
        "\n"
        "def generate_signals(df, params):\n"
        "    signals = pd.DataFrame(index=df.index)\n"
        "    signals['entries'] = False\n"
        "    signals['exits'] = False\n"
        "    signals['direction'] = 'LONG'\n"
        "    signals['stop_loss'] = pd.NA\n"
        "    signals['tp1'] = pd.NA\n"
        "    signals['tp2'] = pd.NA\n"
        "    signals['tp1_pct'] = pd.NA\n"
        "    signals['tp2_pct'] = pd.NA\n"
        "    signals.loc[0, 'entries'] = True\n"
        "    signals.loc[0, 'stop_loss'] = 95.0\n"
        "    signals.loc[0, 'tp1'] = 105.0\n"
        "    signals.loc[0, 'tp2'] = 999.0\n"
        "    signals.loc[0, 'tp1_pct'] = 0.5\n"
        "    signals.loc[0, 'tp2_pct'] = 0.5\n"
        "    return signals\n",
        encoding="utf-8",
    )


def test_datetime_to_loads_subbars_for_whole_last_base_bar(tmp_path, monkeypatch):
    """``to`` is a base-bar bound: the last included H1 bar owns every M1
    sub-bar through 15:59, even though the window ends at 15:00."""
    data_root = tmp_path / "data"
    strategies_dir = tmp_path / "strategies"
    h1 = pd.DataFrame(
        {
            "timestamp": pd.date_range(
                "2024-01-10T13:00:00Z", periods=3, freq="1h"
            ),
            "open": [100.0, 100.0, 100.0],
            "high": [100.5, 100.5, 106.0],
            "low": [99.5, 99.5, 94.0],
            "close": [100.0, 100.0, 100.0],
            "volume": [1000.0, 1000.0, 1000.0],
            "ask_open": [100.1, 100.1, 100.1],
            "ask_high": [100.6, 100.6, 106.1],
            "ask_low": [99.6, 99.6, 94.1],
            "ask_close": [100.1, 100.1, 100.1],
            "ask_volume": [1000.0, 1000.0, 1000.0],
        }
    )
    m1_rows = []
    for timestamp in pd.date_range(
        # through 16:59: sub-bars past the last included base bar exist in
        # the store, so a load that reaches into the 16:00 bar is visible.
        "2024-01-10T13:00:00Z", periods=240, freq="1min"
    ):
        high = 100.2
        low = 99.8
        if timestamp == pd.Timestamp("2024-01-10T15:20:00Z"):
            high = 106.0
        if timestamp == pd.Timestamp("2024-01-10T15:37:00Z"):
            low = 94.0
        m1_rows.append(
            {
                "timestamp": timestamp,
                "open": 100.0,
                "high": high,
                "low": low,
                "close": 100.0,
                "volume": 10.0,
            }
        )
    m1 = pd.DataFrame(m1_rows)
    ohlcv_store.write_frame(
        data_root, "testsrc", "PARITY", "1h", h1, asset_class="equities"
    )
    ohlcv_store.write_frame(
        data_root, "testsrc", "PARITY", "1m", m1, asset_class="equities"
    )
    sha = manifest_sha256(data_root, "testsrc")
    _write_intrabar_probe_strategy(strategies_dir)

    reads: list[tuple[str, str, str, pd.DataFrame]] = []
    real_read_frame = ohlcv_store.read_frame

    def _spy(entry, **kwargs):
        frame = real_read_frame(entry, **kwargs)
        reads.append(
            (
                entry.timeframe,
                str(kwargs.get("start")),
                str(kwargs.get("end")),
                frame,
            )
        )
        return frame

    captured_intrabar: list[pd.DataFrame | None] = []
    real_trade_engine = native_adapter.TradeEngine

    def _capture_engine(config, *args, **kwargs):
        captured_intrabar.append(kwargs.get("intrabar_data"))
        return real_trade_engine(config, *args, **kwargs)

    monkeypatch.setattr(ohlcv_store, "read_frame", _spy)
    monkeypatch.setattr(native_adapter, "TradeEngine", _capture_engine)

    spec = _spec(
        sha,
        strategy="intrabar_probe",
        timeframes=["H1"],
        modeling_resolution="1m",
        range={"from": "2024-01-10T13:00:00Z", "to": "2024-01-10T15:00:00Z"},
    )
    result = run_job(
        spec,
        tmp_path / "out",
        data_dir=data_root,
        strategies_dir=strategies_dir,
    )

    m1_reads = [read for read in reads if read[0] == "1m"]
    assert len(m1_reads) == 1
    _, m1_start, m1_end, m1_frame = m1_reads[0]
    assert m1_start == "2024-01-10T13:00:00+00:00"
    assert "T" in m1_end
    last_hour = m1_frame[
        pd.to_datetime(m1_frame["timestamp"], utc=True).dt.floor("h")
        == pd.Timestamp("2024-01-10T15:00:00Z")
    ]
    assert len(last_hour) == 60
    assert last_hour["timestamp"].min() == pd.Timestamp(
        "2024-01-10T15:00:00Z"
    )
    assert last_hour["timestamp"].max() == pd.Timestamp(
        "2024-01-10T15:59:00Z"
    )
    # Nothing from the next base bar is loaded (upper bound of the load).
    assert pd.to_datetime(m1_frame["timestamp"], utc=True).max() == pd.Timestamp(
        "2024-01-10T15:59:00Z"
    )

    assert len(captured_intrabar) == 1
    intrabar = captured_intrabar[0]
    assert intrabar is not None
    intrabar_hour = intrabar[
        pd.to_datetime(intrabar["timestamp"], utc=True).dt.floor("h")
        == pd.Timestamp("2024-01-10T15:00:00Z")
    ]
    assert len(intrabar_hour) == 60
    assert intrabar_hour["timestamp"].max() == pd.Timestamp(
        "2024-01-10T15:59:00Z"
    )
    assert pd.to_datetime(intrabar["timestamp"], utc=True).max() == pd.Timestamp(
        "2024-01-10T15:59:00Z"
    )

    from shared.models import BacktestResult

    full = BacktestResult.load(result.result_path)
    assert len(full.trades) == 1
    trade = full.trades[0]
    assert [exit_leg.reason for exit_leg in trade.exits] == ["tp1", "stop_loss"]
    assert trade.exits[0].price == pytest.approx(105.0)
    assert trade.exits[1].price == pytest.approx(95.0)
    assert trade.meta.get("same_bar_priority") is None


def test_midnight_datetime_to_is_an_instant_not_a_day(store):
    """``2024-01-10T00:00:00Z`` is the instant at midnight, not the whole
    Jan 10 date; the canonical payload keeps the two spellings distinct."""
    _data_root, sha = store
    datetime_spec = _spec(
        sha, range={"from": "2024-01-09", "to": "2024-01-10T00:00:00Z"}
    )
    date_spec = _spec(
        sha, range={"from": "2024-01-09", "to": "2024-01-10"}
    )

    assert type(datetime_spec.range.end) is datetime
    assert datetime_spec.range.end == datetime(
        2024, 1, 10, tzinfo=timezone.utc
    )

    datetime_job = expand_jobs(datetime_spec)[0]
    date_job = expand_jobs(date_spec)[0]
    datetime_payload = json.loads(rjob._canonical_job_payload(datetime_job))
    date_payload = json.loads(rjob._canonical_job_payload(date_job))
    assert datetime_payload["range"]["to"] == "2024-01-10 00:00:00+00:00"
    assert date_payload["range"]["to"] == "2024-01-10"
    assert rjob._canonical_job_payload(datetime_job) != rjob._canonical_job_payload(
        date_job
    )


@pytest.mark.parametrize(
    "bound", ["20240101", "2024-W01-1", " 2024-01-01 ", "2024-01-01\t"]
)
def test_range_refuses_non_canonical_date_spellings(store, bound):
    """Date bounds are exactly ``YYYY-MM-DD``; Python's lenient ISO parser
    must not widen the accepted job-spec grammar."""
    _data_root, sha = store
    for key in ("from", "to"):
        range_spec = {"from": "2024-01-01", "to": "2024-12-31", key: bound}
        with pytest.raises(ValidationError):
            _spec(sha, range=range_spec)


def test_datetime_job_identity_hash_and_dir_name_are_pinned():
    """The canonical payload digest feeds both job identity and the result
    directory suffix; pin one datetime spec so a serializer drift cannot
    silently change where results land."""
    spec = _spec(
        "0" * 64,
        range={"from": "2024-01-10T13:00:00Z", "to": "2024-01-10T15:00:00Z"},
    )
    job = expand_jobs(spec)[0]
    canonical = rjob._canonical_job_payload(job)

    assert hashlib.sha256(canonical.encode()).hexdigest() == (
        "cc33d1b181d747f4f9974f26aa4640634e0a5c82ff61456b4237727dbc91eb4c"
    )
    assert json.loads(canonical)["range"] == {
        "from": "2024-01-10 13:00:00+00:00",
        "to": "2024-01-10 15:00:00+00:00",
    }
    assert rjob._job_dir_name(
        job, rjob.resolve_strategy_path(job.strategy)
    ).endswith("__cc33d1b181d747f4")


def test_run_job_datetime_range_reports_elapsed_duration_days(store, tmp_path):
    """``duration_days`` is the elapsed span between the bounds: 50 hours is
    2 whole days, where the parent code could not parse the datetimes and
    reported 0."""
    data_root, sha = store
    spec = _spec(
        sha,
        range={"from": "2024-01-10T13:00:00Z", "to": "2024-01-12T15:00:00Z"},
    )
    result = run_job(spec, tmp_path / "out", data_dir=data_root)

    from shared.models import BacktestResult

    full = BacktestResult.load(result.result_path)
    assert full.meta.duration_days == 2


def test_loss_breaker_expand_refusal_message_exact_text():
    # Mutation survivor on #634: the refusal is matched by substring
    # elsewhere; pin the exact wording so the docs that quote it cannot
    # drift from it.
    assert LOSS_BREAKER_EXPAND_MULTI_SYMBOL_MESSAGE == (
        "rules.loss_breaker on a multi-symbol spec needs symbols_mode: "
        "together: expand mode splits the spec into one-symbol jobs whose "
        "per-symbol breakers each measure against the full initial_capital, "
        "which under-trips once the jobs are combined into a portfolio — a "
        "together job runs the account scope on the shared-equity replay "
        "(#603)"
    )


@pytest.mark.parametrize(
    ("frame", "expected", "absent"),
    [
        (pd.DataFrame(), "has no bars", "single-price"),
        (
            pd.DataFrame({"timestamp": [1], "close": [1.0]}),
            "single-price feed",
            "has no bars",
        ),
    ],
    ids=["empty-window", "single-price"],
)
def test_two_sided_refusal_names_its_cause(monkeypatch, frame, expected, absent):
    """#650 item 4: an empty window and a single-price feed are different
    problems with different fixes, so the refusal names which one it is."""
    job = rjob.JobSpec.model_validate(
        {
            "version": 1,
            "strategy": "s",
            "symbols": ["SYM"],
            "timeframes": ["1d"],
            "range": {"from": "2024-01-01", "to": "2024-02-01"},
            "data": {"source": "testsrc", "manifest_sha": "0" * 64},
            "fills": "bid_ask",
        }
    )
    monkeypatch.setattr(rjob.ohlcv_store, "read_frame", lambda *_a, **_k: frame)

    with pytest.raises(rjob.ManifestMismatchError) as excinfo:
        rjob._require_two_sided_frames(job, [("SYM", object())])

    assert expected in str(excinfo.value)
    assert absent not in str(excinfo.value)
