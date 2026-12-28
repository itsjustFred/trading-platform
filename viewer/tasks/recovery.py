"""Task-recovery spec parsing and interrupted-task resume dispatch.

Moved out of ``viewer/main.py`` (improvement-run proposal S07), with a few
fail-closed validation tightenings disclosed in the PR body. The public names
below are the module's interface.

Every collaborator that used to be a ``viewer.main`` global is resolved on
``viewer.http_helpers`` at call time (``_helpers().<name>``) or on
``viewer.routers.backtests`` (``_backtests().<name>``), so monkeypatching
those modules propagates exactly as patching ``viewer.main`` did before the
move. The lookups must only run inside functions — never at module level,
where the lazy import would hit a partially initialized module.
"""

from __future__ import annotations

import math
import re
import sys
from typing import TYPE_CHECKING, Any, Literal

import pandas as pd
from pydantic import BaseModel, ConfigDict, ValidationError, field_validator
from pydantic import Field as PydanticField

from viewer import core as legacy_viewer
from viewer import state as _viewer_state

if TYPE_CHECKING:
    import viewer.http_helpers as _helpers_types


def _helpers() -> Any:
    """``viewer.http_helpers`` resolved lazily — it imports this module.

    Must return the live module on every call so monkeypatches on
    ``viewer.http_helpers`` keep propagating into this module.
    """
    import viewer.http_helpers

    return viewer.http_helpers


def _backtests() -> Any:
    """``viewer.routers.backtests`` resolved lazily — it imports this module
    through ``viewer.http_helpers``."""
    from viewer.routers import backtests

    return backtests


RECOVERY_SPEC_VERSION = 1
RECOVERY_BACKTEST_ENGINES = {"native"}
RECOVERY_DOWNLOAD_SOURCES = {"yfinance", "huggingface", "alpaca", "dolthub", "dukascopy", "jforex"}
RECOVERY_OPERATIONS = {"download", "resample", "harvest", "validate", "calibrate"}
RECOVERY_SYMBOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/+:-]{0,63}$")
RECOVERY_TIMEFRAME_RE = re.compile(r"^[A-Za-z0-9]{1,16}$")
RECOVERY_EXECUTABLE_KEYS = {
    "argv",
    "cmd",
    "command",
    "commandline",
    "entrypoint",
    "executable",
    "shell",
}


def is_executable_recovery_key(key: object) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", str(key).lower())
    # Deliberately the module-local set, not `_helpers()._RECOVERY_EXECUTABLE_KEYS`:
    # the safety gate must not follow patches to the viewer.http_helpers alias.
    return normalized in RECOVERY_EXECUTABLE_KEYS


def contains_executable_command(value: Any) -> bool:
    if isinstance(value, dict):
        return any(
            _helpers()._is_executable_recovery_key(key)
            or _helpers()._contains_executable_command(child)
            for key, child in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(_helpers()._contains_executable_command(child) for child in value)
    return False


def strip_executable_command_fields(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _helpers()._strip_executable_command_fields(child)
            for key, child in value.items()
            if not _helpers()._is_executable_recovery_key(key)
        }
    if isinstance(value, list):
        return [_helpers()._strip_executable_command_fields(child) for child in value]
    if isinstance(value, tuple):
        return tuple(_helpers()._strip_executable_command_fields(child) for child in value)
    return value


class BacktestRecoveryParameters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    strategy: str
    engine: str = "native"
    symbols: list[str]
    timeframe: str = "1d"
    data_source: str = ""
    start: str = ""
    end: str = ""
    capital: float = 100000.0
    risk_per_trade_pct: float | None = None
    max_position_pct: float | None = None
    max_leverage: float | None = None
    modeling_resolution: str | None = None
    intrabar_resolution: str | None = None
    parameters: dict[str, Any] = PydanticField(default_factory=dict)
    # #635: the request's explicit cost declarations (same shapes as
    # ``BacktestRunRequest``, which re-validates them on recovery).
    fees: str | dict[str, Any] | None = None
    slippage: str | None = None
    slippage_bps: float | None = None
    slippage_default_bps: float | None = None
    # #431: the request's rule set in the ``BacktestRuleSet`` shape
    # (``BacktestRunRequest`` re-validates it on recovery).
    rules: dict[str, Any] | None = None
    # What the saved backtest keeps (``BacktestRunRequest`` re-validates).
    equity_resolution: str = "daily"
    keep_indicators: bool = False

    @field_validator(
        "capital",
        "risk_per_trade_pct",
        "max_position_pct",
        "max_leverage",
        "slippage_bps",
        "slippage_default_bps",
        mode="before",
    )
    @classmethod
    def _reject_bool_sizing(cls, value: Any) -> Any:
        # Pydantic lax mode coerces True to 1.0; a bool is never a real
        # sizing value and must not silently become one.
        if isinstance(value, bool):
            raise ValueError("bool is not a valid sizing value")
        return value


class BacktestRecoverySpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1]
    kind: Literal["backtest"]
    operation: Literal["run"]
    parameters: BacktestRecoveryParameters


class DataRecoverySpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1]
    kind: Literal["data"]
    operation: Literal["download", "resample", "harvest", "validate", "calibrate"]
    source: str | None = None
    symbols: list[str] | str | None = None
    timeframes: list[str] | str | None = None
    target_timeframes: list[str] | str | None = None
    symbol: str | None = None
    start: str | None = None
    end: str | None = None
    offer_side: str | None = None
    price_type: str | None = None
    merge_tick: bool = False
    merge_s1: bool = False
    batch_size: int | None = None
    pause_ms: int | None = None
    query_timeout_seconds: int | None = None
    source_path: str | None = None
    asset_class: str | None = None
    report: str | None = None
    start_year: int | None = None
    min_year: int | None = None
    force: bool = False
    verbose: bool = False
    parameters: dict[str, Any] = PydanticField(default_factory=dict)


def parse_recovery_spec(
    raw_config: dict[str, Any], expected_kind: Literal["backtest", "data"]
) -> BacktestRecoverySpec | DataRecoverySpec | None:
    if not isinstance(raw_config, dict):
        return None
    candidate = raw_config.get("task_spec")
    if not isinstance(candidate, dict):
        return None
    if _helpers()._contains_executable_command(candidate):
        return None
    kind = str(candidate.get("kind") or "").strip().lower()
    if kind != expected_kind:
        return None
    if kind == "data":
        model_candidate = dict(candidate)
        nested = model_candidate.pop("parameters", None)
        if isinstance(nested, dict):
            for key, value in nested.items():
                model_candidate.setdefault(key, value)
        try:
            return DataRecoverySpec.model_validate(model_candidate)
        except ValidationError:
            return None
    try:
        return BacktestRecoverySpec.model_validate(candidate)
    except ValidationError:
        return None


def recovery_spec(raw_config: dict[str, Any], kind: str) -> dict[str, Any] | None:
    if kind not in {"backtest", "data"}:
        return None
    spec = _helpers()._parse_recovery_spec(raw_config, kind)
    return spec.model_dump() if spec is not None else None


def recovery_backtest_spec(raw_config: dict[str, Any]) -> dict[str, Any] | None:
    spec = _helpers()._parse_recovery_spec(raw_config, "backtest")
    return spec.model_dump() if spec is not None else None


def recovery_list(payload: dict[str, Any], key: str, *, required: bool) -> list[str]:
    raw = payload.get(key)
    if raw is None and not required:
        return []
    if isinstance(raw, str):
        raw = [item for item in raw.split(",") if item.strip()]
    if not isinstance(raw, list):
        raise ValueError(f"{key} must be a list")
    values: list[str] = []
    for item in raw:
        if isinstance(item, bool):
            raise ValueError(f"{key} must be a list of strings")
        value = str(item or "").strip()
        if not value or value in values:
            continue
        values.append(value)
    if required and not values:
        raise ValueError(f"{key} is required")
    if len(values) > 256:
        raise ValueError(f"{key} has too many values")
    return values


def recovery_symbols(payload: dict[str, Any], *, required: bool) -> list[str]:
    values = _helpers()._recovery_list(payload, "symbols", required=required)
    for value in values:
        if _helpers()._RECOVERY_SYMBOL_RE.fullmatch(value) is None:
            raise ValueError("invalid recovery symbol")
    return [value.upper() for value in values]


def recovery_timeframes(payload: dict[str, Any], *, required: bool) -> list[str]:
    values = _helpers()._recovery_list(payload, "timeframes", required=required)
    for value in values:
        if _helpers()._RECOVERY_TIMEFRAME_RE.fullmatch(value) is None:
            raise ValueError("invalid recovery timeframe")
    return [value.lower() for value in values]


def recovery_date(payload: dict[str, Any], key: str) -> str | None:
    value = str(payload.get(key) or "").strip()
    if not value:
        return None
    if len(value) > 64 or pd.isna(pd.to_datetime(value, utc=True, errors="coerce")):
        raise ValueError(f"invalid recovery {key}")
    return value


def recovery_bool(payload: dict[str, Any], key: str, default: bool = False) -> bool:
    value = payload.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"invalid recovery {key}")
    return value


def recovery_int(payload: dict[str, Any], key: str, default: int, low: int, high: int) -> int:
    value = payload.get(key, default)
    if value is None:
        value = default
    if isinstance(value, bool):
        raise ValueError(f"invalid recovery {key}")
    try:
        normalized = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"invalid recovery {key}") from exc
    if normalized < low or normalized > high:
        raise ValueError(f"recovery {key} is out of range")
    return normalized


def _recovery_require_finite_if_present(payload: dict[str, Any], key: str) -> float | None:
    value = payload.get(key)
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"invalid recovery {key}")
    numeric = _helpers()._safe_float(value, float("nan"))
    if not math.isfinite(numeric):
        raise ValueError(f"invalid recovery {key}")
    return numeric


def backtest_request_from_recovery_spec(
    spec: BacktestRecoverySpec | dict[str, Any],
) -> "_helpers_types.BacktestRunRequest":
    if isinstance(spec, BaseModel):
        spec = spec.model_dump()
    nested_parameters = spec.get("parameters")
    if isinstance(nested_parameters, dict) and "strategy" in nested_parameters:
        payload = nested_parameters
    else:
        payload = spec
    strategy = str(payload.get("strategy") or "").strip()
    engine = str(payload.get("engine") or "native").strip().lower()
    if engine not in _helpers()._RECOVERY_BACKTEST_ENGINES:
        # #318: a stored spec naming a removed engine gets a specific
        # refusal, not the generic config error — the operator should know
        # the engine is gone, not that the spec is malformed.
        raise ValueError(
            f"engine {engine!r} was removed; only 'native' backtests can be resumed"
        )
    symbols = _helpers()._recovery_symbols(payload, required=True)
    timeframe = str(payload.get("timeframe") or "1d").strip().lower()
    if not strategy:
        raise ValueError("invalid recovery backtest configuration")
    if _helpers()._RECOVERY_TIMEFRAME_RE.fullmatch(timeframe) is None:
        raise ValueError("invalid recovery timeframe")
    # safe_float maps non-finite/unparseable input to its default, so the
    # default must be NaN here: a present-but-invalid capital has to fail the
    # finite check below, while an absent key still falls back to 100000.0.
    capital_value = payload.get("capital", 100000.0)
    if isinstance(capital_value, bool):
        raise ValueError("invalid recovery capital")
    capital = _helpers()._safe_float(capital_value, float("nan"))
    if not math.isfinite(capital) or capital <= 0:
        raise ValueError("invalid recovery capital")
    parameters = payload.get("parameters")
    if parameters is not None and not isinstance(parameters, dict):
        raise ValueError("invalid recovery parameters")
    return _helpers().BacktestRunRequest(
        strategy=strategy,
        engine=engine,
        symbols=symbols,
        timeframe=timeframe,
        data_source=str(payload.get("data_source") or ""),
        start=str(payload.get("start") or ""),
        end=str(payload.get("end") or ""),
        capital=capital,
        risk_per_trade_pct=_recovery_require_finite_if_present(payload, "risk_per_trade_pct"),
        max_position_pct=_recovery_require_finite_if_present(payload, "max_position_pct"),
        max_leverage=_recovery_require_finite_if_present(payload, "max_leverage"),
        modeling_resolution=(
            str(payload["modeling_resolution"])
            if payload.get("modeling_resolution") is not None
            else None
        ),
        intrabar_resolution=(
            str(payload["intrabar_resolution"])
            if payload.get("intrabar_resolution") is not None
            else None
        ),
        parameters=dict(parameters or {}),
        fees=payload.get("fees"),
        slippage=payload.get("slippage"),
        slippage_bps=_recovery_require_finite_if_present(payload, "slippage_bps"),
        slippage_default_bps=_recovery_require_finite_if_present(
            payload, "slippage_default_bps"
        ),
        rules=payload.get("rules"),
        # Absent on specs stored before these options existed.
        equity_resolution=str(payload.get("equity_resolution") or "daily"),
        keep_indicators=_helpers()._recovery_bool(payload, "keep_indicators"),
    )


def download_request_from_recovery_spec(
    spec: DataRecoverySpec | dict[str, Any],
) -> "_helpers_types._PreparedDownloadRequest":
    if isinstance(spec, BaseModel):
        spec = spec.model_dump()
    source = str(spec.get("source") or "").strip().lower()
    if source not in _helpers()._RECOVERY_DOWNLOAD_SOURCES:
        raise ValueError("unsupported recovery download source")
    # Retired "jforex" specs resume through the Dukascopy pipeline (#488).
    source = _helpers()._normalize_download_source(source)
    symbols = _helpers()._recovery_symbols(spec, required=source != "dolthub")
    timeframes = _helpers()._recovery_timeframes(spec, required=source != "dolthub")
    offer_side = str(spec.get("offer_side") or spec.get("price_type") or "bid").strip().lower()
    if offer_side not in {"bid", "ask", "both"}:
        raise ValueError("invalid recovery offer side")
    request = _helpers()._PreparedDownloadRequest(
        source=source,
        symbols=",".join(symbols),
        timeframes=",".join(timeframes),
        start=_helpers()._recovery_date(spec, "start") or "",
        end=_helpers()._recovery_date(spec, "end") or "",
        offer_side=offer_side,
        merge_tick=_helpers()._recovery_bool(spec, "merge_tick"),
        merge_s1=_helpers()._recovery_bool(spec, "merge_s1"),
        batch_size=_helpers()._recovery_int(spec, "batch_size", 10, 1, 50),
        pause_ms=_helpers()._recovery_int(spec, "pause_ms", 1000, 0, 60000),
        query_timeout_seconds=_helpers()._recovery_int(
            spec,
            "query_timeout_seconds",
            900,
            30,
            int(legacy_viewer.MAX_DATA_QUERY_TIMEOUT_SECONDS),
        ),
        symbol_list=symbols,
        timeframe_list=timeframes,
    )
    _helpers()._validate_download_limits(request)
    _helpers()._validate_download_genesis(request)
    return request


def mark_task_manual_required(
    record: dict[str, Any], task_id: str, raw_config: dict[str, Any], reason: str
) -> None:
    config = dict(raw_config)
    for key in RECOVERY_EXECUTABLE_KEYS:
        config.pop(key, None)
    config.pop("restart_config", None)
    config["recovery_rejected"] = _helpers().redact_text(str(reason))
    config["recovery_mode"] = "manual"
    # The top-level pops above are not sufficient: executable-key variants can
    # be nested, so the config still needs the recursive normalized strip.
    config = _helpers()._strip_executable_command_fields(config)
    task = None
    with _helpers().DATA_TASKS_LOCK:
        task = _helpers().DATA_TASKS.get(task_id)
        if task is not None:
            was_failed = str(task.get("status") or "").lower() == "failed"
            # Recursive normalized scrub, same as the config path: variants
            # like "commandLine" must not survive into persisted task state.
            stripped_task = _helpers()._strip_executable_command_fields(dict(task))
            task.clear()
            task.update(stripped_task)
            task.pop("restart_config", None)
            task["status"] = "manual_required"
            task["error"] = config["recovery_rejected"]
            task["recovery_rejected"] = config["recovery_rejected"]
            task["recovery_mode"] = "manual"
            if was_failed:
                progress_detail = dict(task.get("progress_detail") or {})
                progress_detail["failed"] = max(1, int(progress_detail.get("failed", 0) or 0))
                progress_detail["percent"] = 100.0
                progress_detail["current"] = "Manual recovery required"
                task["progress_detail"] = progress_detail
                task["progress"] = 100.0
            task["finished_at"] = _helpers()._now_iso()
            task["updated_at"] = task["finished_at"]
            task_snapshot = dict(task)
        else:
            task_snapshot = None
    if task_snapshot is not None:
        _helpers()._persist_task_snapshot(task_id, task_snapshot)
        config["progress_detail"] = _helpers()._json_safe(task_snapshot.get("progress_detail"))
        config["progress_percent"] = float(task_snapshot.get("progress", 100.0) or 100.0)
        config["finished_at"] = task_snapshot.get("finished_at")
        config["error"] = config["recovery_rejected"]
    _helpers().upsert_background_task_record(
        task_id=task_id,
        task_type=str(record.get("type") or "data"),
        status="manual_required",
        config_json=config,
        progress_message="Manual recovery required; typed operation was not executed",
        name=str(record.get("name") or ""),
        description=str(record.get("description") or ""),
        source=str(record.get("source") or ""),
        created_at=str(record.get("created_at") or ""),
        updated_at=_helpers()._now_iso(),
    )


def queue_unrecoverable_task(
    record: dict[str, Any], task_id: str, raw_config: dict[str, Any], reason: str
) -> None:
    _helpers()._mark_task_manual_required(record, task_id, raw_config, reason)


def dispatch_typed_data_recovery(
    record: dict[str, Any], task_id: str, raw_config: dict[str, Any], spec: DataRecoverySpec
) -> bool:
    payload = spec.model_dump()
    operation = spec.operation
    if operation not in {"download", "resample"}:
        _helpers()._mark_task_manual_required(
            record,
            task_id,
            raw_config,
            f"typed data operation '{operation}' is unsupported for automatic recovery",
        )
        return False
    try:
        if operation == "download":
            request = _helpers()._download_request_from_recovery_spec(spec)
            name = str(record.get("name") or "Recovered data task")
            description = str(record.get("description") or "")
            if request.source == "dukascopy":
                _helpers()._start_dukascopy_download(
                    task_id, request, name=name, description=description
                )
            else:
                _helpers()._start_generic_download(
                    task_id, request, name=name, description=description
                )
            return True
        source_path = _helpers()._contained_client_data_file(
            str(payload.get("source_path") or ""), allowed_suffix=_helpers().OHLCV_PARQUET_SUFFIX
        )
        target_timeframes = _helpers()._recovery_timeframes(
            {"timeframes": payload.get("target_timeframes")}, required=True
        )
        if source_path is None or not target_timeframes:
            raise ValueError("invalid recovery resample input")
        command = [
            sys.executable,
            "-u",
            "-m",
            "data_tools.resample",
            "--source",
            str(source_path),
            "--timeframes",
            ",".join(target_timeframes),
        ]
        _helpers()._start_data_task(
            task_id,
            command,
            total_items=1,
            name=str(record.get("name") or "Recovered resample task"),
            description=str(record.get("description") or ""),
            source="resample",
        )
        _helpers()._apply_recovery_data_metadata(
            task_id,
            command=command,
            downloader="resample",
            task_spec=payload,
        )
        return True
    except Exception as exc:
        _helpers()._mark_task_manual_required(record, task_id, raw_config, str(exc))
        return False


def resume_interrupted_tasks() -> None:
    if not _viewer_state._LEGACY_HOOKS_INSTALLED:
        raise RuntimeError(
            "install_legacy_task_hooks() must run before resume_interrupted_tasks: "
            "the resume path writes task records through the persistence-aware "
            "implementations, which only exist once the hooks are installed."
        )
    records = _helpers().list_background_task_records(statuses=["interrupted", "queued"])
    for record in records:
        try:
            task_id = str(record.get("id") or "").strip()
            if not task_id or _helpers()._TASK_ID_RE.fullmatch(task_id) is None:
                continue
            task_type = str(record.get("type") or "").strip().lower()
            raw_config = dict(record.get("config_json") or {})
            if task_type == "backtest":
                _helpers()._resume_interrupted_backtest_task(record, task_id, raw_config)
            elif task_type == "data":
                _helpers()._resume_interrupted_data_task(record, task_id, raw_config)
        except Exception as exc:
            _helpers().logger.warning(
                "Failed to recover interrupted task %s: %s", record.get("id"), exc
            )


def resume_interrupted_backtest_task(
    record: dict[str, Any], task_id: str, raw_config: dict[str, Any]
) -> None:
    spec = _helpers()._parse_recovery_spec(raw_config, "backtest")
    if spec is None:
        _helpers()._mark_task_manual_required(
            record, task_id, raw_config, "missing typed backtest spec"
        )
        return
    try:
        request_payload = _helpers()._backtest_request_from_recovery_spec(spec)
    except (TypeError, ValueError) as exc:
        _helpers()._mark_task_manual_required(record, task_id, raw_config, str(exc))
        return
    _helpers().logger.info(
        "Auto-restarting backtest task %s (%s %s %s engine=%s)",
        task_id,
        request_payload.strategy,
        ",".join(request_payload.symbols),
        request_payload.timeframe,
        request_payload.engine,
    )
    try:
        restarted = _helpers()._run_backtest_sync(_backtests().run_backtest, request_payload)
    except Exception as exc:
        _helpers()._mark_task_manual_required(
            record,
            task_id,
            raw_config,
            f"backtest recovery failed: {exc}",
        )
        return
    restarted_task_id = restarted.get("task_id") if isinstance(restarted, dict) else None
    _helpers().upsert_background_task_record(
        task_id=task_id,
        task_type=str(record.get("type") or "backtest"),
        status="completed",
        config_json=_helpers()._strip_executable_command_fields(raw_config),
        progress_message=(
            f"Auto-restarted as task {restarted_task_id}"
            if restarted_task_id
            else "Auto-restarted as new task"
        ),
        name=str(record.get("name") or ""),
        description=str(record.get("description") or ""),
        source=str(record.get("source") or ""),
        created_at=str(record.get("created_at") or ""),
        updated_at=_helpers()._now_iso(),
    )


def resume_interrupted_data_task(
    record: dict[str, Any], task_id: str, raw_config: dict[str, Any]
) -> None:
    spec = _helpers()._parse_recovery_spec(raw_config, "data")
    if spec is None:
        _helpers()._mark_task_manual_required(
            record, task_id, raw_config, "missing typed data spec"
        )
        return
    _helpers()._dispatch_typed_data_recovery(record, task_id, raw_config, spec)


def resume_interrupted_downloader_task(
    *,
    record: dict[str, Any],
    task_id: str,
    raw_config: dict[str, Any],
    downloader: str,
    symbols: list[str],
    timeframes: list[str],
    total_items: int,
    name: str,
    description: str,
    start: str | None,
    end: str | None,
) -> None:
    spec = _helpers()._parse_recovery_spec(raw_config, "data")
    if spec is None or spec.operation != "download":
        _helpers()._mark_task_manual_required(
            record, task_id, raw_config, "missing typed downloader spec"
        )
        return
    requested_source = str(spec.source or "").strip().lower()
    if requested_source not in {"dukascopy", "jforex"}:
        _helpers()._mark_task_manual_required(
            record, task_id, raw_config, "downloader source is not allowlisted"
        )
        return
    if _helpers()._normalize_download_source(
        requested_source
    ) != _helpers()._normalize_download_source(downloader):
        _helpers()._mark_task_manual_required(
            record, task_id, raw_config, "downloader source mismatch"
        )
        return
    if not _helpers()._dispatch_typed_data_recovery(record, task_id, raw_config, spec):
        return


def download_task_spec(
    request: "_helpers_types._PreparedDownloadRequest", *, source: str | None = None
) -> dict[str, Any]:
    return {
        "version": _helpers()._RECOVERY_SPEC_VERSION,
        "kind": "data",
        "operation": "download",
        "source": str(source or request.source).strip().lower(),
        "symbols": list(request.symbol_list),
        "timeframes": list(request.timeframe_list),
        "start": request.start or None,
        "end": request.end or None,
        "offer_side": request.offer_side,
        "merge_tick": request.merge_tick,
        "merge_s1": request.merge_s1,
        "batch_size": request.batch_size,
        "pause_ms": request.pause_ms,
        "query_timeout_seconds": request.query_timeout_seconds,
    }


__all__ = [
    "RECOVERY_BACKTEST_ENGINES",
    "RECOVERY_DOWNLOAD_SOURCES",
    "RECOVERY_EXECUTABLE_KEYS",
    "RECOVERY_OPERATIONS",
    "RECOVERY_SPEC_VERSION",
    "RECOVERY_SYMBOL_RE",
    "RECOVERY_TIMEFRAME_RE",
    "BacktestRecoveryParameters",
    "BacktestRecoverySpec",
    "DataRecoverySpec",
    "backtest_request_from_recovery_spec",
    "contains_executable_command",
    "dispatch_typed_data_recovery",
    "download_request_from_recovery_spec",
    "download_task_spec",
    "is_executable_recovery_key",
    "mark_task_manual_required",
    "parse_recovery_spec",
    "queue_unrecoverable_task",
    "recovery_backtest_spec",
    "recovery_bool",
    "recovery_date",
    "recovery_int",
    "recovery_list",
    "recovery_spec",
    "recovery_symbols",
    "recovery_timeframes",
    "resume_interrupted_backtest_task",
    "resume_interrupted_data_task",
    "resume_interrupted_downloader_task",
    "resume_interrupted_tasks",
    "strip_executable_command_fields",
]
