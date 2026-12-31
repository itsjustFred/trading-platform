"""Backtest, portfolio and grid result storage.

Split out of ``shared/database.py`` by owner: everything that reads or writes
the backtest/portfolio/grid tables lives here. Engine, session and migrations
stay in ``shared.db.core``; live-state storage lives under ``live_runner/``.

Concurrency: every write that needs "only if the row is missing" takes that
decision inside its own transaction (``save_result_to_sqlite(only_if_absent=
True)``), so two concurrent writers cannot both pass the check — the second
blocks on the first one's lock and then sees the row. The plain
``save_result_to_sqlite`` is an upsert, so a caller that must overwrite an
existing row still can. What is *not* enforced here is mutual exclusion on
the JSON artifact itself: two writers of the same id can both write the file,
and the last one wins. Nothing in the store arbitrates that.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import (
    Collection,
    Iterable,
    Iterator,
    Sequence,
)
from itertools import islice
from pathlib import Path
from typing import (
    Any,
    NamedTuple,
)

from sqlalchemy import (
    delete,
    func,
    insert,
    text,
)
from sqlalchemy import (
    select as select_columns,
)
from sqlalchemy.orm import defer
from sqlalchemy.orm.attributes import set_committed_value
from sqlmodel import (
    Session,
    col,
    select,
)

from shared.db import core as _db_core
from shared.db.core import _SQLITE_BEGIN_IMMEDIATE, _now_iso, get_session, init_db
from shared.db.models import (
    BacktestRecord,
    DrawingRecord,
    EquityPoint,
    GridRecord,
    IndicatorRecord,
    PortfolioComponentRecord,
    PortfolioRecord,
    TradeRecord,
)
from shared.logging import get_logger
from shared.models import (
    LEGACY_SIGNAL_EXIT_FILL,
    VALID_DIRECTIONS,
    BacktestMeta,
    BacktestResult,
    IndicatorSeries,
    Trade,
    TradeContractError,
    TradeExit,
    resolve_defined_stat,
)
from shared.models import (
    EquityPoint as EquityPointModel,
)
from shared.models import (
    Portfolio as PortfolioModel,
)
from shared.models import (
    PortfolioComponent as PortfolioComponentModel,
)
from shared.paths import (
    PathContainmentError,
    safe_join,
    safe_path_segment,
)

logger = get_logger("database")


#: The single backtests artifact directory. Every former definition imports
#: this one, and code that must follow a redirected ``DATA_DIR`` (test
#: sandboxes, ``set_data_dir``) calls :func:`backtests_dir` instead.
BACKTESTS_DIR = _db_core.DATA_DIR / "backtests"

BACKTEST_TRADES_SUFFIX = ".trades.json"


def backtests_dir() -> Path:
    """``DATA_DIR / "backtests"`` resolved at call time.

    ``shared.db.core.DATA_DIR`` is the same binding the SQLite store uses, so
    a sandboxed or ``set_data_dir``-redirected data directory moves both the
    database and the artifact tree together.
    """
    return _db_core.DATA_DIR / "backtests"


def _resolve_backtests_dir(override: Path | None) -> Path:
    """The ``backtests_dir`` override when given, else :func:`backtests_dir`."""
    return Path(override) if override is not None else backtests_dir()


def backtests_dir_for_data_dir(data_dir: Path) -> Path:
    """The artifact directory a ``data_dir`` maps to, in the store's layout.

    The store owns the ``backtests`` suffix, so a caller holding a data
    directory (a restore target, a sandbox) resolves it here rather than
    re-joining the suffix itself and drifting from where the snapshot and the
    purge actually wrote. The store's own :data:`BACKTESTS_DIR` is the same
    rule applied to ``shared.db.core.DATA_DIR`` at import time.
    """
    return Path(data_dir).expanduser().resolve() / "backtests"




# The scalar stat columns, with the default each physically carries. `p_value` defaults to 1.0
# because "no evidence against the null hypothesis" is the right value for a p-value that was never
# computed - which is exactly why it must never be silently replaced by 0.0.
_SCALAR_STAT_COLUMNS: tuple[tuple[str, float], ...] = (
    ("sharpe_ratio", 0.0),
    ("psr", 0.0),
    ("cagr", 0.0),
    ("p_value", 1.0),
)



def _scalar_stats_for_save(
    session: Session, backtest_id: str, stats: dict[str, Any]
) -> dict[str, float]:
    """The values the four scalar stat columns should hold after this save.

    A metric the stats **define** is written. A metric they do not - because the producer listed it
    in `undefined_metrics`, or because the artifact predates the convention and never named it -
    **carries its current column value forward**.

    That second half is the whole point. These columns are NOT NULL, so "undefined" cannot be
    stored. Letting the model's default land instead would mean a re-save of a backtest whose
    Sharpe is no longer computable overwrites a real stored value with 0.0 - destroying data to
    express absence, which is the failure the corpus audit found in the first place, reintroduced
    by the fix for it. So absence leaves the column alone and only a finite number moves it - a
    malformed or non-finite value is not a number the column can hold honestly, so it counts as
    absence and is logged.
    """
    current: dict[str, float] = {name: default for name, default in _SCALAR_STAT_COLUMNS}
    # Built from the same tuple that names the columns, not spelled out: the zip below pairs by
    # position, so a fifth entry added to `_SCALAR_STAT_COLUMNS` alone would silently shift every
    # value into the wrong column instead of failing.
    row = session.exec(
        select(
            *(getattr(BacktestRecord, name) for name, _default in _SCALAR_STAT_COLUMNS)
        ).where(BacktestRecord.id == backtest_id)
    ).first()
    if row is not None:
        # `strict=True` is the invariant the comment above is defending: the
        # select list and the row are built from the same tuple, so a length
        # mismatch means a column moved, and failing here is the only way that
        # does not publish a mislabelled stat.
        current.update(
            zip((name for name, _ in _SCALAR_STAT_COLUMNS), row, strict=True)
        )
    resolved: dict[str, float] = {}
    for name, _default in _SCALAR_STAT_COLUMNS:
        # `default=None` makes "the producer did not name it" and "the producer declared it
        # undefined" both resolve to None, which is precisely the do-not-write case.
        value = resolve_defined_stat(stats, name, None)
        resolved[name] = current[name]
        if value is None:
            continue
        # A value that is not a finite number cannot be stored honestly: the columns are NOT NULL
        # REAL, and a stored NaN or infinity poisons every later comparison and any JSON read of
        # the row. Carrying the stored value forward is the same rule as for an absent metric, and
        # it is logged because a malformed number is a producer bug, not an absence.
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            # OverflowError: a JSON integer outside float64 range (10**400) is
            # stored JSON that cannot be read as a stat. Same rule as NaN:
            # absence, so the stored column carries forward (#256).
            number = math.nan
        if math.isfinite(number):
            resolved[name] = number
        else:
            logger.warning(
                "Ignoring unusable %s value %r for backtest %s: not a finite number",
                name,
                value,
                backtest_id,
            )
    return resolved



def _take_write_lock(session: Session) -> None:
    """Upgrade ``session``'s transaction to a SQLite write lock.

    ``BEGIN IMMEDIATE`` acquires the write lock before any statement runs,
    which is what makes a read-then-write decision atomic under WAL. The
    session has no transaction yet at this point, so the BEGIN is legal.
    """
    session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)


#: Rows per ``executemany`` batch when the child tables of a backtest are
#: written. One statement per chunk instead of one per row; the chunk bound
#: keeps the pending rows few for a backtest with 100k+ children.
_BULK_INSERT_CHUNK = 1000


def _bulk_insert(session: Session, model: Any, rows: Iterable[dict[str, Any]]) -> None:
    """INSERT ``rows`` into ``model``'s table in batches.

    Rows are plain dicts, because building one model object per row costs more
    than the insert. A dict must name every column except the primary key,
    which SQLite assigns in row order: a column the model gains later raises
    here instead of being stored empty.
    """
    table = model.__table__
    expected = {column.name for column in table.columns if not column.primary_key}
    statement = insert(table)
    pending = iter(rows)
    while chunk := list(islice(pending, _BULK_INSERT_CHUNK)):
        for row in chunk:
            if row.keys() != expected:
                raise ValueError(
                    f"{table.name}: row columns do not match the table: "
                    f"{sorted(expected ^ row.keys())}"
                )
        session.execute(statement, chunk)


def _trade_rows(backtest_id: str, result: BacktestResult) -> Iterator[dict[str, Any]]:
    for trade in result.trades:
        exit_reason = trade.exit_reason
        if exit_reason is None and trade.exits:
            exit_reason = trade.exits[-1].reason
        yield {
            "backtest_id": backtest_id,
            "trade_nr": trade.id,
            "symbol": trade.symbol,
            "direction": trade.direction,
            "entry_time": trade.entry_time,
            "entry_price": trade.entry_price,
            "quantity": trade.quantity,
            "position_size": trade.position_size,
            "risk_amount": trade.risk_amount,
            "risk_percent": trade.risk_percent,
            "exits": [exit_item.to_dict() for exit_item in trade.exits],
            "pnl": trade.pnl,
            "pnl_pct": trade.pnl_pct,
            "fees": trade.fees,
            "net_pnl": trade.net_pnl,
            "r_multiple": trade.r_multiple,
            "mae": trade.mae,
            "mfe": trade.mfe,
            "holding_bars": trade.holding_bars,
            "exit_reason": exit_reason,
            "meta": trade.meta,
            "tags": trade.tags,
        }


def _equity_rows(backtest_id: str, result: BacktestResult) -> Iterator[dict[str, Any]]:
    for point in result.equity_curve:
        yield {"backtest_id": backtest_id, "time": point.time, "equity": point.equity}


def _drawing_rows(backtest_id: str, result: BacktestResult) -> Iterator[dict[str, Any]]:
    for drawing in result.drawings:
        payload = dict(drawing)
        yield {
            "backtest_id": backtest_id,
            "trade_nr": payload.get("trade_nr"),
            "type": str(payload.get("type", "")),
            "data": payload,
        }


def _indicator_rows(backtest_id: str, result: BacktestResult) -> Iterator[dict[str, Any]]:
    for idx, indicator in enumerate(result.indicators):
        yield {"backtest_id": backtest_id, "series_nr": idx, "data": indicator.to_dict()}


def save_result_to_sqlite(
    result: BacktestResult, *, only_if_absent: bool = False
) -> bool:
    """Write the backtest row and its children; return whether a row was written.

    With ``only_if_absent`` the existence check runs *inside* the write
    transaction, so two concurrent writers cannot both pass it: the second
    one blocks on the first one's write lock and then sees the row. The row
    is still written with :meth:`session.merge`, so an ordinary call is an
    upsert either way — ``only_if_absent`` is about not redoing work, and is
    the JSON→SQLite import path's contract.
    """
    init_db()
    with get_session() as session:
        backtest_id = result.meta.id
        if only_if_absent:
            # WAL lets a reader run beside a writer, so a plain check inside a
            # deferred transaction does not block anyone. Take the write lock
            # first: the second importer waits here (busy_timeout) and then
            # sees the row the first one committed.
            _take_write_lock(session)
            if session.get(BacktestRecord, backtest_id) is not None:
                return False
        session.exec(delete(TradeRecord).where(TradeRecord.backtest_id == backtest_id))
        session.exec(delete(EquityPoint).where(EquityPoint.backtest_id == backtest_id))
        session.exec(delete(DrawingRecord).where(DrawingRecord.backtest_id == backtest_id))
        session.exec(delete(IndicatorRecord).where(IndicatorRecord.backtest_id == backtest_id))

        stored_data = dict(result.meta.data or {})
        # Runtime snapshot the DB-first read (#655) rebuilds meta from. When
        # you add a runtime field to ``BacktestMeta``, add it HERE and to
        # ``_backtest_meta_from_record`` below — or the row silently serves
        # the restore default where the artifact carries the real value.
        # tests/test_backtest_store.py::
        # test_sqlite_row_round_trips_every_runtime_meta_field fails until
        # both land.
        stored_data["_backtest_config"] = {
            "risk_per_trade_pct": result.meta.risk_per_trade_pct,
            "max_position_exposure_pct": result.meta.max_position_exposure_pct,
            "max_leverage": result.meta.max_leverage,
            "modeling_resolution": result.meta.modeling_resolution,
            "signal_exit_fill": result.meta.signal_exit_fill,
            "allow_fallback_stop": result.meta.allow_fallback_stop,
            "reject_missing_stop": result.meta.reject_missing_stop,
            "require_explicit_column_roles": result.meta.require_explicit_column_roles,
            # The row has no columns for these three, but a DB-first reader
            # must see the artifact's values, not the model defaults: a
            # consumer that converts ``initial_capital`` by currency or
            # annualises on the bar count would otherwise read USD/0/0 for a
            # EUR base. tests/test_backtest_store.py::
            # test_sqlite_row_round_trips_every_runtime_meta_field pins it.
            "currency": result.meta.currency,
            "duration_days": result.meta.duration_days,
            "total_bars": result.meta.total_bars,
        }
        scalar_stats = _scalar_stats_for_save(session, backtest_id, result.stats or {})

        backtest_record = BacktestRecord(
            id=backtest_id,
            **scalar_stats,
            strategies=result.meta.strategies,
            engine=result.meta.engine,
            backtest_start=result.meta.backtest_start,
            backtest_end=result.meta.backtest_end,
            data=stored_data,
            initial_capital=result.meta.initial_capital,
            parameters=result.meta.parameters,
            tags_json=result.meta.tags or [],
            stats=result.stats or {},
            notes=result.meta.notes,
            created_at=result.meta.created_at,
            equity_curve=[point.to_dict() for point in result.equity_curve],
        )
        session.merge(backtest_record)
        # Flush the parent row before the children: the ORM path used to rely
        # on flush-at-commit topological sorting to order the backtests INSERT
        # ahead of the trades/equity/drawing/indicator rows. Bulk inserts go
        # straight to the driver, so the parent must be physically present
        # first (foreign_keys=ON). Still one transaction, still one commit.
        session.flush()

        _bulk_insert(session, TradeRecord, _trade_rows(backtest_id, result))
        _bulk_insert(session, EquityPoint, _equity_rows(backtest_id, result))
        _bulk_insert(session, DrawingRecord, _drawing_rows(backtest_id, result))
        _bulk_insert(session, IndicatorRecord, _indicator_rows(backtest_id, result))

        session.commit()
    return True



class BacktestSqlitePersistError(RuntimeError):
    """The SQLite half of :func:`save` failed after the artifact was written.

    Raised only for the database write, never for the artifact write, so a
    caller that treats SQLite as best-effort can catch exactly this type
    without also swallowing artifact failures.
    """


def save(
    result: BacktestResult,
    *,
    path: str | Path | None = None,
    sqlite: bool = True,
    backtests_dir: Path | None = None,
) -> Path:
    """Persist a backtest: the JSON artifact, then the SQLite row.

    ``path`` is the artifact location; when omitted the result lands at
    ``{backtests_dir()}/{meta.id}.trades.json`` — or under the ``backtests_dir``
    override when one is given. The parent directory is created when missing.

    An explicit ``path`` is the caller's chosen destination and is **not**
    containment-checked here: the runner CLI's ``--output`` and the test
    sandboxes both write outside the resolved backtests directory on purpose.
    Containment is applied where the path is *derived from a client-supplied
    id*, the only place a traversal can appear — a caller that builds one goes
    through :func:`artifact_path` first (the viewer's rename route does) and
    hands the store a path the store already approved. A client-supplied id
    never reaches this function as a ``path``.

    Error rule — the pair is deliberately **not** atomic. The artifact is
    written first: if that fails, SQLite is never touched and the original
    error propagates. If the artifact succeeds and the SQLite write fails,
    :class:`BacktestSqlitePersistError` is raised and the artifact remains on
    disk — the store then holds a JSON-only backtest until the next
    ``migrate_json_to_sqlite`` pass. ``sqlite=False`` writes the artifact
    only (the ``--skip-sqlite`` escape hatch). Callers that purge the corpus
    first (``scripts.regenerate_backtests.py``) delete the artifact on
    ``BacktestSqlitePersistError``; callers that treat SQLite as best-effort
    (CLI, grid, viewer replay) keep it.
    """
    if path is None:
        artifact_path = _resolve_backtests_dir(backtests_dir) / (
            f"{result.meta.id}{BACKTEST_TRADES_SUFFIX}"
        )
    else:
        artifact_path = Path(path)
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    written = result.save(artifact_path)
    if sqlite:
        try:
            save_result_to_sqlite(result)
        except Exception as exc:
            raise BacktestSqlitePersistError(
                f"Backtest artifact written to {written} but the SQLite row "
                f"for {result.meta.id!r} could not be saved"
            ) from exc
    return written


def artifact_path(
    backtest_id: object, *, backtests_dir: Path | None = None
) -> Path | None:
    """The contained ``{id}.trades.json`` path for a backtest id, or ``None``.

    The id must be a single safe path segment (:func:`safe_path_segment`) and
    the resolved candidate must stay inside the resolved backtests directory
    with no symlink in the way — an id can never resolve a read or write
    outside the tree (#230). ``backtests_dir`` defaults to
    :func:`backtests_dir`.
    """
    segment = safe_path_segment(backtest_id)
    if not segment:
        return None
    base = _resolve_backtests_dir(backtests_dir)
    try:
        return safe_join(base, f"{segment}{BACKTEST_TRADES_SUFFIX}", refuse_symlinks=True)
    except PathContainmentError:
        return None


def load(
    backtest_id: str, *, backtests_dir: Path | None = None
) -> BacktestResult | None:
    """Read a stored backtest artifact by id. **Never writes anywhere.**

    The id resolves through :func:`artifact_path` under ``backtests_dir``
    (default :func:`backtests_dir`) — a single safe path segment joined under
    the resolved base with ``root=`` confinement, so a client-supplied id can
    never read outside the backtests tree (#230). An unsafe id or an id with
    no artifact returns ``None``; filesystem and parse errors on the artifact
    propagate.

    This is the artifact reader only: the SQLite row is
    :func:`load_backtest_result`'s job, and callers that want "DB first,
    artifact fallback" compose the two — which is exactly what the viewer's
    ``_load_result`` does. There is deliberately no by-path reader: everything
    the store serves is either a row or a contained artifact, and an id that
    resolves outside the tree is refused rather than read.
    """
    path = artifact_path(backtest_id, backtests_dir=backtests_dir)
    if path is None or not path.is_file():
        return None
    return BacktestResult.load(path, root=_resolve_backtests_dir(backtests_dir))


def import_artifact(result: BacktestResult) -> bool:
    """Write the SQLite row for an artifact that has none; return whether it did.

    The explicit JSON→SQLite back-fill for artifacts that appear after
    startup. A runner child writes the artifact and the row in two steps; when
    its row write fails (most plausibly a locked database under contention
    with the viewer) the run still succeeded and the artifact is the only copy
    left, so the write path — never a read — imports it here.

    Idempotent and non-destructive: a row that already exists is left exactly
    as it is, so calling it after every run cannot overwrite database-side
    edits (notes, tags, renames) or re-write a row the child wrote correctly.
    Reads never call this; ``migrate_json_to_sqlite`` covers the startup pass.

    Atomic with respect to other writers: the existence check and the write
    share one transaction (``only_if_absent``), so two concurrent imports of
    the same id cannot both write — the second blocks and then sees the row.
    """
    backtest_id = str(result.meta.id or "").strip()
    if not backtest_id:
        return False
    return save_result_to_sqlite(result, only_if_absent=True)



def _top_up_equity_curve(result: BacktestResult) -> bool:
    """Fill an existing record's empty equity_curve from a migrated result.

    Returns True when the curve was topped up, False when the row was
    genuinely up to date (non-empty curve or nothing to fill from).
    """
    if not result.equity_curve:
        return False
    with get_session() as session:
        record = session.get(BacktestRecord, result.meta.id)
        if record is None:
            return False
        if record.equity_curve:
            return False
        record.equity_curve = [point.to_dict() for point in result.equity_curve]
        session.add(record)
        session.commit()
    return True



def migrate_json_to_sqlite(*, skip_existing: bool = True) -> dict[str, int]:
    """Migrate legacy ``*.trades.json`` files into SQLite.

    By default this is idempotent for app startup: existing backtest IDs are
    skipped instead of being re-written on every boot. Set ``skip_existing`` to
    false for an explicit repair/rebuild pass.

    The authoritative per-file existence check lives inside the write
    transaction (``only_if_absent``), so a row another writer inserted after
    this pass started is still seen. ``existing_ids`` is seeded once as a
    read-only fast path — without it a fully-migrated startup takes a write
    lock per artifact — but it is only a cache: it can say "absent" for a row
    that appeared since, and the transactional check is what refuses the
    second write.
    """
    init_db()
    artifacts_dir = backtests_dir()
    summary = {"migrated": 0, "skipped": 0, "failed": 0, "total": 0}

    if not artifacts_dir.exists():
        return summary

    existing_ids: set[str] = set()
    if skip_existing:
        with get_session() as session:
            rows = session.exec(select(BacktestRecord.id)).all()
        existing_ids = {
            row_id
            for row in rows
            if (row_id := _coerce_backtest_row_id(row)) is not None
        }

    for path in sorted(artifacts_dir.glob(f"*{BACKTEST_TRADES_SUFFIX}")):
        summary["total"] += 1
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            result = BacktestResult.from_dict(payload)
            if skip_existing and result.meta.id in existing_ids:
                if _top_up_equity_curve(result):
                    summary["migrated"] += 1  # topped up rather than plain skipped
                else:
                    summary["skipped"] += 1
                continue
            wrote = save_result_to_sqlite(result, only_if_absent=skip_existing)
            if not wrote:
                # Another writer put the row there between this pass's read
                # and its write: treat it as skipped, not migrated.
                existing_ids.add(result.meta.id)
                summary["skipped"] += 1
                continue
            existing_ids.add(result.meta.id)
            summary["migrated"] += 1
        except Exception as exc:
            summary["failed"] += 1
            logger.warning("Could not migrate %s: %s", path, exc)

    if summary["total"]:
        logger.info(
            "JSON→SQLite migration finished: total=%s migrated=%s skipped=%s failed=%s",
            summary["total"],
            summary["migrated"],
            summary["skipped"],
            summary["failed"],
        )
    return summary



def _coerce_backtest_row_id(row: Any) -> str | None:
    """Extract a backtest id string from str/mapping/tuple query rows."""
    if isinstance(row, str):
        return row
    if row is None:
        return None
    if hasattr(row, "_mapping"):
        mapping = row._mapping
        value = mapping.get("id")
        return str(value) if value else None
    if isinstance(row, (tuple, list)) and row and row[0]:
        return str(row[0])
    return None



def list_backtest_ids() -> list[str]:
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(BacktestRecord.id).order_by(BacktestRecord.created_at.desc())
        ).all()
    ids: list[str] = []
    for row in rows:
        row_id = _coerce_backtest_row_id(row)
        if row_id is not None:
            ids.append(row_id)
    return ids



def _as_string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if str(item).strip()]



def _stat_number_or_undefined(
    stats: dict[str, Any], key: str, default: float
) -> float | None:
    """Resolve a stat, honouring the producer's ``undefined_metrics`` list.

    Delegates to :func:`shared.models.resolve_defined_stat`, which owns the
    convention. Substituting a numeric default here turns an undefined PSR into
    0.0 - the *worst* attainable value - so a backtest with no trades is listed
    as a measured 0.0 PSR. A default p_value of 1.0 has the same shape.

    The default is only applied to a metric the producer did not name, so
    artifacts written before the convention keep their previous values.

    A resolved value that is not a finite number is reported as undefined, not
    coerced: an artifact carrying ``NaN``/``Infinity`` (or a string) has no
    measurable value for that key, and publishing it as-is puts a non-JSON number
    in the payload while still reading as a measurement.
    """
    resolved = resolve_defined_stat(stats, key, default)
    if resolved is None:
        return None
    try:
        numeric = float(resolved)
    except (TypeError, ValueError, OverflowError):
        # OverflowError: a corrupt artifact can carry a JSON integer outside
        # float64 range (10**400); that is unreadable, not a measurement (#256).
        return None
    return numeric if math.isfinite(numeric) else None



def _backtest_is_ruined(backtest: BacktestRecord, stats: dict[str, Any]) -> bool:
    """Whether a stored backtest's account reached zero (#132).

    Artifacts saved after the flag existed carry ``ruined`` in their stats and
    that is authoritative. Older artifacts carry no such key, and reading that
    as "not ruined" would let a liquidated legacy run (whose pre-ruin Sharpe can
    look excellent) reach live deployment selection. For those the persisted
    equity curve is checked directly: any non-positive equity point means ruin.
    A legacy artifact with no curve at all keeps the previous reading (not
    ruined) because there is nothing to derive it from.

    A curve that exists but has a point that cannot be read as a finite number
    (``None``, text, NaN/inf, a malformed entry) fails closed: that point could
    have been the liquidation, and this gate guards live deployment, so an
    unprovable "survived" counts as ruined. A readable non-positive point is
    ruin regardless of where unreadable points sit.
    """
    flag = stats.get("ruined")
    if isinstance(flag, bool):
        return flag
    curve = backtest.equity_curve
    if not isinstance(curve, list):
        return False
    for point in curve:
        try:
            equity = float(point.get("equity")) if isinstance(point, dict) else math.nan
        except (TypeError, ValueError, OverflowError):
            # OverflowError: a JSON integer outside float64 range (10**400) is
            # stored JSON that cannot be read as an account value. Same rule as
            # None/text: unable to read it, so unable to prove the account
            # survived.
            equity = math.nan
        if not (math.isfinite(equity) and equity > 0):
            logger.warning(
                "Backtest %s predates the ruin flag and its equity curve reaches %s; "
                "treating it as ruined (non-positive or unreadable)",
                backtest.id,
                equity,
            )
            return True
    return False



def _backtest_metadata_payload(backtest: BacktestRecord, trade_count: int) -> dict[str, Any]:
    data = backtest.data or {}
    stats = backtest.stats or {}
    strategies = _as_string_list(backtest.strategies)
    timeframes = _as_string_list(data.get("timeframes"))
    symbols = _as_string_list(data.get("symbols"))
    strategy_name = strategies[0] if strategies else "unknown"
    notes = str(backtest.notes or "").strip()
    display_name = notes or strategy_name
    timeframe = timeframes[0] if timeframes else ""
    tags = _as_string_list(backtest.tags_json)

    return {
        "id": str(backtest.id),
        "engine": str(backtest.engine or "unknown"),
        "strategy_name": strategy_name,
        "display_name": display_name,
        "notes": notes,
        "symbols": symbols,
        "timeframe": timeframe,
        "start_date": str(backtest.backtest_start or ""),
        "end_date": str(backtest.backtest_end or ""),
        "total_return": _stat_number_or_undefined(stats, "total_return", 0.0),
        "cagr": _stat_number_or_undefined(stats, "cagr", 0.0),
        "sharpe_ratio": _stat_number_or_undefined(stats, "sharpe_ratio", 0.0),
        # #349: lets ranking tell pre-#229 rows (fixed sqrt(252) on the
        # unfiltered calendar-filled series, field absent) from rows on the
        # asset-class convention (252 equities/FX/CFDs, 365 crypto).
        "equity_return_periods_per_year": stats.get("equity_return_periods_per_year"),
        "psr": _stat_number_or_undefined(stats, "psr", 0.0),
        "p_value": _stat_number_or_undefined(stats, "p_value", 1.0),
        "max_drawdown": _stat_number_or_undefined(stats, "max_drawdown_pct", 0.0),
        "win_rate": stats.get("win_rate"),
        "trade_count": max(int(trade_count), 0),
        # #132: a ruined run has undefined return metrics; consumers that rank
        # backtests (live deployment selection) must be able to exclude it.
        "ruined": _backtest_is_ruined(backtest, stats),
        "created_at": str(backtest.created_at or ""),
        "tags": tags,
    }



def _backtest_fingerprint_payload(backtest: BacktestRecord) -> dict[str, Any]:
    data = backtest.data or {}
    strategies = _as_string_list(backtest.strategies)
    timeframes = _as_string_list(data.get("timeframes"))
    symbols = _as_string_list(data.get("symbols"))
    strategy_name = strategies[0] if strategies else "unknown"
    timeframe = timeframes[0] if timeframes else ""
    return {
        "id": str(backtest.id),
        "strategy_name": strategy_name,
        "symbols": symbols,
        "timeframe": timeframe,
        "start_date": str(backtest.backtest_start or ""),
        "end_date": str(backtest.backtest_end or ""),
        "engine": str(backtest.engine or "unknown"),
        "created_at": str(backtest.created_at or ""),
        "tags": _as_string_list(backtest.tags_json),
    }



def _extract_backtest_and_trade_count(row: Any) -> tuple[BacktestRecord | None, int]:
    if isinstance(row, BacktestRecord):
        return row, 0

    if hasattr(row, "_mapping"):
        values = list(row._mapping.values())
    elif isinstance(row, (tuple, list)):
        values = list(row)
    else:
        values = [row]

    backtest: BacktestRecord | None = None
    trade_count = 0

    for value in values:
        if isinstance(value, BacktestRecord):
            backtest = value
            continue
        if value is None:
            continue
        try:
            trade_count = int(value)
        except (TypeError, ValueError):
            continue

    return backtest, max(trade_count, 0)



def list_backtest_metadata_rows() -> list[dict[str, Any]]:
    init_db()
    trade_counts = (
        select(
            TradeRecord.backtest_id,
            func.count(TradeRecord.id).label("trade_count"),
        )
        .group_by(TradeRecord.backtest_id)
        .subquery()
    )
    with get_session() as session:
        # One read snapshot: a row deleted after the list still has its curve below.
        session.connection().exec_driver_sql("BEGIN")
        rows = session.exec(
            select(BacktestRecord, trade_counts.c.trade_count)
            .outerjoin(trade_counts, trade_counts.c.backtest_id == BacktestRecord.id)
            .options(*_without_columns(BacktestRecord.equity_curve, BacktestRecord.parameters))
            .order_by(BacktestRecord.created_at.desc(), BacktestRecord.id.desc())
        ).all()
        pairs = [
            (backtest, trade_count)
            for backtest, trade_count in map(_extract_backtest_and_trade_count, rows)
            if backtest is not None
        ]
        _load_curves_of_unflagged(session, [backtest for backtest, _count in pairs])

    return [_backtest_metadata_payload(backtest, count) for backtest, count in pairs]


def _without_columns(*columns: Any) -> list[Any]:
    """Query options that leave these (large) columns of the rows unread."""
    return [defer(column, raiseload=True) for column in columns]


def _load_curves_of_unflagged(session: Session, backtests: list[BacktestRecord]) -> None:
    """Read the stored curve of the backtests whose ruin only the curve can tell.

    See :func:`_backtest_is_ruined`: rows saved since the flag exists never need
    their curve for the list.
    """
    unflagged = {
        backtest.id: backtest
        for backtest in backtests
        if not isinstance((backtest.stats or {}).get("ruined"), bool)
    }
    ids = list(unflagged)
    for start in range(0, len(ids), 500):
        for backtest_id, curve in session.exec(
            select(BacktestRecord.id, BacktestRecord.equity_curve).where(
                col(BacktestRecord.id).in_(ids[start : start + 500])
            )
        ):
            set_committed_value(unflagged[backtest_id], "equity_curve", curve)


def list_backtest_fingerprint_rows() -> list[dict[str, Any]]:
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(BacktestRecord)
            .options(
                *_without_columns(
                    BacktestRecord.equity_curve,
                    BacktestRecord.parameters,
                    BacktestRecord.stats,
                )
            )
            .order_by(BacktestRecord.created_at.desc(), BacktestRecord.id.desc())
        ).all()

    payload: list[dict[str, Any]] = []
    for row in rows:
        backtest = row if isinstance(row, BacktestRecord) else None
        if backtest is None and hasattr(row, "_mapping"):
            values = list(row._mapping.values())
            if values and isinstance(values[0], BacktestRecord):
                backtest = values[0]
        if backtest is None and isinstance(row, (tuple, list)) and row and isinstance(row[0], BacktestRecord):
            backtest = row[0]
        if backtest is None:
            continue
        payload.append(_backtest_fingerprint_payload(backtest))
    return payload



def load_backtest_metadata_row(backtest_id: str) -> dict[str, Any] | None:
    normalized_id = str(backtest_id or "").strip()
    if not normalized_id:
        return None

    init_db()
    with get_session() as session:
        backtest = session.get(BacktestRecord, normalized_id)
        if backtest is None:
            return None
        trade_count = session.exec(
            select(func.count(TradeRecord.id)).where(TradeRecord.backtest_id == normalized_id)
        ).one()
    return _backtest_metadata_payload(backtest, int(trade_count or 0))



def delete_backtest(backtest_id: str) -> bool:
    normalized_id = str(backtest_id or "").strip()
    if not normalized_id:
        return False

    init_db()
    with get_session() as session:
        backtest = session.get(BacktestRecord, normalized_id)
        if backtest is None:
            return False
        session.exec(delete(TradeRecord).where(TradeRecord.backtest_id == normalized_id))
        session.exec(delete(EquityPoint).where(EquityPoint.backtest_id == normalized_id))
        session.exec(delete(DrawingRecord).where(DrawingRecord.backtest_id == normalized_id))
        session.exec(delete(IndicatorRecord).where(IndicatorRecord.backtest_id == normalized_id))
        session.delete(backtest)
        session.commit()
    return True



def load_backtest_equity_preview_points(backtest_id: str, limit: int = 80) -> list[EquityPointModel]:
    normalized_id = str(backtest_id or "").strip()
    if not normalized_id:
        return []
    preview_map = load_backtest_equity_preview_points_map([normalized_id], limit=limit)
    return list(preview_map.get(normalized_id, []))



def load_backtest_equity_preview_map(
    backtest_ids: list[str],
    limit: int = 50,
) -> dict[str, list[float]]:
    point_map = load_backtest_equity_preview_points_map(backtest_ids, limit=limit)
    return {
        backtest_id: [float(point.equity) for point in points]
        for backtest_id, points in point_map.items()
    }



def _preview_positions(total: int, limit: int) -> list[int]:
    """Which rows of a curve with ``total`` points a preview of ``limit`` shows.

    All of a short curve. Otherwise the curve is cut into ``limit`` buckets:
    the first row of each, and the last row of the last one.
    """
    if total <= limit:
        return list(range(total))
    if limit <= 1:
        return [total - 1]

    def bucket(position: int) -> int:
        return int((position * 1.0 * (limit - 1)) / (total - 1))

    positions: list[int] = []
    for wanted in range(limit - 1):
        position = wanted * (total - 1) // (limit - 1)
        # The division above and the bucket's rounding can differ by one row.
        while bucket(position) < wanted:
            position += 1
        positions.append(position)
    return [*positions, total - 1]


_EQUITY_PREVIEW_QUERY = text(
    "SELECT time, equity FROM equity_points WHERE backtest_id = :id ORDER BY time, id"
)

_EQUITY_REVISIONS_QUERY = text(
    """
    SELECT ends.id, ends.first_id, ends.last_id, head.equity, tail.time, tail.equity
    FROM (
        SELECT
            id,
            (SELECT MIN(id) FROM equity_points WHERE backtest_id = backtests.id) AS first_id,
            (SELECT MAX(id) FROM equity_points WHERE backtest_id = backtests.id) AS last_id
        FROM backtests
    ) AS ends
    LEFT JOIN equity_points AS head ON head.id = ends.first_id
    LEFT JOIN equity_points AS tail ON tail.id = ends.last_id
    """
)


def load_backtest_equity_revisions() -> dict[str, tuple[Any, ...]]:
    """A value per backtest that changes when its stored equity curve is replaced.

    A save replaces all points of a curve, so the ids of the first and the last
    point tell most replacements apart. SQLite can hand out the same ids again
    after a delete, so the values stored there are part of it. A caller should
    also compare the backtest's metadata: a new run changes its statistics.
    Costs two index lookups per backtest, whatever the length of the curves.
    """
    init_db()
    with get_session() as session:
        rows = session.connection().execute(_EQUITY_REVISIONS_QUERY).all()
    return {str(row[0]): tuple(row[1:]) for row in rows}


def _equity_preview_row_fields(row: Any) -> tuple[str, str, Any] | None:
    if hasattr(row, "_mapping"):
        mapping = row._mapping
        return (
            str(mapping.get("backtest_id") or "").strip(),
            str(mapping.get("time") or "").strip(),
            mapping.get("equity"),
        )
    if isinstance(row, (tuple, list)):
        return (
            str(row[0] or "").strip() if len(row) > 0 else "",
            str(row[1] or "").strip() if len(row) > 1 else "",
            row[2] if len(row) > 2 else None,
        )
    return None



def _append_equity_preview_row(
    previews: dict[str, list[EquityPointModel]], row: Any
) -> None:
    """Append one query row to its backtest's preview list, skipping bad rows."""
    fields = _equity_preview_row_fields(row)
    if fields is None:
        return
    backtest_id, timestamp, equity_value = fields
    if not backtest_id or backtest_id not in previews or not timestamp:
        return
    try:
        previews[backtest_id].append(EquityPointModel(time=timestamp, equity=float(equity_value)))
    except (TypeError, ValueError):
        return



def load_backtest_equity_preview_points_map(
    backtest_ids: list[str],
    limit: int = 50,
) -> dict[str, list[EquityPointModel]]:
    normalized_ids = [str(backtest_id).strip() for backtest_id in backtest_ids if str(backtest_id).strip()]
    if not normalized_ids:
        return {}

    try:
        normalized_limit = int(limit)
    except (TypeError, ValueError):
        normalized_limit = 50
    normalized_limit = max(1, min(normalized_limit, 200))

    init_db()
    previews: dict[str, list[EquityPointModel]] = {backtest_id: [] for backtest_id in normalized_ids}
    with get_session() as session:
        connection = session.connection()
        for backtest_id in previews:
            rows = connection.execute(_EQUITY_PREVIEW_QUERY, {"id": backtest_id}).all()
            for position in _preview_positions(len(rows), normalized_limit):
                _append_equity_preview_row(previews, (backtest_id, *rows[position]))

    return previews



def _unwrap_model_row(row: Any) -> Any:
    if row is None:
        return None
    if hasattr(row, "_mapping"):
        if len(row) > 1:  # a column read: the row itself carries the fields
            return row
        return row[0] if row else None
    if isinstance(row, (tuple, list)):
        return row[0] if row else None
    return row



#: Largest offset SQLite can bind.
_SQLITE_MAX_INT = 2**63 - 1

#: What :func:`load_backtest_result` can load besides the backtest row itself.
BACKTEST_PARTS = frozenset({"trades", "equity_curve", "indicators", "drawings"})


def _trade_rows_query(backtest_id: str) -> Any:
    # Columns instead of model objects: building one tracked object per row
    # costs more than the query itself.
    return (
        select_columns(*TradeRecord.__table__.columns)
        .where(TradeRecord.backtest_id == backtest_id)
        .order_by(TradeRecord.trade_nr.asc(), TradeRecord.id.asc())
    )


def _refuse_stored_bad_direction(session: Session, backtest_id: str) -> None:
    """Raise what building every trade would raise, without building them.

    A reader that skips the trades must still treat a backtest that breaks the
    Trade contract as unavailable.
    """
    direction = session.execute(
        select_columns(TradeRecord.direction)
        .where(TradeRecord.backtest_id == backtest_id)
        .where(TradeRecord.direction.not_in(VALID_DIRECTIONS))
        .order_by(TradeRecord.trade_nr.asc(), TradeRecord.id.asc())
        .limit(1)
    ).scalar_one_or_none()
    if direction is not None:
        raise TradeContractError(
            f"direction must be one of {VALID_DIRECTIONS}, got {direction!r}"
        )


def _load_backtest_child_rows(
    session: Session, backtest_id: str, parts: Collection[str] = BACKTEST_PARTS
) -> tuple[Sequence[Any], Sequence[Any], Sequence[Any], Sequence[Any]]:
    trade_rows: Sequence[Any] = []
    equity_rows: Sequence[Any] = []
    drawing_rows: Sequence[Any] = []
    indicator_rows: Sequence[Any] = []
    if "trades" in parts:
        trade_rows = session.execute(_trade_rows_query(backtest_id)).all()
    else:
        _refuse_stored_bad_direction(session, backtest_id)
    if "equity_curve" in parts:
        equity_rows = session.execute(
            select_columns(EquityPoint.time, EquityPoint.equity)
            .where(EquityPoint.backtest_id == backtest_id)
            .order_by(EquityPoint.time.asc(), EquityPoint.id.asc())
        ).all()
    if "drawings" in parts:
        drawing_rows = session.execute(
            select_columns(*DrawingRecord.__table__.columns)
            .where(DrawingRecord.backtest_id == backtest_id)
            .order_by(DrawingRecord.id.asc())
        ).all()
    if "indicators" in parts:
        indicator_rows = session.execute(
            select_columns(*IndicatorRecord.__table__.columns)
            .where(IndicatorRecord.backtest_id == backtest_id)
            .order_by(IndicatorRecord.series_nr.asc(), IndicatorRecord.id.asc())
        ).all()
    return trade_rows, equity_rows, drawing_rows, indicator_rows



def _apply_backtest_trade_risk_fallbacks(
    row: TradeRecord,
    position_size: float | None,
    risk_amount: float | None,
    risk_percent: float | None,
) -> tuple[float | None, float | None, float | None]:
    if not isinstance(row.meta, dict):
        return position_size, risk_amount, risk_percent
    risk_math = row.meta.get("risk_math")
    if not isinstance(risk_math, dict):
        return position_size, risk_amount, risk_percent
    if position_size is None:
        position_size = risk_math.get("position_size")
    realized_amount = risk_math.get("realized_risk_amount")
    realized_percent = risk_math.get("realized_risk_percent")
    if realized_amount is None:
        realized_amount = row.meta.get("realized_risk_amount")
    if realized_percent is None:
        realized_percent = row.meta.get("realized_risk_percent")
    if risk_amount is None:
        risk_amount = realized_amount
    if risk_percent is None:
        risk_percent = realized_percent
        if risk_percent is None and realized_amount is not None:
            equity_at_entry = risk_math.get("equity_at_entry")
            try:
                equity_value = float(equity_at_entry)
                amount_value = float(realized_amount)
            except (TypeError, ValueError):
                equity_value = 0.0
                amount_value = 0.0
            if equity_value > 0 and amount_value >= 0:
                risk_percent = amount_value / equity_value
    return position_size, risk_amount, risk_percent



def _build_backtest_trades(trade_rows: list[Any]) -> list[Trade]:
    trades: list[Trade] = []
    for raw_row in trade_rows:
        row = _unwrap_model_row(raw_row)
        if row is None:
            continue
        exits_payload = row.exits or []
        exits = [TradeExit.from_dict(item) for item in exits_payload]
        position_size, risk_amount, risk_percent = _apply_backtest_trade_risk_fallbacks(
            row, row.position_size, row.risk_amount, row.risk_percent
        )
        trades.append(
            Trade(
                id=row.trade_nr,
                symbol=row.symbol,
                direction=row.direction,
                entry_time=row.entry_time,
                entry_price=row.entry_price,
                quantity=row.quantity,
                exits=exits,
                pnl=row.pnl,
                position_size=position_size,
                risk_amount=risk_amount,
                risk_percent=risk_percent,
                exit_reason=row.exit_reason,
                pnl_pct=row.pnl_pct,
                fees=row.fees,
                net_pnl=row.net_pnl,
                r_multiple=row.r_multiple,
                mae=row.mae,
                mfe=row.mfe,
                holding_bars=row.holding_bars,
                tags=row.tags or [],
                meta=row.meta or {},
            )
        )
    return trades



def _build_backtest_equity_curve(
    equity_rows: Sequence[tuple[str, float]],
) -> list[EquityPointModel]:
    return [EquityPointModel(time=time, equity=equity) for time, equity in equity_rows]



def _backtest_meta_from_record(backtest: BacktestRecord) -> BacktestMeta:
    # Mirror of the `_backtest_config` snapshot written by `save` above: a
    # runtime field added to ``BacktestMeta`` must land in BOTH places, or a
    # DB-first read restores the default where the artifact carries the real
    # value. tests/test_backtest_store.py::
    # test_sqlite_row_round_trips_every_runtime_meta_field fails until both
    # land.
    data = backtest.data or {}
    runtime = data.get("_backtest_config", {}) if isinstance(data, dict) else {}
    return BacktestMeta(
        id=backtest.id,
        created_at=backtest.created_at,
        engine=backtest.engine,
        strategies=backtest.strategies or [],
        backtest_start=backtest.backtest_start,
        backtest_end=backtest.backtest_end,
        data=data,
        initial_capital=backtest.initial_capital,
        currency=runtime.get("currency", "USD"),
        duration_days=runtime.get("duration_days", 0),
        total_bars=runtime.get("total_bars", 0),
        risk_per_trade_pct=runtime.get("risk_per_trade_pct"),
        max_position_exposure_pct=runtime.get("max_position_exposure_pct"),
        max_leverage=runtime.get("max_leverage"),
        modeling_resolution=runtime.get("modeling_resolution", "main_timeframe"),
        signal_exit_fill=runtime.get("signal_exit_fill", LEGACY_SIGNAL_EXIT_FILL),
        allow_fallback_stop=runtime.get("allow_fallback_stop", True),
        reject_missing_stop=runtime.get("reject_missing_stop", False),
        require_explicit_column_roles=runtime.get("require_explicit_column_roles", False),
        parameters=backtest.parameters or {},
        tags=backtest.tags_json or [],
        notes=backtest.notes or "",
    )



def _collect_backtest_data_payloads(raw_rows: list[Any]) -> list[dict[str, Any]]:
    payloads: list[dict[str, Any]] = []
    for raw_row in raw_rows:
        row = _unwrap_model_row(raw_row)
        if row is None:
            continue
        if row.data:
            payloads.append(row.data)
    return payloads



class BacktestChildSummary(NamedTuple):
    """What a reader needs to know about child rows it did not load."""

    trade_count: int
    has_equity_curve: bool


def load_backtest_child_summary(backtest_id: str) -> BacktestChildSummary | None:
    """Counted by SQLite; ``None`` when the backtest has no stored row."""
    init_db()
    with get_session() as session:
        if session.get(BacktestRecord, backtest_id) is None:
            return None
        trade_count = session.execute(
            select_columns(func.count()).select_from(TradeRecord).where(
                TradeRecord.backtest_id == backtest_id
            )
        ).scalar_one()
        first_point = session.execute(
            select_columns(EquityPoint.id).where(EquityPoint.backtest_id == backtest_id).limit(1)
        ).first()
    return BacktestChildSummary(int(trade_count), first_point is not None)


#: Which stored content a backtest has: its own row without the copy of the curve (megabytes
#: of JSON that the child rows hold too), and per child table the ids, sums and sizes.
_BACKTEST_REVISION_QUERIES = (
    text(
        "SELECT {} FROM backtests WHERE id = :id".format(
            ", ".join(
                f'"{column.name}"'
                for column in BacktestRecord.__table__.columns  # type: ignore[attr-defined]
                if column.name != "equity_curve"
            )
        )
    ),
    text(
        "SELECT count(*), min(id), max(id), min(entry_time), max(entry_time), sum(trade_nr), "
        "total(entry_price), total(quantity), total(position_size), total(risk_amount), "
        "total(risk_percent), total(pnl), total(pnl_pct), total(fees), total(net_pnl), "
        "total(r_multiple), total(mae), total(mfe), total(holding_bars), sum(length(symbol)), "
        "sum(direction = 'LONG'), sum(direction = 'SHORT'), sum(length(exit_reason)), "
        "sum(length(exits)), sum(length(meta)), sum(length(tags)) "
        "FROM trades WHERE backtest_id = :id"
    ),
    text(
        "SELECT count(*), min(id), max(id), min(time), max(time), total(equity), "
        "total(equity * equity) FROM equity_points WHERE backtest_id = :id"
    ),
)


_BACKTEST_OVERLAY_QUERIES = (
    text("SELECT id, trade_nr, type, data FROM drawings WHERE backtest_id = :id ORDER BY id"),
    text("SELECT id, series_nr, data FROM indicators WHERE backtest_id = :id ORDER BY id"),
)


def load_backtest_overlay_revision(backtest_id: str) -> str:
    """A hash of the stored drawings and indicators, which `load_backtest_revision` leaves out.

    Reads their whole text, so every change counts, but parses none of it.
    """
    init_db()
    digest = hashlib.sha256()
    with get_session() as session:
        connection = session.connection()
        for query in _BACKTEST_OVERLAY_QUERIES:
            for row in connection.execute(query, {"id": backtest_id}):
                digest.update(repr(tuple(row)).encode())
            digest.update(b"|")
    return digest.hexdigest()


def load_backtest_revision(backtest_id: str) -> str | None:
    """A value that changes when the stored backtest changes; ``None`` without a stored row.

    A save replaces all child rows and gets new ids, except after a delete, when SQLite can
    hand out the same ones again: the sums are there for that and for edits by hand. Costs one
    pass over the rows inside SQLite, without building a Python object per row.
    """
    init_db()
    with get_session() as session:
        connection = session.connection()
        parts = [
            tuple(row)
            for query in _BACKTEST_REVISION_QUERIES
            for row in connection.execute(query, {"id": backtest_id})
        ]
    if len(parts) < len(_BACKTEST_REVISION_QUERIES):
        return None
    return hashlib.sha256(repr(parts).encode()).hexdigest()


def load_backtest_trades_page(backtest_id: str, *, offset: int, limit: int) -> list[Trade] | None:
    """``load_backtest_result(backtest_id).trades[offset : offset + limit]``.

    ``None`` when the backtest has no stored row. A trade that breaks the Trade
    contract raises on every page, also on pages it is not part of.
    """
    init_db()
    with get_session() as session:
        if session.get(BacktestRecord, backtest_id) is None:
            return None
        _refuse_stored_bad_direction(session, backtest_id)
        rows = session.execute(
            _trade_rows_query(backtest_id).offset(min(offset, _SQLITE_MAX_INT)).limit(limit)
        ).all()
    return _build_backtest_trades(rows)


def load_backtest_trade_symbols(backtest_id: str) -> list[str]:
    """The symbols of the stored trades, sorted; without reading the trades."""
    init_db()
    with get_session() as session:
        rows = session.execute(
            select_columns(TradeRecord.symbol).where(TradeRecord.backtest_id == backtest_id).distinct()
        ).all()
    return sorted(symbol for (symbol,) in rows if symbol)


def load_backtest_result(
    backtest_id: str, *, parts: Collection[str] = BACKTEST_PARTS
) -> BacktestResult | None:
    """The stored backtest, ``None`` when it has no row.

    A part left out of ``parts`` is not read and stays empty on the result.
    Trades are the largest part next to the equity curve, so a reader of a
    huge backtest should name what it needs.
    """
    init_db()
    with get_session() as session:
        backtest = session.get(BacktestRecord, backtest_id)
        if backtest is None:
            return None

        trade_rows, equity_rows, drawing_rows, indicator_rows = _load_backtest_child_rows(
            session, backtest_id, parts
        )

    trades = _build_backtest_trades(trade_rows)

    equity_curve = _build_backtest_equity_curve(equity_rows)

    meta = _backtest_meta_from_record(backtest)

    drawings = _collect_backtest_data_payloads(drawing_rows)

    indicators = _collect_backtest_data_payloads(indicator_rows)

    return BacktestResult(
        meta=meta,
        trades=trades,
        equity_curve=equity_curve,
        stats=backtest.stats or {},
        indicators=[IndicatorSeries.from_dict(item) for item in indicators],
        drawings=drawings,
    )



def _portfolio_component_id(settings: dict[str, Any], index: int) -> str:
    """Prefer a caller-supplied component id, else the positional default."""
    component_id = f"component-{index:03d}"
    raw_component_id = settings.get("component_id")
    if isinstance(raw_component_id, str) and raw_component_id.strip():
        component_id = raw_component_id.strip()
    return component_id



def _portfolio_component_settings(component: PortfolioComponentModel) -> dict[str, Any]:
    """Copy component settings without the transient component_id key."""
    settings = dict(component.settings or {})
    settings.pop("component_id", None)
    return settings



def save_portfolio(portfolio: PortfolioModel) -> None:
    normalized_id = str(portfolio.id or "").strip()
    if not normalized_id:
        raise ValueError("Portfolio id is required")

    init_db()
    with get_session() as session:
        session.exec(delete(PortfolioComponentRecord).where(PortfolioComponentRecord.portfolio_id == normalized_id))

        record = session.get(PortfolioRecord, normalized_id)
        if record is None:
            record = PortfolioRecord.from_portfolio(portfolio)
            session.add(record)
        else:
            record.name = portfolio.name
            record.created_at = portfolio.created_at
            record.account_capital = portfolio.account_capital
            record.combined_stats = portfolio.combined_stats or {}
            record.combined_equity = portfolio.combined_equity or []
            record.strategy_contributions = portfolio.strategy_contributions or []
            record.component_contributions = portfolio.component_contributions or []
            record.trades = portfolio.trades or []
            session.add(record)
        session.flush()

        for index, component in enumerate(portfolio.components, start=1):
            component_settings = _portfolio_component_settings(component)
            component_id = _portfolio_component_id(component.settings, index)
            session.add(
                PortfolioComponentRecord.from_model(
                    portfolio_id=normalized_id,
                    component_id=component_id,
                    component=PortfolioComponentModel(
                        strategy_name=component.strategy_name,
                        symbol=component.symbol,
                        timeframe=component.timeframe,
                        weight=component.weight,
                        risk_config=component.risk_config or {},
                        settings=component_settings,
                        backtest_id=component.backtest_id,
                    ),
                )
            )
        session.commit()



def load_portfolio(portfolio_id: str) -> PortfolioModel | None:
    normalized_id = str(portfolio_id or "").strip()
    if not normalized_id:
        return None

    init_db()
    with get_session() as session:
        portfolio_row = session.get(PortfolioRecord, normalized_id)
        if portfolio_row is None:
            return None
        component_rows = session.exec(
            select(PortfolioComponentRecord)
            .where(PortfolioComponentRecord.portfolio_id == normalized_id)
            .order_by(PortfolioComponentRecord.id.asc())
        ).all()

    components = [row for row in component_rows if isinstance(row, PortfolioComponentRecord)]
    portfolio = portfolio_row.to_portfolio(components)
    for index, component in enumerate(portfolio.components, start=1):
        try:
            source_component = components[index - 1]
        except IndexError:
            source_component = None
        if source_component is None:
            continue
        settings = dict(component.settings or {})
        settings.setdefault("component_id", source_component.component_id or f"component-{index:03d}")
        component.settings = settings
    return portfolio



def list_portfolios() -> list[PortfolioModel]:
    init_db()
    with get_session() as session:
        portfolio_rows = session.exec(
            select(PortfolioRecord).order_by(PortfolioRecord.created_at.desc(), PortfolioRecord.id.desc())
        ).all()
        component_rows = session.exec(
            select(PortfolioComponentRecord).order_by(
                PortfolioComponentRecord.portfolio_id.asc(),
                PortfolioComponentRecord.id.asc(),
            )
        ).all()

    by_portfolio: dict[str, list[PortfolioComponentRecord]] = {}
    for row in component_rows:
        if not isinstance(row, PortfolioComponentRecord):
            continue
        by_portfolio.setdefault(row.portfolio_id, []).append(row)

    payload: list[PortfolioModel] = []
    for row in portfolio_rows:
        if not isinstance(row, PortfolioRecord):
            continue
        components = by_portfolio.get(row.id, [])
        portfolio = row.to_portfolio(components)
        for index, component in enumerate(portfolio.components, start=1):
            source = components[index - 1] if index - 1 < len(components) else None
            settings = dict(component.settings or {})
            settings.setdefault("component_id", source.component_id if source is not None else f"component-{index:03d}")
            component.settings = settings
        payload.append(portfolio)
    return payload



def load_portfolio_identities() -> dict[str, tuple[Any, ...]]:
    """What tells stored portfolios apart, per id, without their large columns.

    Name, creation time, capital and the components with their weights. Trades
    and the combined equity are not read, so this costs about the same for a
    portfolio of any size.
    """
    init_db()
    with get_session() as session:
        portfolio_rows = session.execute(
            select_columns(
                PortfolioRecord.id,
                PortfolioRecord.name,
                PortfolioRecord.created_at,
                PortfolioRecord.account_capital,
            )
        ).all()
        component_rows = session.execute(
            select_columns(
                PortfolioComponentRecord.portfolio_id,
                PortfolioComponentRecord.id,
                PortfolioComponentRecord.strategy_name,
                PortfolioComponentRecord.symbol,
                PortfolioComponentRecord.timeframe,
                PortfolioComponentRecord.weight,
                PortfolioComponentRecord.backtest_id,
            ).order_by(PortfolioComponentRecord.id.asc())
        ).all()
    components: dict[str, list[tuple[Any, ...]]] = {}
    for portfolio_id, *component in component_rows:
        components.setdefault(portfolio_id, []).append(tuple(component))
    return {
        portfolio_id: (*fields, tuple(components.get(portfolio_id, ())))
        for portfolio_id, *fields in portfolio_rows
    }



def delete_portfolio(portfolio_id: str) -> bool:
    normalized_id = str(portfolio_id or "").strip()
    if not normalized_id:
        return False

    init_db()
    with get_session() as session:
        portfolio = session.get(PortfolioRecord, normalized_id)
        if portfolio is None:
            return False
        session.exec(delete(PortfolioComponentRecord).where(PortfolioComponentRecord.portfolio_id == normalized_id))
        session.delete(portfolio)
        session.commit()
    return True



def save_grid_result_to_sqlite(grid_result: dict[str, Any]) -> None:
    """Save grid strategy tester result to SQLite.

    Args:
        grid_result: Grid result payload from backtest_matrix.run_strategy_grid()
    """
    init_db()
    with get_session() as session:
        record = GridRecord(
            id=grid_result.get("id", ""),
            strategy=grid_result.get("strategy", ""),
            created_at=grid_result.get("created_at", ""),
            symbols_json=grid_result.get("symbols", []),
            timeframes_json=grid_result.get("timeframes", []),
            results_json=grid_result.get("results", {}),
            engine=grid_result.get("engine", "native"),
        )
        session.merge(record)
        session.commit()



def _grid_record_payload(record: GridRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "strategy": record.strategy,
        "created_at": record.created_at,
        "symbols": record.symbols_json,
        "timeframes": record.timeframes_json,
        "results": record.results_json,
        "engine": record.engine,
    }



def get_grid_results(limit: int = 100) -> list[dict[str, Any]]:
    """Retrieve grid results from SQLite, newest first.

    Args:
        limit: Maximum number of results to return

    Returns:
        List of grid result payloads
    """
    init_db()
    with get_session() as session:
        records = session.exec(
            select(GridRecord).order_by(GridRecord.created_at.desc()).limit(limit)
        ).all()

        return [_grid_record_payload(rec) for rec in records if isinstance(rec, GridRecord)]



def save_grid_result(
    grid_id: str,
    strategy: str,
    symbols: list[str],
    timeframes: list[str],
    results: dict[str, Any],
    engine: str = "native",
) -> None:
    """Save grid test results to SQLite."""
    init_db()
    with get_session() as session:
        record = GridRecord(
            id=grid_id,
            strategy=strategy,
            created_at=_now_iso(),
            symbols_json=symbols,
            timeframes_json=timeframes,
            results_json=results,
            engine=engine,
        )
        session.add(record)
        session.commit()



def load_grid_results(limit: int = 100) -> list[dict[str, Any]]:
    """Load persisted grid results from SQLite (newest first)."""
    return get_grid_results(limit=limit)
