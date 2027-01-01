"""Backtest job spec and ``run_job`` entry point (#487).

One versioned YAML/JSON description of a backtest — or a *set* of
single-symbol/single-timeframe jobs expanded from a ``symbols`` ×
``timeframes`` × ``params`` matrix — plus the single entry point every
engine and every place a backtest runs (locally, in CI) shares.

Spec shape::

    version: 1
    strategy: intraday_volatility_breakout
    engine: platform                # platform | mt5
    params: {lookback: 20}          # or a list of dicts -> one job per set
    symbols: [EURUSD, XAUUSD]
    timeframes: [M15, H1]
    range: {from: 2022-01-01, to: 2025-12-31}
    data: {source: dukascopy, manifest_sha: <sha256 of manifest.json>}
    fills: bid_ask

``engine: mt5`` validates but :func:`run_job` raises ``NotImplementedError``
until the MT5 path lands with #477. ``params`` as a *list* of dicts is how
optimization grids are expressed: each param set becomes its own job through
the same entry point (the optimizer itself is rewired separately). A
portfolio run is a set of specs — pass several ``--spec`` files — whose
single-job outputs the portfolio code consumes later.

Outputs per job directory: ``trades.parquet``, ``stats.json``,
``result.json`` (full BacktestResult) and ``job.json`` (the resolved
single-job spec). ``summary.json`` at the output root indexes a job set.

CLI::

    python -m runner.job run --spec job.yaml --out DIR [--data-dir DIR]
    python -m runner.job expand --spec job.yaml
    python -m runner.job manifest-sha --source dukascopy [--data-dir DIR]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Final, Iterable, Literal

import pandas as pd
import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from runner.daily_equity import attach_daily_equity
from runner.engines import contract as engine_contract
from runner.engines._shared import frame_has_ask_side
from runner.engines.base import (
    VALID_RESOLUTIONS,
    BacktestConfig,
    ProgressCallback,
    resolve_strategy_parameters,
)
from runner.engines.rules import BacktestRuleSet
from runner.fees import (
    FEE_MODEL_PARAM_KEY,
    FEE_RATE_PARAM_KEYS,
    FEES_PARAM_KEY,
    resolve_fee_model,
)
from runner.run_request import EngineRunRequest, build_engine_run
from runner.slippage import (
    assert_slippage_supported,
    engine_supports_slippage,
    resolve_slippage_model,
)
from runner.stats import merge_canonical_stats
from runner.universe_provenance import (
    MEMBERSHIP_UNDECLARED,
    UNIVERSE_PROVENANCE_KEY,
    universe_provenance,
)
from runner.window_workers import (
    MAX_WORKERS_ARG_HELP,
    check_runs_at_once,
    open_pool,
    runs_at_once,
)
from shared import ohlcv_store
from shared.atomic_io import (
    replace_directory_atomically,
    write_parquet_atomically,
    write_text_atomically,
)
from shared.constants import DATA_DIR, GRID_TIMEFRAME_ALIASES, normalize_timeframe
from shared.models import (
    VALID_TIMEFRAMES,
    BacktestResult,
    StrategyType,
    Trade,
)
from shared.paths import safe_join
from shared.strategy_registry import (
    DEFAULT_STRATEGIES_DIR,
    detect_strategy_type,
    find_strategy_entry,
    is_ignored_strategy_dir_name,
    strategy_slug_for_path,
)

SPEC_VERSION: Final = 1

#: The only fill convention the spec currently accepts: canonical OHLC is the
#: bid series and the native engine fills buys at ask and sells at bid (#472).
#: ``run_job`` ENFORCES it: a job whose loaded frame carries no usable
#: ``ask_*`` quote columns is refused before the engine runs, so a completed
#: job's ``fills: bid_ask`` is the realized basis, never a silent degrade.
#: The per-symbol ``price_basis`` the engine records under
#: ``result.meta.data["slippage"]["models"]`` is copied into ``stats.json``.
FILLS_BID_ASK: Final = "bid_ask"

_ENGINE_PLATFORM: Final = "platform"
_ENGINE_MT5: Final = "mt5"

#: Spec engine name -> engine-registry name. ``platform`` is the platform's
#: single strategy engine, which the registry calls ``native`` (#490).
_ENGINE_REGISTRY_NAMES = {_ENGINE_PLATFORM: "native"}

_MANIFEST_SHA_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
#: Same shape as ``shared.ohlcv_store``'s private component rule: store
#: symbols are canonical names, and a spec symbol must never be able to
#: carry a path separator or ``..`` into an output directory name.
_SAFE_COMPONENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")

_SLIPPAGE_SPEC_VALUES = ("none", "zero", "spread", "bps", "auto")
#: The slippage model names a spec (and the viewer request, #635) accepts.
SlippageModelName = Literal["none", "zero", "spread", "bps", "auto"]
_FEE_MAPPING_KEYS = ("rate", "flat_per_trade")


class JobSpecError(ValueError):
    """A job spec file or spec object failed validation."""


class ManifestMismatchError(JobSpecError):
    """The OHLCV manifest on disk does not match the spec's pinned hash."""


class DatasetContentDriftError(ManifestMismatchError):
    """A dataset file read by the run changed while the engine ran.

    A subclass so every existing ``ManifestMismatchError`` handler still
    catches it, while callers that fall back to an unpinned path can tell
    data drift (the run's inputs moved under it) from a manifest race.
    """


def emit_progress_stdout(percent: float, message: str) -> None:
    """Emit one ``PROGRESS:<percent>:<message>`` line on stdout.

    Shared by ``runner.cli run --progress-stdout`` and ``runner.job_viewer``
    so the viewer's task-log parser sees one wire format (#556).
    """
    print(f"PROGRESS:{percent:.2f}:{message}", flush=True)


def _normalize_spec_timeframe(value: Any) -> str:
    """Accept platform (``15m``), alias (``m15``) and file-token (``M15``) spellings.

    The result must be in the EXECUTION vocabulary (``shared.models``
    ``VALID_TIMEFRAMES``): store-only timeframes like ``mn1`` resolve through
    the file token but cannot drive a backtest, so they are refused here with
    the same outcome ``BacktestConfig`` would produce later.
    """
    text = str(value or "").strip()
    if not text:
        raise ValueError("timeframes entries must be non-empty strings")
    try:
        # File-token spelling first: "M15" -> "15m", "H1" -> "1h", "TICK" -> "tick".
        # Platform spellings like "1h"/"15m" never match the token regex (it
        # requires letters before digits) and fall through.
        candidate = ohlcv_store.platform_timeframe(text)
    except ValueError:
        candidate = ""
    if candidate in VALID_TIMEFRAMES:
        return candidate
    normalized = normalize_timeframe(text)
    if normalized in VALID_TIMEFRAMES:
        return normalized
    aliased = GRID_TIMEFRAME_ALIASES.get(normalized)
    if aliased in VALID_TIMEFRAMES:
        return aliased
    raise ValueError(
        f"Unknown or non-executable timeframe {value!r}; use a platform "
        f"spelling ({', '.join(VALID_TIMEFRAMES)}) or a file token (M15, H1, ...)"
    )


def _normalize_spec_symbol(value: Any) -> str:
    text = str(value or "").strip().upper()
    if not text or not _SAFE_COMPONENT_RE.fullmatch(text) or ".." in text:
        raise ValueError(f"Invalid job spec symbol: {value!r}")
    return text


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            out.append(value)
    return out


def _parse_range_bound_text(value: str, *, alias: str) -> date | datetime:
    """Parse the string form of a range bound: strict date or ISO datetime.

    The returned datetime is not yet checked for its UTC offset; the caller
    ``_parse_range_bound`` applies that check to every datetime bound.
    """
    text = value.strip()
    error = ValueError(
        f"range.{alias} must be an ISO date (YYYY-MM-DD) or a UTC "
        f"datetime (YYYY-MM-DDTHH:MM:SSZ), got {value!r}"
    )
    if _ISO_DATE_RE.fullmatch(text):
        if text != value:
            raise error
        try:
            return date.fromisoformat(text)
        except ValueError as exc:
            raise error from exc
    if not ohlcv_store.bound_has_time(text):
        raise error
    try:
        return datetime.fromisoformat(re.sub(r"[Zz]$", "+00:00", text))
    except ValueError as exc:
        raise error from exc


def _parse_range_bound(value: Any, *, alias: str) -> date | datetime:
    """Validate one ``range.from``/``range.to`` bound (#556).

    A whole date stays a ``date`` — the serialised form, canonical payload
    and job-dir digest of a date-only spec are byte-identical to before.
    Date spellings are exactly ``YYYY-MM-DD``; Python's lenient ISO parser
    also accepts compact, week and padded forms, which are not part of the
    spec grammar. A datetime must be ISO-8601 with an explicit UTC
    designator (``Z`` or ``+00:00``) and is normalised to UTC; naive
    datetimes and non-UTC offsets are refused rather than guessed.
    """
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        return value
    elif isinstance(value, str):
        parsed_text = _parse_range_bound_text(value, alias=alias)
        if not isinstance(parsed_text, datetime):
            return parsed_text
        parsed = parsed_text
    else:
        raise ValueError(
            f"range.{alias} must be an ISO date or UTC datetime, got "
            f"{type(value).__name__}"
        )
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(
            f"range.{alias} datetime {value!r} carries no UTC offset — "
            "sub-day bounds must be UTC (suffix Z or +00:00); naive "
            "datetimes are refused"
        )
    if parsed.utcoffset() != timedelta(0):
        raise ValueError(
            f"range.{alias} datetime {value!r} is not UTC — sub-day bounds "
            "must be written in UTC (suffix Z or +00:00)"
        )
    return parsed.astimezone(timezone.utc)


def _range_bound_instant(bound: date | datetime) -> datetime:
    """The UTC instant a range bound denotes (a whole date is its midnight)."""
    if isinstance(bound, datetime):
        return bound
    return datetime(bound.year, bound.month, bound.day, tzinfo=timezone.utc)


class JobDateRange(BaseModel):
    """The ``range: {from, to}`` block; bounds are inclusive.

    Each bound is either a whole date (``2024-01-01``) or an ISO-8601 UTC
    datetime (``2024-01-01T13:30:00Z`` or ``+00:00``) for the sub-day
    windows the optimizer/walk-forward produce (#556). Bars are selected by
    their open ``timestamp`` within the window — the same convention dates
    already use — so a datetime ``to`` includes the bar that OPENS exactly
    at that instant, and a date ``to`` still covers its whole day
    (end-of-day bound, ``ohlcv_store.parse_date_bound``). A midnight
    datetime is an instant, not a whole day: write ``YYYY-MM-DD`` for a
    full day. Naive datetimes and non-UTC offsets are refused at validation.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    start: date | datetime = Field(alias="from")
    end: date | datetime = Field(alias="to")

    @field_validator("start", "end", mode="before")
    @classmethod
    def _bound_is_iso(cls, value: Any, info: ValidationInfo) -> Any:
        alias = cls.model_fields[info.field_name].alias or info.field_name
        return _parse_range_bound(value, alias=str(alias))

    @model_validator(mode="after")
    def _ordered(self) -> "JobDateRange":
        start_instant = _range_bound_instant(self.start)
        end_instant = _range_bound_instant(self.end)
        # A date-only ``to`` covers its whole day (the F9 end-of-day bound
        # in ``ohlcv_store.parse_date_bound``); a datetime ``to`` is exact.
        # The window must be non-empty: ``attach_daily_equity`` refuses
        # equal bounds, so a range collapsing to a single instant is a
        # spec error here rather than a late crash.
        effective_end = (
            end_instant
            if isinstance(self.end, datetime)
            else end_instant + timedelta(days=1) - timedelta(microseconds=1)
        )
        if start_instant > effective_end:
            raise ValueError(
                f"range.from ({self.start.isoformat()}) must not be after "
                f"range.to ({self.end.isoformat()})"
            )
        if start_instant >= effective_end:
            raise ValueError(
                f"range.from ({self.start.isoformat()}) and range.to "
                f"({self.end.isoformat()}) resolve to the same instant — "
                "the window must be non-empty"
            )
        return self


class JobData(BaseModel):
    """The pinned OHLCV store selection: source plus manifest content hash.

    ``root`` records the data root the pin was taken against (empty means
    "unspecified — legacy specs"). ``run_job`` refuses a spec whose pin
    root does not resolve to the same store it was asked to read, so a
    caller cannot pin store A and run store B.
    """

    model_config = ConfigDict(extra="forbid")

    source: str = Field(min_length=1)
    manifest_sha: str
    root: str = ""

    @field_validator("source")
    @classmethod
    def _source_nonblank(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("data.source must be a non-empty string")
        return text

    @field_validator("manifest_sha")
    @classmethod
    def _sha_is_hex_digest(cls, value: str) -> str:
        text = str(value or "").strip()
        if not _MANIFEST_SHA_RE.fullmatch(text):
            raise ValueError(
                "data.manifest_sha must be the 64-char hex sha256 of the "
                "source's manifest.json (see `python -m runner.job manifest-sha`)"
            )
        return text.lower()


def _fee_number(key: str, raw: Any) -> float:
    if isinstance(raw, bool):
        raise ValueError(f"fees.{key} must be numeric, not boolean")
    try:
        number = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"fees.{key} must be numeric") from exc
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"fees.{key} must be finite and >= 0")
    return number


def _normalize_fees_declaration(fees: Any) -> Any:
    """Canonicalize ``fees``: ``"zero"`` or ``{rate, flat_per_trade}`` floats."""
    if fees is None:
        return None
    if isinstance(fees, str):
        token = fees.strip().lower()
        if token != "zero":
            raise ValueError(
                "fees must be 'zero' or a mapping like "
                "{rate: 0.0005, flat_per_trade: 1.0}"
            )
        return "zero"
    if not isinstance(fees, dict):
        raise ValueError("fees must be 'zero' or a mapping")
    unknown = sorted(set(fees) - set(_FEE_MAPPING_KEYS))
    if unknown:
        raise ValueError(
            f"fees mapping has unknown keys {unknown}; allowed: "
            f"{list(_FEE_MAPPING_KEYS)}"
        )
    normalized = {
        key: _fee_number(key, fees[key])
        for key in _FEE_MAPPING_KEYS
        if fees.get(key) is not None
    }
    if not normalized:
        raise ValueError(
            "fees mapping needs at least one of rate / flat_per_trade"
        )
    return normalized


def _check_slippage_declaration(
    slippage: str | None,
    slippage_bps: float | None,
    slippage_default_bps: float | None = None,
) -> None:
    """Refuse a slippage declaration the engine would refuse at run time.

    Mirrors ``runner.slippage.resolve_slippage_model`` for the spec's cost
    fields, so a contradictory or dead declaration fails at validation
    instead of after the job was dispatched.
    """
    if slippage in {"none", "zero"} and slippage_default_bps is not None:
        raise ValueError(
            "slippage none/zero declares a gross run; slippage_default_bps "
            "would be silently ignored"
        )
    if slippage_bps is not None and slippage_default_bps is not None:
        raise ValueError(
            "slippage_bps fixes the bps for every asset class, so "
            "slippage_default_bps is a dead fallback; drop one of them"
        )
    if slippage in {"none", "zero"} and slippage_bps is not None:
        raise ValueError(
            "slippage none/zero conflicts with slippage_bps: the "
            "parity opt-out cannot carry a fixed-bps cost"
        )
    if slippage == "auto" and slippage_bps is not None:
        raise ValueError(
            "slippage auto conflicts with slippage_bps: auto picks the "
            "per-class model; use slippage: bps to force fixed bps"
        )
    if slippage == "bps" and slippage_bps is None:
        raise ValueError(
            "slippage bps fixes the bps for every asset class, so it must "
            "be declared together with slippage_bps"
        )


class JobSpec(BaseModel):
    """A validated backtest job spec (see module docstring for the shape).

    ``symbols`` × ``timeframes`` × ``params`` form the job matrix:
    ``expand_jobs`` turns the spec into single jobs. ``params`` may be a
    mapping (one param set) or a list of mappings (one job per set — the
    optimization-as-job-set mechanism). Everything else is shared by every
    expanded job.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    version: Literal[1]
    strategy: str = Field(min_length=1)
    engine: Literal["platform", "mt5"] = _ENGINE_PLATFORM
    params: dict[str, Any] | list[dict[str, Any]] = Field(default_factory=dict)
    symbols: list[str] = Field(min_length=1)
    #: ``None``/``"expand"`` keeps the historical matrix semantics: every
    #: symbol becomes its own single-symbol job. ``"together"`` keeps the
    #: symbol list inside ONE job for portfolio-style strategies that trade a
    #: basket in a single engine run (#556). ``"expand"`` is normalized to
    #: ``None`` and excluded from the canonical payload so existing job
    #: digests stay stable — a spec written with ``symbols_mode: "expand"``
    #: round-trips as ``None`` and ``job.json`` shows no ``symbols_mode``.
    symbols_mode: Literal["together"] | None = None
    timeframes: list[str] = Field(min_length=1)
    range: JobDateRange
    #: Optional ISO date before ``range.from`` that extends the loaded data
    #: window for indicator warmup; trading is still gated to
    #: ``range.from``..``range.to`` (same contract as ``runner.cli
    #: --warmup-start``).
    warmup_start: str = ""
    data: JobData
    fills: Literal["bid_ask"] = FILLS_BID_ASK
    initial_capital: float = Field(100_000.0, gt=0)
    risk_per_trade_pct: float | None = Field(None, ge=0.0, le=1.0)
    max_position_exposure_pct: float | None = Field(None, gt=0.0)
    max_leverage: float | None = Field(None, gt=0.0)
    modeling_resolution: str = "open_close"
    #: Signal-exit fill convention (#153/#208). ``None`` leaves the choice to
    #: the shared builder, which declares the engine's default (``next_open``
    #: on native, the only engine since #318); an explicit
    #: value passes through to ``BacktestConfig`` like every other engine knob.
    signal_exit_fill: Literal["next_open", "close"] | None = None
    #: Risk/exit guards the shared engine request carries. ``None`` leaves the
    #: ``EngineRunRequest`` default in place, so old specs keep their digests
    #: and semantics; an explicit value is passed through verbatim (#556).
    allow_fallback_stop: bool | None = None
    reject_missing_stop: bool | None = None
    require_explicit_column_roles: bool | None = None
    fixed_risk_max_total_exposure: float | None = Field(None, gt=0.0, le=1.0)
    fixed_risk_max_positions: int | None = Field(None, ge=1)
    fees: str | dict[str, Any] | None = None
    slippage: SlippageModelName | None = None
    slippage_bps: float | None = Field(None, ge=0.0)
    slippage_default_bps: float | None = Field(None, ge=0.0)
    #: #431 configurable rule set applied by the engine — ``broker_volume``
    #: today (live-parity minimum volume / lot step, or legacy round-up).
    #: ``None`` reproduces legacy behaviour exactly. Shape is validated by
    #: ``BacktestRuleSet``; unknown rule names are rejected.
    rules: BacktestRuleSet | None = None

    @field_validator("strategy")
    @classmethod
    def _strategy_nonblank(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("strategy must be a non-empty string")
        return text

    @field_validator("symbols_mode", mode="before")
    @classmethod
    def _symbols_mode_normalized(cls, value: Any) -> Any:
        if value is None:
            return None
        text = str(value).strip().lower()
        if text in {"", "expand"}:
            return None
        if text == "together":
            return "together"
        raise ValueError("symbols_mode must be 'expand' or 'together'")

    @field_validator("params", mode="before")
    @classmethod
    def _params_shape(cls, value: Any) -> Any:
        if value is None:
            return {}
        if isinstance(value, dict):
            return value
        if isinstance(value, list):
            if not value:
                raise ValueError("params list must contain at least one mapping")
            for index, item in enumerate(value):
                if not isinstance(item, dict):
                    raise ValueError(
                        f"params[{index}] must be a mapping of parameter "
                        "overrides, got "
                        f"{type(item).__name__}"
                    )
            return value
        raise ValueError(
            "params must be a mapping or a list of mappings, got "
            f"{type(value).__name__}"
        )

    @field_validator("warmup_start")
    @classmethod
    def _warmup_start_is_iso_date(cls, value: str) -> str:
        text = str(value or "").strip()
        if not text:
            return ""
        try:
            date.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(
                f"warmup_start must be an ISO date (YYYY-MM-DD), got {value!r}"
            ) from exc
        return text

    @model_validator(mode="after")
    def _warmup_not_after_range_start(self) -> "JobSpec":
        if self.warmup_start:
            warmup_day = date.fromisoformat(self.warmup_start)
            warmup_instant = datetime(
                warmup_day.year,
                warmup_day.month,
                warmup_day.day,
                tzinfo=timezone.utc,
            )
            if warmup_instant > _range_bound_instant(self.range.start):
                raise ValueError(
                    f"warmup_start ({self.warmup_start}) must not be after "
                    f"range.from ({self.range.start.isoformat()})"
                )
        return self

    @field_validator("symbols", mode="before")
    @classmethod
    def _symbols_normalized(cls, value: Any) -> list[str]:
        if not isinstance(value, (list, tuple)) or not value:
            raise ValueError("symbols must be a non-empty list")
        return _dedupe([_normalize_spec_symbol(item) for item in value])

    @field_validator("timeframes", mode="before")
    @classmethod
    def _timeframes_normalized(cls, value: Any) -> list[str]:
        if not isinstance(value, (list, tuple)) or not value:
            raise ValueError("timeframes must be a non-empty list")
        return _dedupe([_normalize_spec_timeframe(item) for item in value])

    @field_validator("modeling_resolution")
    @classmethod
    def _resolution_known(cls, value: str) -> str:
        if value in VALID_RESOLUTIONS:
            return value
        normalized = engine_contract.normalize_intrabar_resolution(value)
        if normalized in VALID_TIMEFRAMES:
            return normalized
        raise ValueError(
            f"Invalid modeling_resolution {value!r}; see VALID_RESOLUTIONS "
            "in runner.engines.base"
        )

    @model_validator(mode="after")
    def _cost_declarations(self) -> "JobSpec":
        self.fees = _normalize_fees_declaration(self.fees)
        _check_slippage_declaration(
            self.slippage, self.slippage_bps, self.slippage_default_bps
        )
        return self

    @model_validator(mode="after")
    def _together_mode_constraints(self) -> "JobSpec":
        if self.symbols_mode != "together":
            return self
        # Basket order is not semantic: sort so [B, A] and [A, B] specs
        # dedupe to one job and one output digest (#556).
        self.symbols = sorted(self.symbols)
        if len(self.symbols) > 1 and (
            self.fixed_risk_max_total_exposure is not None
            or self.fixed_risk_max_positions is not None
        ):
            raise ValueError(
                "symbols_mode 'together' with multiple symbols cannot carry "
                "fixed_risk_max_total_exposure/fixed_risk_max_positions: each "
                "symbol runs its own engine and RiskEngine, and the "
                "shared-equity replay re-scales quantities without "
                "re-imposing an aggregate cap — the declared ceiling would "
                "apply per symbol, not to the basket. Use expand mode or "
                "drop the fixed-risk caps until an account-level cap exists "
                "(#556)."
            )
        return self

    @model_validator(mode="after")
    def _loss_breaker_needs_one_account(self) -> "JobSpec":
        """Refuse ``rules.loss_breaker`` on a multi-symbol EXPAND spec (#603).

        Expansion splits the spec into one-symbol jobs, each running the
        breaker on its standalone curve against the full
        ``initial_capital``. That is exact only while every job stays its
        own account; a spec set is how portfolios are built
        (``optimize_portfolio_job_specs`` combines the jobs' curves), and
        there the per-job breakers under-trip the account (three symbols
        each down 2 % is a 6 % account loss with no trip). ``together``
        keeps the basket in ONE run whose account scope the adapter gates.
        """
        if (
            self.rules is not None
            and self.rules.loss_breaker is not None
            and self.symbols_expand
            and len(self.symbols) > 1
        ):
            raise ValueError(engine_contract.LOSS_BREAKER_EXPAND_MULTI_SYMBOL_MESSAGE)
        return self

    @property
    def param_sets(self) -> list[dict[str, Any]]:
        """The params mappings the spec expands over (one or many)."""
        if isinstance(self.params, list):
            return [dict(item) for item in self.params]
        return [dict(self.params)]

    @property
    def symbols_expand(self) -> bool:
        """True when ``symbols`` form the job matrix (default)."""
        return self.symbols_mode in (None, "expand")

    @property
    def is_single_job(self) -> bool:
        """True when the spec expands to exactly one job."""
        symbol_jobs = 1 if not self.symbols_expand else len(self.symbols)
        return (
            symbol_jobs == 1
            and len(self.timeframes) == 1
            and len(self.param_sets) == 1
        )


def _canonical_job_payload(job: JobSpec) -> str:
    """Deterministic JSON of a single-job spec (dedupe keys and digests).

    Top-level ``None`` values — unset optional fields — are excluded: a spec
    that omits an optional field and one that sets it later must not move
    every existing job's output-dir digest (#566).
    """
    # Excluding ``None`` changed digests once; #565-era job dirs get new names and are recomputed.
    payload = {
        key: value
        for key, value in job.model_dump(mode="python", by_alias=True).items()
        if value is not None
    }
    # ``data.root`` is the machine-local path the pin was taken against: it
    # guards which store ``run_job`` reads, but it is not part of WHAT the
    # job computes (``manifest_sha`` pins the data). Keeping it out of the
    # identity keeps every existing job's digest and dir name stable and
    # makes the same job hash the same on every machine.
    data = payload.get("data")
    if isinstance(data, dict):
        payload["data"] = {key: value for key, value in data.items() if key != "root"}
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def expand_jobs(spec: JobSpec) -> list[JobSpec]:
    """Expand a spec's matrix into single jobs, deterministically ordered.

    Order: params sets (outermost), then symbols, then timeframes. Identical
    ``(symbol(s), timeframe, params)`` combinations are collapsed so a repeated
    entry can never produce two jobs writing the same output directory.
    ``symbols_mode: together`` keeps the whole symbol list inside each job —
    params and timeframes still expand, symbols do not.

    ``model_copy`` runs no validators, so the spec-level
    ``rules.loss_breaker`` expand-mode refusal is re-checked here (defence
    in depth for a spec built without validation). A ``together`` job
    keeps the basket in one multi-symbol ``BacktestConfig``, whose ACCOUNT
    scope (#603) ``NativeAdapter`` evaluates on the shared-equity replay.
    """
    if (
        spec.rules is not None
        and spec.rules.loss_breaker is not None
        and spec.symbols_expand
        and len(spec.symbols) > 1
    ):
        raise ValueError(engine_contract.LOSS_BREAKER_EXPAND_MULTI_SYMBOL_MESSAGE)
    symbol_groups: list[list[str]] = (
        [[symbol] for symbol in spec.symbols]
        if spec.symbols_expand
        else [list(spec.symbols)]
    )
    jobs: list[JobSpec] = []
    seen: set[str] = set()
    for params in spec.param_sets:
        for symbols in symbol_groups:
            for timeframe in spec.timeframes:
                marker = json.dumps(
                    {"symbols": symbols, "timeframe": timeframe, "params": params},
                    sort_keys=True,
                    separators=(",", ":"),
                    default=str,
                )
                if marker in seen:
                    continue
                seen.add(marker)
                jobs.append(
                    spec.model_copy(
                        update={
                            "symbols": list(symbols),
                            "timeframes": [timeframe],
                            "params": dict(params),
                        }
                    )
                )
    return jobs


def expand_job_set(specs: Iterable[JobSpec]) -> list[JobSpec]:
    """The single jobs of several specs, each distinct job once, in run order.

    The first of two identical jobs wins: they would write the same
    content-hashed output directory.
    """
    jobs: dict[str, JobSpec] = {}
    for spec in specs:
        for job in expand_jobs(spec):
            jobs.setdefault(_canonical_job_payload(job), job)
    return list(jobs.values())


# ─── Strategy resolution ─────────────────────────────────────────────────────


@lru_cache(maxsize=256)
def _resolve_strategy_cached(identifier: str, strategies_dir: str) -> Path:
    return _resolve_strategy_uncached(identifier, strategies_dir)


def _resolve_strategy_uncached(identifier: str, strategies_dir: str) -> Path:
    """Resolve a spec ``strategy`` to a file INSIDE the strategies tree.

    Only registry-discovered strategies resolve: a registered slug/alias
    (``find_strategy_entry``) or the ``strategies/<slug>/<slug>.py`` folder
    convention. An arbitrary ``.py`` path is refused on purpose — spec
    content must never name code outside the strategy tree (#541 review:
    a path-valued ``strategy`` is arbitrary code execution once specs are
    written by CI/dispatch inputs under #477).
    """
    root = Path(strategies_dir)
    entry = find_strategy_entry(identifier, root)
    if entry is not None:
        return entry.file_path

    slug = str(identifier or "").strip()
    if (
        slug
        and "/" not in slug
        and "\\" not in slug
        and not is_ignored_strategy_dir_name(slug)
        and _SAFE_COMPONENT_RE.fullmatch(slug)
        and ".." not in slug
    ):
        candidate = root / slug / f"{slug}.py"
        if candidate.is_file():
            return candidate

    raise JobSpecError(
        f"unknown strategy {identifier!r}: not a registered strategy under "
        f"{root} (registry slug/alias or strategies/<slug>/<slug>.py); "
        "arbitrary .py paths are not accepted"
    )


def resolve_strategy_path(
    identifier: str, strategies_dir: str | Path = DEFAULT_STRATEGIES_DIR
) -> Path:
    """Resolve a spec ``strategy`` value to a runnable ``.py`` path."""
    return _resolve_strategy_cached(str(identifier), str(strategies_dir))


# ─── Manifest pinning ────────────────────────────────────────────────────────


def manifest_sha256(data_root: str | Path, source: str) -> str:
    """sha256 hex digest of ``<data_root>/ohlcv/<source>/manifest.json`` bytes.

    This is the value a spec's ``data.manifest_sha`` must carry. What the
    pin covers, precisely: the manifest records, per declared file, the row
    count, first/last timestamps and column list — so the hash changes when
    a dataset is added, removed, re-filed or re-declared with a different
    shape, and when ANY file anywhere in the source changes (the digest
    covers the whole source manifest, not just the spec's symbol and
    timeframe — a refresh of an unrelated symbol invalidates every spec
    pinned to that source). What it does NOT cover: file contents. An
    in-place rewrite that keeps rows, bounds and columns identical — e.g.
    a price correction — hashes the same and passes the pin;
    ``run_job`` additionally fingerprints the dataset files it reads
    (``_dataset_content_pin``) and refuses to persist when they changed
    mid-run. That fingerprint is STAT-BASED (``mtime_ns`` + size), not a
    content hash — best-effort drift detection: a rewrite preserving
    both stat fields (``copystat``/``rsync -a``) is NOT detected. A
    per-byte hash was rejected: it would double the dataset read I/O on
    every cell of a grid.
    """
    path = ohlcv_store.manifest_path(data_root, source)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise JobSpecError(
            f"cannot read OHLCV manifest {path}: {exc}"
        ) from exc
    return hashlib.sha256(raw).hexdigest()


def verify_manifest_pin(
    data_root: str | Path, source: str, manifest_sha: str
) -> None:
    """Fail loudly when the on-disk manifest differs from the spec's pin."""
    actual = manifest_sha256(data_root, source)
    if actual != str(manifest_sha).strip().lower():
        raise ManifestMismatchError(
            f"OHLCV manifest mismatch for source {source!r}: spec pins "
            f"manifest_sha={str(manifest_sha).strip().lower()} but "
            f"{ohlcv_store.manifest_path(data_root, source)} hashes to "
            f"{actual}; re-sync the data or update the spec"
        )


def _dataset_content_pin(
    data_root: Path,
    symbol: str,
    timeframe: str,
    source: str,
    *,
    intrabar_timeframe: str | None = None,
) -> dict[str, tuple[int, int] | None]:
    """Fingerprint of the dataset files a run reads: ``(mtime_ns, size)``
    per parquet segment, keyed by resolved path — the same file list
    ``ohlcv_store.read_frame`` loads (``entry.segments or (entry.path,)``)
    for the base timeframe and, when ``modeling_resolution`` selects one,
    the intrabar timeframe.

    The manifest pin proves the DECLARATION (rows/bounds/columns per
    file); it cannot see an in-place rewrite that keeps that shape —
    e.g. the downloader's ``keep="last"`` re-file of an already-covered
    window. Comparing this fingerprint before and after ``engine.run``
    catches the common case: any rewrite bumps ``mtime_ns`` (and usually
    ``size``), so a dataset that changed mid-run fails the re-verify
    instead of persisting trades computed on drifted data. This is
    STAT-BASED best-effort detection, NOT a content hash — a rewrite
    engineered to preserve ``mtime_ns`` and ``size`` (``copystat``,
    ``rsync -a``) passes; hashing bytes was rejected for doubling the
    dataset read I/O per cell. A file that cannot be stat'ed
    fingerprints as ``None`` — disappearance is itself a change signal.
    """
    pin: dict[str, tuple[int, int] | None] = {}
    candidates = [timeframe]
    if intrabar_timeframe and intrabar_timeframe != timeframe:
        candidates.append(intrabar_timeframe)
    for candidate in candidates:
        try:
            entry = ohlcv_store.find_dataset(
                data_root, symbol, candidate, data_source=source
            )
        except (ValueError, OSError) as exc:
            # Fail closed: skipping would leave this frame unfingerprinted
            # — before/after pins would BOTH lack it, the compare would
            # pass, and an in-place rewrite would go undetected. Only a
            # genuine miss (``entry is None``) is skippable: no dataset
            # means no file to drift. ``JobSpecError``, NOT
            # ``ManifestMismatchError``: this is a STORE fault, not a pin
            # race — grid cells degrade to the unpinned legacy path on the
            # latter, which would let a persistently faulty store turn
            # every routed cell of a grid into a silent unpinned "ok".
            # Failing the cell keeps the degradation loud (and
            # ``_all_cells_failed``/``failed_cells`` then fails the grid).
            raise JobSpecError(
                f"cannot resolve OHLCV dataset for {symbol} {candidate} "
                f"under source {source!r}: {exc}"
            ) from exc
        if entry is None:
            # No dataset resolved for this timeframe — there is no file
            # to fingerprint and the engine's own load will fail loudly.
            continue
        if str(entry.source).strip().lower() != source.strip().lower():
            # ``find_dataset`` matched by asset-class/region and returned
            # a FOREIGN-source entry: the files the engine may read are
            # not covered by the pinned source manifest, and skipping
            # them would leave that frame unfingerprinted — an in-place
            # rewrite would pass the re-verify. Refuse the pin instead,
            # same as the base-timeframe refusal in ``run_job``.
            raise ManifestMismatchError(
                f"OHLCV dataset for {symbol} {candidate} resolved to "
                f"source {entry.source!r}, not pinned source {source!r} "
                "— cannot fingerprint the files the engine reads"
            )
        for path in list(entry.segments) or [entry.path]:
            try:
                stat = path.stat()
                pin[str(path.resolve())] = (stat.st_mtime_ns, stat.st_size)
            except OSError:
                pin[str(path.resolve())] = None
    return pin


def verify_dataset_content_pin(
    before: dict[str, tuple[int, int] | None],
    after: dict[str, tuple[int, int] | None],
    *,
    symbol: str,
    source: str,
) -> None:
    """Fail loudly when a dataset file changed while the engine ran."""
    if before != after:
        changed = sorted(
            path
            for path in set(before) | set(after)
            if before.get(path) != after.get(path)
        )
        raise DatasetContentDriftError(
            f"OHLCV dataset content changed during the run for "
            f"{symbol} under source {source!r}: {changed[:3]} "
            f"(manifest declaration unchanged — an in-place rewrite "
            "bypasses the manifest pin); re-sync the data and re-run"
        )


# ─── Run ─────────────────────────────────────────────────────────────────────


@dataclass
class JobResult:
    """Everything one executed job produced."""

    spec: JobSpec
    directory: Path
    trades_path: Path
    stats_path: Path
    result_path: Path
    spec_path: Path
    stats: dict[str, Any]
    trade_count: int


def _fee_params_from_spec(fees: Any) -> dict[str, Any]:
    """Translate the spec's ``fees`` declaration into engine params (#84)."""
    if fees is None:
        return {}
    if fees == "zero":
        return {"fees": "zero"}
    if isinstance(fees, dict):
        params: dict[str, Any] = {}
        if fees.get("rate") is not None:
            params["fee_rate"] = float(fees["rate"])
        if fees.get("flat_per_trade") is not None:
            params["fee_flat_per_trade"] = float(fees["flat_per_trade"])
        # Fail at the spec boundary like the CLI does, not mid-backtest.
        resolve_fee_model(params)
        return params
    raise JobSpecError(f"unsupported fees declaration: {fees!r}")


#: Engine-param keys a ``fees`` declaration writes, plus the model key the
#: resolver consults first (``runner.fees.resolve_fee_model``): they form
#: ONE group, so a second declaration of any of them is a conflict even
#: when the key names differ. Derived from the resolver's own key set so
#: the two cannot drift apart.
FEE_PARAM_KEYS = frozenset({FEES_PARAM_KEY, *FEE_RATE_PARAM_KEYS, FEE_MODEL_PARAM_KEY})


def cost_engine_params(
    *,
    fees: Any = None,
    slippage: str | None = None,
    slippage_bps: float | None = None,
    slippage_default_bps: float | None = None,
) -> dict[str, Any]:
    """The engine params one set of spec cost declarations resolves to.

    The single definition of the spec cost fields -> engine params mapping:
    ``_engine_parameters`` (the ``run_job`` path) and the viewer's legacy
    ``runner.cli run`` projection (#635, ``--params``) both go through it,
    so a declared cost reaches the engine config identically on either
    path. Validation matches ``JobSpec``: ``fees`` is ``"zero"`` or a
    ``{rate, flat_per_trade}`` mapping of finite non-negative numbers, and a
    slippage model that contradicts ``slippage_bps`` is refused. Returns
    ``{}`` when nothing is declared.
    """
    cost_params: dict[str, Any] = {}
    cost_params.update(_fee_params_from_spec(_normalize_fees_declaration(fees)))
    _check_slippage_declaration(slippage, slippage_bps, slippage_default_bps)
    if slippage is not None:
        cost_params["slippage"] = slippage
    if slippage_bps is not None:
        cost_params["slippage_bps"] = float(slippage_bps)
    if slippage_default_bps is not None:
        cost_params["slippage_default_bps"] = float(slippage_default_bps)
    return cost_params


#: Stand-in asset class for :func:`merge_cost_params`'s resolver check.
_SLIPPAGE_CHECK_ASSET_CLASS = "fx"


def merge_cost_params(
    parameters: dict[str, Any] | None, cost_params: dict[str, Any]
) -> dict[str, Any]:
    """``parameters`` with explicit cost params laid over them (#635).

    ``cost_params`` is :func:`cost_engine_params` output. A cost declared
    both as an explicit field and inside strategy ``parameters`` is
    ambiguous (the engine layers cost keys over parameters, so one would
    silently win): ``ValueError`` instead, even when the values are equal.
    Fee keys conflict as a group (a ``fees`` declaration owns all of
    ``FEE_PARAM_KEYS``), any other key only with itself.
    """
    declared = dict(parameters or {})
    conflicts = {key for key in cost_params if key in declared}
    if cost_params.keys() & FEE_PARAM_KEYS:
        conflicts |= declared.keys() & FEE_PARAM_KEYS
    if conflicts:
        raise ValueError(
            f"cost already set in parameters: {', '.join(sorted(conflicts))}; "
            "declare each cost either as a request field or inside "
            "parameters, not both"
        )
    merged = {**declared, **cost_params}
    if any(key.startswith("slippage") for key in cost_params):
        # A slippage field can also clash with a DIFFERENT slippage key in
        # ``parameters`` (a fallback a fixed bps makes dead, a gross run
        # next to a fallback, ...). Ask the engine's own resolver, so the
        # request is refused exactly when the run would be. Only when a
        # slippage field is set, so a parameters-only request stays
        # untouched. The contradiction checks do not depend on the asset
        # class; any known class stands in for the one resolved at run time
        # so ``auto`` does not trip the unclassified-symbol refusal here.
        resolve_slippage_model(merged, asset_class=_SLIPPAGE_CHECK_ASSET_CLASS)
    return merged


def _engine_parameters(job: JobSpec, strategy_path: Path) -> dict[str, Any]:
    """Strategy defaults + spec params + explicit cost declarations.

    Mirrors ``runner.cli cmd_run``: ``resolve_strategy_parameters`` merges
    ``STRATEGY_META.parameters`` defaults under the spec's ``params``
    overrides, then the engine-level cost keys (fees, slippage) are laid on
    top so a strategy parameter can never silently override a declared cost
    model.
    """
    parameters = resolve_strategy_parameters(
        strategy_path, dict(job.params) if isinstance(job.params, dict) else {}
    )
    cost_params = cost_engine_params(
        fees=job.fees,
        slippage=job.slippage,
        slippage_bps=job.slippage_bps,
        slippage_default_bps=job.slippage_default_bps,
    )
    return {**parameters, **cost_params}


def job_engine_request(
    job: JobSpec, *, strategy_path: Path, data_root: Path
) -> EngineRunRequest:
    """The one definition of "single-job spec -> engine run request" (#556).

    ``run_job`` builds its engine config from this, and so do the optimizer
    and walk-forward window runners (``runner.job_trials``): a window run
    that is expressible as a spec resolves exactly the knobs a spec run
    does. ``job`` must already be a single job (one symbol, one timeframe,
    one params mapping); the caller owns the data-pin and ``fills`` checks
    that precede an engine run.
    """
    return _engine_run_request(
        job, data_root, _engine_parameters(job, strategy_path)
    )


def _engine_run_request(
    job: JobSpec,
    data_root: Path,
    parameters: dict[str, Any],
) -> EngineRunRequest:
    """The ``EngineRunRequest`` one expanded job resolves to.

    Extracted so parity checks (and the viewer dispatch tests, #556) can
    build the spec side's request without running the engine.
    ``symbols_mode: together`` jobs carry every basket member.
    """
    optional_fields = {
        "allow_fallback_stop": job.allow_fallback_stop,
        "reject_missing_stop": job.reject_missing_stop,
        "require_explicit_column_roles": job.require_explicit_column_roles,
        "fixed_risk_max_total_exposure": job.fixed_risk_max_total_exposure,
        "fixed_risk_max_positions": job.fixed_risk_max_positions,
    }
    return EngineRunRequest(
        engine_name=_ENGINE_REGISTRY_NAMES[job.engine],
        strategy_name=job.strategy,
        symbols=tuple(job.symbols),
        timeframe=job.timeframes[0],
        start_date=job.range.start.isoformat(),
        end_date=job.range.end.isoformat(),
        warmup_start=job.warmup_start,
        initial_capital=job.initial_capital,
        risk_per_trade_pct=job.risk_per_trade_pct,
        max_position_exposure_pct=job.max_position_exposure_pct,
        max_leverage=job.max_leverage,
        modeling_resolution=job.modeling_resolution,
        signal_exit_fill=job.signal_exit_fill,
        data_dir=str(data_root),
        data_source=job.data.source,
        parameters=parameters,
        rules=job.rules,
        **{key: value for key, value in optional_fields.items() if value is not None},
    )


def _require_single_job(spec: JobSpec) -> JobSpec:
    jobs = expand_jobs(spec)
    if len(jobs) != 1:
        raise JobSpecError(
            f"run_job requires a spec that expands to exactly one job; this "
            f"spec expands to {len(jobs)}. Use run_jobs (or the CLI) for "
            "job sets."
        )
    return jobs[0]


#: Longest joined symbol token kept verbatim in a job directory name.
_MAX_SYMBOL_TOKEN_CHARS = 120


def _job_dir_name(job: JobSpec, strategy_path: Path) -> str:
    """Deterministic, collision-free output directory name for one job."""
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", strategy_slug_for_path(strategy_path))
    symbol_token = "_".join(job.symbols)
    if len(symbol_token) > _MAX_SYMBOL_TOKEN_CHARS:
        # A large together basket would push the name past NAME_MAX (255)
        # and fail only after the engine ran; the digest stays the
        # uniqueness key, the token just stays readable.
        symbol_token = f"{job.symbols[0]}_and_{len(job.symbols) - 1}_more"
    timeframe_token = ohlcv_store.tf_token(job.timeframes[0])
    digest = hashlib.sha256(_canonical_job_payload(job).encode("utf-8")).hexdigest()[:16]
    return f"{slug}__{symbol_token}__{timeframe_token}__{digest}"


def _trades_frame(trades: list[Trade]) -> pd.DataFrame:
    """One row per trade: entry/exit time, side, prices, size, PnL.

    ``exit_price`` is the quantity-weighted mean of the trade's exit legs and
    ``exit_time`` its last exit — partial exits (TP ladders) collapse to the
    aggregate row; the full per-leg detail stays in ``result.json``.
    """
    columns = [
        "trade_id",
        "symbol",
        "direction",
        "entry_time",
        "entry_price",
        "quantity",
        "exit_time",
        "exit_price",
        "exit_count",
        "pnl",
        "net_pnl",
        "fees",
        "exit_reason",
        "holding_bars",
    ]
    rows: list[dict[str, Any]] = []
    for trade in trades:
        if not trade.exits:
            raise JobSpecError(
                f"trade {trade.id} has no exits; cannot write trades.parquet"
            )
        exit_quantity = sum(exit_.quantity for exit_ in trade.exits)
        if exit_quantity > 0:
            exit_price = (
                sum(exit_.price * exit_.quantity for exit_ in trade.exits)
                / exit_quantity
            )
        else:
            exit_price = trade.exits[-1].price
        try:
            exit_time = trade.last_exit_time
        except ValueError as exc:
            raise JobSpecError(str(exc)) from exc
        rows.append(
            {
                "trade_id": trade.id,
                "symbol": trade.symbol,
                "direction": trade.direction,
                "entry_time": trade.entry_time,
                "entry_price": trade.entry_price,
                "quantity": trade.quantity,
                "exit_time": exit_time,
                "exit_price": exit_price,
                "exit_count": len(trade.exits),
                "pnl": trade.pnl,
                "net_pnl": trade.net_pnl,
                "fees": trade.fees,
                "exit_reason": trade.exit_reason
                or trade.exits[-1].reason,
                "holding_bars": trade.holding_bars,
            }
        )
    frame = pd.DataFrame(rows, columns=columns)
    for column in ("entry_time", "exit_time"):
        frame[column] = pd.to_datetime(frame[column], utc=True, errors="coerce")
    return frame


def annotate_job_result(
    result: BacktestResult,
    job: JobSpec,
    config: BacktestConfig,
    data_root: Path,
    engine_name: str,
    strategy_path: Path,
    strategies_dir: Path,
) -> None:
    """The same persisted-meta contract ``runner.cli cmd_run`` writes.

    ``execution_context`` is load-bearing for stats: ``compute_stats`` reads
    it (with ``meta.data`` fallbacks) to resolve the venue calendar behind
    Sharpe/Sortino annualization, so a job result that skipped it would
    publish ratios computed under a different convention than a CLI run.
    """
    result.meta.data["pnl_basis"] = {
        "pnl": "gross",
        "net_pnl": "net_after_fees",
        # The engine's capability, not what was applied: see meta.data["slippage"].
        "slippage_embedded": engine_supports_slippage(engine_name),
    }
    result.meta.data.setdefault(
        "slippage",
        {
            "models": {},
            "note": (
                f"engine '{engine_name}' does not apply a slippage model "
                "(#130 scope: native)"
            ),
        },
    )
    result.meta.data["risk_config"] = {
        "risk_per_trade_pct": config.risk_per_trade_pct,
        "max_position_exposure_pct": config.max_position_exposure_pct,
        "max_leverage": config.max_leverage,
        "modeling_resolution": config.modeling_resolution,
        "signal_exit_fill": config.signal_exit_fill,
        "warmup_start": config.warmup_start,
        # ``max_position_exposure_pct`` is a PER-POSITION notional ceiling
        # on every engine (docs/sizing-semantics.md; the native engine caps
        # each order at equity x value / price and bounds it by
        # ``max_leverage``). The aggregate open-risk ceiling is the separate
        # ``RiskConfig.max_total_exposure``. The earlier
        # "aggregate_open_risk" label for native was stale from before the
        # #355/#387 leverage rework — corrected here and in ``runner.cli``.
        "max_position_exposure_semantics": "per_position_notional",
    }
    result.meta.data["execution_context"] = {
        "engine": engine_name,
        "data_dir": str(data_root),
        "data_source": config.data_source,
        "symbols": list(config.symbols),
        "timeframe": config.timeframe,
        "initial_capital": float(config.initial_capital),
        "risk_config": dict(result.meta.data["risk_config"]),
    }
    # The full resolved single-job spec travels with the artifact so a reader
    # never has to guess which manifest hash, params or fills produced it.
    result.meta.data["job_spec"] = job.model_dump(mode="json", by_alias=True)
    result.meta.data[UNIVERSE_PROVENANCE_KEY] = universe_provenance(
        symbols=list(config.symbols),
        provider="job-spec",
        as_of=None,
        membership=MEMBERSHIP_UNDECLARED,
        point_in_time_source="",
        resolved_at=datetime.now(timezone.utc),
        window_start=job.range.start.isoformat(),
        window_end=job.range.end.isoformat(),
    )
    # ``strategy`` in the spec may be a registry slug; record the resolved
    # file so the artifact names the exact code that ran — path AND content
    # hash, so an edited strategy cannot pass as the same pinned run.
    result.meta.data["job_spec"]["strategy_path"] = str(strategy_path)
    # S8707: confine the read to the strategies tree before hashing — the
    # resolved path already comes from registry/folder-convention lookup,
    # and safe_join re-proves containment (and resolves symlinks) at the
    # filesystem sink.
    contained_strategy = safe_join(
        strategies_dir,
        strategy_path.resolve(),
        allow_absolute=True,
        allow_base=True,
    )
    result.meta.data["job_spec"]["strategy_sha256"] = hashlib.sha256(
        contained_strategy.read_bytes()
    ).hexdigest()
    # The manifest pin covers the manifest DECLARATION (row counts, first/
    # last bounds, columns — see ``manifest_sha256``), not file contents:
    # an in-place rewrite that keeps the declared shape hashes the same.
    # Record that on the artifact so no reader mistakes ``data.manifest_sha``
    # for a content hash.
    result.meta.data["job_spec"]["manifest_sha_scope"] = (
        "manifest declaration only (row counts, bounds, columns); "
        "not a file-content hash — drift detection is a stat-based "
        "(mtime+size) best-effort fingerprint, not byte-identical proof "
        "(a rewrite preserving mtime+size, e.g. copystat/rsync -a, evades it)"
    )


def _record_price_basis(result: BacktestResult) -> None:
    """Copy the engine's realized per-symbol ``price_basis`` into stats.json.

    The engine records it under ``meta.data["slippage"]["models"]``; stats
    consumers (and ``summary.json``, which indexes ``result.stats``) must
    see the realized fill basis without digging through result meta. With
    ``fills: bid_ask`` enforced upstream this is always ``"bid_ask"`` for a
    completed job — the record exists so the claim is verifiable, not
    assumed.
    """
    models = (result.meta.data.get("slippage") or {}).get("models") or {}
    basis = {
        str(symbol): model.get("price_basis")
        for symbol, model in models.items()
        if isinstance(model, dict)
    }
    basis = {symbol: value for symbol, value in basis.items() if value}
    if basis:
        result.stats["price_basis"] = basis


def _resolve_job_dataset_entries(
    job: JobSpec, data_root: Path
) -> list[tuple[str, ohlcv_store.DatasetEntry]]:
    """Resolve and source-check the store entry for every job symbol.

    Fails before the engine loads bars when the pinned manifest declares no
    dataset for a symbol/timeframe under the pinned source — the engine
    would fail too, but with a less precise message. ``symbols_mode:
    together`` jobs probe each basket member; expand-mode jobs probe their
    single symbol exactly as before.
    """
    timeframe = job.timeframes[0]
    entries: list[tuple[str, ohlcv_store.DatasetEntry]] = []
    for symbol in job.symbols:
        entry = ohlcv_store.find_dataset(
            data_root, symbol, timeframe, data_source=job.data.source
        )
        if entry is None:
            raise JobSpecError(
                f"no {symbol}/{timeframe} dataset under source "
                f"{job.data.source!r} in {ohlcv_store.store_root(data_root)}; "
                "the spec's data pin does not cover this run"
            )
        # ``find_dataset``'s data_source filter also matches asset class and
        # region, not only the source name — but the manifest pin was verified
        # against ``ohlcv/<data.source>``, so the dataset actually read must
        # come from that same source directory or the pin proves nothing.
        if str(entry.source).strip().lower() != job.data.source.strip().lower():
            # ManifestMismatchError, not JobSpecError: this is a PIN failure,
            # and grid cells degrade to the legacy path on exactly that
            # exception — a JobSpecError would become a hard cell failure
            # where the intrabar foreign-source refusal in
            # ``_dataset_content_pin`` falls back.
            raise ManifestMismatchError(
                f"data.source {job.data.source!r} resolved {symbol} to a "
                f"dataset under source {entry.source!r} (via asset-class/"
                "region match) — not pinned source data; the manifest pin "
                "only covers the named source, refusing to run unpinned data"
            )
        entries.append((symbol, entry))
    return entries


def _require_two_sided_frames(
    job: JobSpec,
    entries: list[tuple[str, ohlcv_store.DatasetEntry]],
) -> None:
    """Refuse ``fills: bid_ask`` when a job frame carries no usable ask side.

    ``fills: bid_ask`` is a contract, not a hope: the spec declares buys
    fill at ask and sells at bid, which is only true when the loaded frame
    is two-sided. Probe the exact frame the engine will load (same store
    entry, same window) for every symbol and refuse BEFORE engine work when
    any is empty or carries no usable ask_* quote columns — a silent degrade to
    bid == ask would publish bid_ask-labelled outputs for single-price fills.
    """
    if job.fills != FILLS_BID_ASK:
        return
    timeframe = job.timeframes[0]
    for symbol, entry in entries:
        probe = ohlcv_store.read_frame(
            entry,
            start=job.range.start.isoformat(),
            end=job.range.end.isoformat(),
        )
        if probe.empty or not frame_has_ask_side(probe):
            # ``ManifestMismatchError`` (a ``JobSpecError``) so grid cells
            # fall back to the legacy path on this data-shape race too —
            # the spec contract is unhonourable for THIS data, not wrong.
            # The two causes get their own message (#650): an empty window
            # is missing data, a frame without ask_* is a single-price feed.
            cause = (
                "the probed window has no bars (missing data for this range)"
                if probe.empty
                else "the probed window carries no usable ask_* quote "
                "columns (single-price feed)"
            )
            raise ManifestMismatchError(
                f"fills: bid_ask requires a two-sided frame for "
                f"{symbol}/{timeframe} under source {job.data.source!r}, but "
                f"{cause}. Point data.source at a two-sided store or fix the "
                "dataset; run_job does not degrade fills silently."
            )


def run_job(
    spec: JobSpec,
    out_dir: str | Path,
    *,
    data_dir: str | Path = "",
    strategies_dir: str | Path = DEFAULT_STRATEGIES_DIR,
    progress_callback: ProgressCallback | None = None,
    keep_indicators: bool = False,
) -> JobResult:
    """Run ONE expanded job spec and write ``trades.parquet`` + ``stats.json``.

    ``spec`` may be any :class:`JobSpec`; it must expand to exactly one job
    (single symbol, single timeframe, single params mapping) — use
    :func:`run_jobs` for matrices and job sets. Data is read only through
    ``shared.ohlcv_store`` under ``data_dir`` (default ``DATA_DIR``), and the
    source's ``manifest.json`` must hash to ``spec.data.manifest_sha`` before
    any engine work starts.

    ``progress_callback``, when given, is forwarded to ``engine.run`` and
    receives ``(percent, message)`` updates; the viewer's child process
    passes :func:`emit_progress_stdout` so its task log sees ``PROGRESS:``
    lines.

    ``keep_indicators`` writes the strategy's indicator series into
    ``result.json``. It changes nothing the job computes, so it is an argument
    and not part of the spec.
    """
    job = _require_single_job(spec)
    if job.engine == _ENGINE_MT5:
        raise NotImplementedError(
            "run_job does not implement engine 'mt5' yet: the MT5 output "
            "converter and the mt5 parity path land with #477. Use "
            "engine: platform for platform backtests."
        )

    data_root = Path(data_dir) if str(data_dir or "").strip() else DATA_DIR
    pinned_root = str(job.data.root or "").strip()
    if pinned_root and Path(pinned_root).resolve() != data_root.resolve():
        # The manifest pin was taken against a different store than the
        # one this run would read — running anyway would publish "ok"
        # results on data the pin never proved. JobSpecError, NOT
        # ManifestMismatchError: this is a caller bug, and grid cells
        # degrade to the unpinned legacy path on the latter — exactly the
        # silent divergence the pin exists to prevent.
        raise JobSpecError(
            f"spec.data.root {pinned_root!r} does not resolve to the data "
            f"root {data_root} this run uses — the manifest pin covers a "
            "different store; refusing to run"
        )
    verify_manifest_pin(data_root, job.data.source, job.data.manifest_sha)

    entries = _resolve_job_dataset_entries(job, data_root)

    # Content fingerprint of the exact files the engine is about to read
    # (base + intrabar datasets, every basket member). The manifest pin
    # covers the declaration only; an in-place rewrite that keeps
    # rows/bounds/columns identical passes it, so the post-run re-verify
    # below also compares these.
    timeframe = job.timeframes[0]
    intrabar_tf = engine_contract.resolve_intrabar_timeframe(
        timeframe, job.modeling_resolution
    )
    content_pins = {
        symbol: _dataset_content_pin(
            data_root,
            symbol,
            timeframe,
            job.data.source,
            intrabar_timeframe=intrabar_tf,
        )
        for symbol, _entry in entries
    }

    _require_two_sided_frames(job, entries)

    strategy_path = resolve_strategy_path(job.strategy, strategies_dir)
    strategy_type = detect_strategy_type(strategy_path, strategy_path.parent)
    if strategy_type == StrategyType.SIGNAL_PROCESSOR:
        raise JobSpecError(
            f"strategy {strategy_path} is a signal_processor; job specs run "
            "market_data strategies only (same restriction as runner.cli run)"
        )

    request = replace(
        job_engine_request(job, strategy_path=strategy_path, data_root=data_root),
        keep_indicators=keep_indicators,
    )
    parameters = dict(request.parameters)
    engine, config = build_engine_run(request)
    assert_slippage_supported(engine, parameters)
    errors = engine.validate_config(config)
    if errors:
        raise JobSpecError("; ".join(errors))

    result = engine.run(
        config, str(strategy_path), progress_callback=progress_callback
    )
    # The pre-run pin above only proves the manifest at spec start; a
    # sibling grid cell's auto-download can rewrite it while the engine
    # reads frames. Re-verify before persisting so a drifted run fails
    # loudly (grid cells fall back to the unpinned legacy path) instead
    # of saving trades computed on partially rewritten data.
    verify_manifest_pin(data_root, job.data.source, job.data.manifest_sha)
    for symbol, pinned in content_pins.items():
        verify_dataset_content_pin(
            pinned,
            _dataset_content_pin(
                data_root,
                symbol,
                timeframe,
                job.data.source,
                intrabar_timeframe=intrabar_tf,
            ),
            symbol=symbol,
            source=job.data.source,
        )
    annotate_job_result(
        result, job, config, data_root, engine.name, strategy_path,
        Path(strategies_dir),
    )
    attach_daily_equity(
        result,
        start=job.range.start.isoformat(),
        end=job.range.end.isoformat(),
    )
    merge_canonical_stats(result)
    _record_price_basis(result)

    directory = Path(out_dir) / _job_dir_name(job, strategy_path)

    def _write_outputs(staging: Path) -> None:
        write_parquet_atomically(
            staging / "trades.parquet", _trades_frame(result.trades)
        )
        write_text_atomically(
            staging / "stats.json",
            json.dumps(result.stats, indent=2, sort_keys=True) + "\n",
        )
        result.save(staging / "result.json")
        write_text_atomically(
            staging / "job.json",
            job.model_dump_json(by_alias=True, indent=2) + "\n",
        )

    # The four outputs only make sense together: stage them and swap the
    # whole directory in, so a run killed mid-write never leaves new files
    # over an older generation's (#671).
    replace_directory_atomically(directory, _write_outputs)
    trades_path = directory / "trades.parquet"
    stats_path = directory / "stats.json"
    result_path = directory / "result.json"
    spec_path = directory / "job.json"

    return JobResult(
        spec=job,
        directory=directory,
        trades_path=trades_path,
        stats_path=stats_path,
        result_path=result_path,
        spec_path=spec_path,
        stats=dict(result.stats),
        trade_count=len(result.trades),
    )


def failed_job_entry(job: JobSpec, error: str) -> dict[str, Any]:
    """One ``failed_jobs`` entry of ``summary.json``."""
    return {
        "status": "failed",
        "strategy": job.strategy,
        "symbol": job.symbols[0],
        "symbols": list(job.symbols),
        "timeframe": job.timeframes[0],
        "engine": job.engine,
        "fills": job.fills,
        "params": job.params,
        "error": error,
    }


def _summary_payload(
    results: list[JobResult], *, failure: dict[str, Any] | None = None
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "run_status": "failed" if failure is not None else "completed",
        "jobs": [
            {
                "directory": result.directory.name,
                "strategy": result.spec.strategy,
                "symbol": result.spec.symbols[0],
                "symbols": list(result.spec.symbols),
                "timeframe": result.spec.timeframes[0],
                "engine": result.spec.engine,
                "fills": result.spec.fills,
                "price_basis": result.stats.get("price_basis"),
                "trade_count": result.trade_count,
                "stats": result.stats,
            }
            for result in results
        ],
    }
    if failure is not None:
        error = failure["error"]
        payload["failed_jobs"] = [
            failed_job_entry(failure["job"], f"{type(error).__name__}: {error}")
        ]
    return payload


@dataclass(frozen=True)
class _JobRun:
    """One job of a set for a :class:`RunPool`; it writes its own directory."""

    job: JobSpec
    out_dir: str | Path
    data_dir: str | Path
    strategies_dir: str | Path

    def measure(self) -> JobResult:
        return run_job(
            self.job,
            self.out_dir,
            data_dir=self.data_dir,
            strategies_dir=self.strategies_dir,
        )


@ohlcv_store.frames_kept()
def run_jobs(
    specs: JobSpec | Iterable[JobSpec],
    out_dir: str | Path,
    *,
    data_dir: str | Path = "",
    strategies_dir: str | Path = DEFAULT_STRATEGIES_DIR,
    max_workers: int = 1,
) -> list[JobResult]:
    """Expand and run a spec or a set of specs through :func:`run_job`.

    This is the job-set entry point: optimization grids (``params`` lists)
    and portfolios (several specs) are just more single jobs on the same
    path. Writes ``summary.json`` into ``out_dir`` indexing every job.

    Jobs are deduplicated on their full canonical payload across ALL input
    specs: two specs expanding to an identical single job would otherwise
    run twice into the same content-hashed output directory. The first
    failure aborts the set (fail-fast, same as before), but ``summary.json``
    is still written — in a ``finally`` — recording the jobs that succeeded
    and the one that failed, so a partial result tree is never left
    unindexed.

    ``max_workers`` jobs run at the same time, in worker processes
    (:mod:`runner.window_workers`). Results and files are the same. After a
    failure no further job is begun; later jobs that were already running are
    finished and indexed too.
    """
    check_runs_at_once(max_workers)
    spec_list = [specs] if isinstance(specs, JobSpec) else list(specs)
    if not spec_list:
        raise JobSpecError("run_jobs requires at least one spec")
    jobs = expand_job_set(spec_list)
    results: list[JobResult] = []
    failure: dict[str, Any] | None = None
    try:
        with open_pool(max_workers, len(jobs)) as pool:
            pending = pool.start(
                [_JobRun(job, out_dir, data_dir, strategies_dir) for job in jobs]
            )
            for index, job in enumerate(jobs):
                try:
                    results.append(pending[index].outcome())
                except BaseException as exc:  # except-kind: propagate - recorded, re-raised
                    failure = {"job": job, "error": exc}
                    if isinstance(exc, Exception):
                        # Last first: no worker begins one while another is waited for.
                        later = [run.outcome_if_begun() for run in reversed(pending[index + 1 :])]
                        results.extend(result for result in reversed(later) if result is not None)
                    raise
    finally:
        out_path = Path(out_dir)
        out_path.mkdir(parents=True, exist_ok=True)
        write_text_atomically(
            out_path / "summary.json",
            json.dumps(
                _summary_payload(results, failure=failure),
                indent=2,
                sort_keys=True,
            )
            + "\n",
        )
    return results


# ─── Spec loading ────────────────────────────────────────────────────────────


def load_spec(path: str | Path) -> JobSpec:
    """Load and validate a YAML or JSON job spec file."""
    spec_path = Path(path)
    try:
        text = spec_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise JobSpecError(f"cannot read job spec {spec_path}: {exc}") from exc
    try:
        if spec_path.suffix.lower() == ".json":
            payload = json.loads(text)
        else:
            payload = yaml.safe_load(text)
    except (json.JSONDecodeError, yaml.YAMLError) as exc:
        raise JobSpecError(f"job spec {spec_path} is not valid YAML/JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise JobSpecError(
            f"job spec {spec_path} must be a mapping at the top level, got "
            f"{type(payload).__name__}"
        )
    try:
        return JobSpec.model_validate(payload)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors()
        )
        raise JobSpecError(f"invalid job spec {spec_path}: {details}") from exc


# ─── CLI ─────────────────────────────────────────────────────────────────────


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m runner.job",
        description="Run versioned backtest job specs (issue #487).",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_p = subparsers.add_parser(
        "run", help="Run one or more job specs into an output directory"
    )
    run_p.add_argument(
        "--spec",
        "-s",
        action="append",
        required=True,
        help="Job spec YAML/JSON path; repeat to run a job set",
    )
    run_p.add_argument("--out", "-o", required=True, help="Output directory")
    run_p.add_argument(
        "--data-dir",
        default="",
        help="OHLCV data root override (default: DATA_DIR)",
    )
    run_p.add_argument(
        "--strategies-dir",
        default=str(DEFAULT_STRATEGIES_DIR),
        help="Strategies root for name resolution (default: ./strategies)",
    )
    run_p.add_argument("--max-workers", type=int, default=None, help=MAX_WORKERS_ARG_HELP)

    expand_p = subparsers.add_parser(
        "expand", help="Print the single jobs a spec expands to (JSON)"
    )
    expand_p.add_argument("--spec", "-s", required=True, help="Job spec path")

    sha_p = subparsers.add_parser(
        "manifest-sha",
        help="Print the manifest_sha a spec's data block must pin",
    )
    sha_p.add_argument("--source", required=True, help="OHLCV source name")
    sha_p.add_argument(
        "--data-dir", default="", help="OHLCV data root override (default: DATA_DIR)"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "run":
            specs = [load_spec(path) for path in args.spec]
            results = run_jobs(
                specs,
                args.out,
                data_dir=args.data_dir,
                strategies_dir=args.strategies_dir,
                max_workers=runs_at_once(args.max_workers),
            )
            print(
                json.dumps(
                    [
                        {
                            "directory": str(result.directory),
                            "trades": result.trade_count,
                            "stats": str(result.stats_path),
                        }
                        for result in results
                    ],
                    indent=2,
                )
            )
            return 0
        if args.command == "expand":
            spec = load_spec(args.spec)
            jobs = expand_jobs(spec)
            print(
                json.dumps(
                    [job.model_dump(mode="json", by_alias=True) for job in jobs],
                    indent=2,
                )
            )
            return 0
        if args.command == "manifest-sha":
            data_root = Path(args.data_dir) if args.data_dir else DATA_DIR
            print(manifest_sha256(data_root, args.source))
            return 0
    except (ValueError, NotImplementedError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 2  # pragma: no cover - argparse guarantees a command


if __name__ == "__main__":
    # Not this copy of the module: a worker process loads the runs it is handed
    # by their module's name, which here would be ``__main__``.
    from runner.job import main as run_main

    raise SystemExit(run_main())
