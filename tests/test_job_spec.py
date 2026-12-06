"""Tests for the backtest job spec and ``run_job`` entry point (#487)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pandas as pd
import pytest
import yaml
from pydantic import ValidationError

import runner.job as rjob
from runner.daily_equity import attach_daily_equity
from runner.engines.base import BacktestConfig, resolve_strategy_parameters
from runner.engines.contract import LOSS_BREAKER_SINGLE_SYMBOL_MESSAGE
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


def _deterministic_ohlcv(periods: int = 1500) -> pd.DataFrame:
    """Oscillating closes -> repeated SMA crossovers (same shape as the
    engine-contract fixture, sized for an hourly job-spec run)."""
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


def _deterministic_two_sided_ohlcv(periods: int = 1500) -> pd.DataFrame:
    """The same price path as ``_deterministic_ohlcv`` on the BID side, with
    ``ask_*`` quotes half a spread above — the Dukascopy-style two-sided
    layout ``fills: bid_ask`` requires."""
    bid = _deterministic_ohlcv(periods)
    spread = 0.02
    frame = pd.DataFrame(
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
    return frame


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
    ohlcv_store.write_frame(
        tmp_path,
        "testsrc",
        "PARITY",
        "1h",
        _deterministic_ohlcv(),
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


def test_loss_breaker_rule_is_refused_on_a_multi_symbol_spec(store):
    # #431/#603: `expand_jobs` splits a spec into ONE-symbol jobs, so the
    # adapter's `len(config.symbols) > 1` refusal never fires on the job
    # path — a 2-symbol `rules.loss_breaker` spec would silently run each
    # symbol's breaker on its own curve against the FULL capital (the
    # portfolio under-trip the refusal exists to prevent). The spec
    # boundary must refuse it, before any job is expanded or run.
    _data_root, sha = store
    payload = _spec_payload(
        sha,
        symbols=["PARITY", "OTHER"],
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
    )
    with pytest.raises(ValidationError, match=r"loss_breaker.*single-symbol"):
        JobSpec.model_validate(payload)


def test_loss_breaker_rule_is_refused_even_when_disabled_on_a_multi_symbol_spec(store):
    # An `enabled: false` block still observes one per-symbol series and
    # still reports per-symbol trip counters, so it is refused on a
    # multi-symbol spec exactly like the armed rule.
    _data_root, sha = store
    payload = _spec_payload(
        sha,
        symbols=["PARITY", "OTHER"],
        rules={"loss_breaker": {"enabled": False}},
    )
    with pytest.raises(ValidationError, match=r"loss_breaker.*single-symbol"):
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


def test_load_spec_refuses_a_multi_symbol_loss_breaker(store, tmp_path):
    # The production path a caller actually takes — a YAML spec file through
    # ``load_spec`` — refuses the multi-symbol ``rules.loss_breaker`` spec
    # with the reason in the error, not silently as expanded per-symbol
    # jobs (the portfolio under-trip #431/#603 tracks).
    _data_root, sha = store
    payload = _spec_payload(
        sha,
        symbols=["PARITY", "OTHER"],
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
    )
    spec_path = tmp_path / "multi_symbol_breaker.yaml"
    spec_path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    with pytest.raises(JobSpecError, match=r"loss_breaker.*single-symbol"):
        load_spec(spec_path)


def test_every_seam_raises_the_same_single_symbol_message(store, tmp_path):
    # One message at all FOUR seams. The spec boundary and ``expand_jobs``
    # each carried their own inline copy and drifted from the adapter's
    # constant ("per-symbol jobs" vs "per-symbol engines"); each copy read
    # fine alone, so only a caller refused at two seams in one run would
    # notice the words change. The message now lives in
    # ``runner.engines.contract`` and every seam raises that one string.
    _data_root, sha = store
    payload = _spec_payload(
        sha,
        symbols=["PARITY", "OTHER"],
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
    )
    with pytest.raises(ValidationError) as spec_error:
        JobSpec.model_validate(payload)
    assert LOSS_BREAKER_SINGLE_SYMBOL_MESSAGE in str(spec_error.value)

    # ``expand_jobs`` checks the copy it builds (``model_copy`` runs no
    # validators), so widen one and refuse at the second seam.
    spec = _spec(
        sha,
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
    )
    widened = spec.model_copy(update={"symbols": ["PARITY", "OTHER"]})
    with pytest.raises(ValueError) as expand_error:
        expand_jobs(widened)
    assert str(expand_error.value) == LOSS_BREAKER_SINGLE_SYMBOL_MESSAGE

    config = BacktestConfig(
        strategy_name="two_symbol_decline",
        symbols=["AAA", "BBB"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-03",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
    )
    adapter = NativeAdapter()
    assert adapter.validate_config(config) == [LOSS_BREAKER_SINGLE_SYMBOL_MESSAGE]
    with pytest.raises(ValueError) as run_error:
        adapter.run(config, "unused_strategy.py")
    assert str(run_error.value) == LOSS_BREAKER_SINGLE_SYMBOL_MESSAGE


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
    ohlcv_store.write_frame(
        data_root,
        "testsrc",
        "PARITY2",
        "1h",
        _deterministic_ohlcv(),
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
    from runner.engines.contract import default_signal_exit_fill_for_engine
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
        signal_exit_fill=default_signal_exit_fill_for_engine(engine.name),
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
