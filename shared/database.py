from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import subprocess
import threading
from collections.abc import Callable, Collection, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qsl, unquote, urlparse
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Float,
    String,
    Text,
    TextClause,
    UniqueConstraint,
    and_,
    case,
    delete,
    event,
    func,
    or_,
    text,
    update,
)
from sqlalchemy.engine import Connection, Engine, make_url
from sqlalchemy.exc import IntegrityError
from sqlmodel import Field, Session, SQLModel, create_engine, select
from sqlmodel.sql.expression import SelectOfScalar

from shared.alpaca_symbols import classify_alpaca_symbol, crypto_pair_key
from shared.constants import DATA_DIR as RESOLVED_DATA_DIR
from shared.constants import normalize_symbols
from shared.deployment_source import resolve_signal_source_columns
from shared.fill_keys import canonical_utc_timestamp
from shared.logging import get_logger
from shared.models import (
    LEGACY_SIGNAL_EXIT_FILL,
    PRICE_DERIVED,
    PRICE_DERIVED_UNAVAILABLE,
    STORED_ROW_CONTEXT,
    BacktestMeta,
    BacktestResult,
    IndicatorSeries,
    LiveAccountConfig,
    LiveBalanceRecord,
    LiveDeploymentConfig,
    LiveExecution,
    LiveLossBreakerRecord,
    LiveSignal,
    Service,
    ServiceStatus,
    ServiceType,
    Trade,
    TradeExit,
    VerificationEvidenceRecord,
    VerificationEvidenceStatus,
    execution_price_is_usable,
    resolve_defined_stat,
    validate_commission_cost,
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
from shared.trailing import validate_live_deployment_trailing_mode


def _deployment_trailing_timeframe(deployment: Any) -> str:
    """The timeframe a deployment signals on (signal_config override, else its own)."""
    return deployment.signal_timeframe


logger = get_logger("database")

# shared.constants loads .env exactly once (see its module docstring); importing
# DATA_DIR from it here makes that ordering dependency explicit instead of
# relying on callers importing shared.constants first.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
# .env is loaded exactly once, in shared.constants, before any module reads
# os.environ for configuration. Do not add load_dotenv() here: it would freeze
# configuration at a different point in the import order and could disagree
# with the DATA_DIR this module already resolved.
DATA_DIR = RESOLVED_DATA_DIR
DB_FILENAME = "backtests.db"
DB_PATH = DATA_DIR / DB_FILENAME
# Optional engine override. New code should call get_engine(); importing
# ENGINE no longer forces engine creation at import time. Tests that need a
# bespoke engine set this attribute directly (it is part of the module
# contract, so monkeypatching it does not materialize hidden state).
ENGINE: Any = None


def _sqlite_url(path: Path) -> str:
    return f"sqlite:///{path.as_posix()}"


def _default_database_url() -> str:
    return _sqlite_url(DATA_DIR / DB_FILENAME)


def _is_sqlite_url(url: str) -> bool:
    return url.strip().lower().startswith("sqlite")


#: Query values SQLAlchemy's ``asbool`` coercion reads as true for the ``uri`` parameter - the
#: spelling that turns a ``file:`` database name into a SQLite URI filename.
_SQLITE_URI_TRUE_VALUES = frozenset({"true", "yes", "on", "y", "t", "1"})

#: The SQLite write-lock pragma every read-modify-write critical section opens with.
_SQLITE_BEGIN_IMMEDIATE = "BEGIN IMMEDIATE"


def _sqlite_uri_file_path(body: str) -> str:
    """The path inside a ``file:`` URI body, after ``uri=true`` was established.

    ``file:/abs/db``, ``file:rel/db`` and ``file::memory:`` name their text after the prefix
    directly. ``file://<authority>/<path>`` carries an authority SQLite accepts only when it is
    empty or ``localhost`` (``file://localhost/abs/db`` is ``/abs/db``); any other authority is
    refused by SQLite itself, so there is no file to name and the empty string is returned.
    """
    if not body.startswith("//"):
        return body
    authority, separator, path = body[2:].partition("/")
    if authority not in ("", "localhost"):
        return ""
    result = separator + path if separator else ""
    # On Windows ``file:///C:/x.db`` is the drive path ``C:/x.db``: SQLite drops the leading
    # slash before a drive letter there, and keeping it would name ``/C:/x.db`` - a file the
    # engine never opens, so the single-instance lock would sit beside the wrong path. On
    # POSIX the same spelling is a literal ``/C:`` directory, so the strip is Windows-only.
    if (
        os.name == "nt"
        and len(result) > 2
        and result[0] == "/"
        and result[1].isalpha()
        and result[2] == ":"
    ):
        return result[1:]
    return result


def sqlite_url_file(url: str) -> str:
    """The file part of a SQLite URL, resolved the way the driver resolves it.

    The return value is the exact filename the driver receives - percent-encoding
    and ``#`` intact wherever the driver gets them intact - not a decoded path.

    ``DATABASE_URL`` is handed straight to SQLAlchemy, which reads everything after the first
    ``?`` as driver options rather than as part of the filename, so
    ``sqlite:////abs/backtests.db?timeout=30`` opens ``/abs/backtests.db``. Splitting the raw URL
    kept ``?timeout=30`` in the path, and a ``Path`` carrying it is not a file: a working database
    was reported as "Database file not found".

    Empty when the URL names no file (``sqlite://``, or a ``file:`` URI in ``mode=memory``); the
    caller decides what that means.

    ``sqlite:///file:/abs/db.db?uri=true`` is SQLAlchemy's URI form for the same database as
    ``sqlite:////abs/db.db``. The ``file:`` prefix is URI syntax the SQLite driver parses - and
    only when ``uri=true`` enables URI filenames: without it the driver opens a literal file
    named ``file:live.db``, so the prefix is kept. In URI mode the ``localhost`` authority of
    ``file://localhost/...`` is normalised away and ``mode=memory`` names an in-memory database,
    which has no file at all.

    ``#`` follows the same rule as percent-encoding: it is verbatim everywhere the driver
    receives it verbatim - a plain path ``sqlite:///db#x.db`` opens a file literally named
    ``db#x.db`` - but inside a ``file:`` URI in ``uri=true`` mode SQLite treats it as a
    fragment delimiter, so ``file:db#x.db`` names ``db``.

    Percent-decoding happens only where the driver itself decodes: inside a ``file:`` URI in
    ``uri=true`` mode, where SQLite unescapes ``%XX`` in the filename. A plain path - and the
    literal ``file:`` filename without URI mode - reaches ``sqlite3.connect`` verbatim, so
    ``sqlite:///my%20db.db`` opens a file literally named ``my%20db.db`` and this function keeps
    the encoding. Decoding it anyway would name a file the engine never opens.
    """
    head, _, query = url.partition("?")
    raw_part = head.split("///", 1)[1] if "///" in head else ""
    params = parse_qsl(query.partition("#")[0], keep_blank_values=True)
    uri_mode = any(
        key == "uri" and value.strip().lower() in _SQLITE_URI_TRUE_VALUES
        for key, value in params
    )
    if raw_part.startswith("file:"):
        if not uri_mode:
            return raw_part
        if any(
            key == "mode" and value.strip().lower() == "memory" for key, value in params
        ):
            # ``file:memdb1?mode=memory&cache=shared&uri=true`` is a named in-memory database.
            return ""
        return unquote(
            _sqlite_uri_file_path(raw_part[len("file:") :].partition("#")[0])
        )
    return raw_part


def _url_for_refusal(url: str, *, sqlite_path: str | None = None) -> str:
    """How ``DATABASE_URL`` is named in a refusal message - never the URL itself.

    A URL can carry credentials in its userinfo or secrets in its query
    string; a refusal must not paste either into the journal, an alert
    webhook or CLI output. A non-SQLite URL is named by its scheme only; a
    SQLite URL by the file path the resolver extracted from it.
    """
    if sqlite_path is not None:
        if sqlite_path:
            return f"SQLite file {sqlite_path!r}"
        return "a SQLite URL with no file path"
    return f"scheme {urlparse(url).scheme or '(no scheme)'!r}"


class DatabaseFileUnresolvableError(ValueError):
    """``DATABASE_URL`` does not name exactly one SQLite file the daemon can act on.

    Raised instead of guessing: the single-instance lock and the read-only
    preflight must sit beside the file the engine really opens, and a URL that
    names no file (in-memory, empty) or another dialect has no such file - a
    guessed path would exclude nobody.
    """


def _sqlite_url_requests_memory_db(url: str) -> bool:
    """True when the URL query asks SQLite for ``mode=memory``.

    ``sqlite_url_file`` already returns ``""`` for a ``file:`` URI in
    ``uri=true`` mode carrying ``mode=memory``; this distinguishes that named
    in-memory database (and ``sqlite://?mode=memory``) from a bare
    ``sqlite://`` that simply names no path.
    """
    _, _, query = url.partition("?")
    return any(
        key == "mode" and value.strip().lower() == "memory"
        for key, value in parse_qsl(query.partition("#")[0], keep_blank_values=True)
    )


def _sqlite_url_has_non_localhost_authority(url: str) -> bool:
    """True for a ``file://<authority>/...`` URI in ``uri=true`` mode whose
    authority is neither empty nor ``localhost``.

    ``_sqlite_uri_file_path`` returns ``""`` for those - SQLite itself refuses
    them - which ``sqlite_url_file`` cannot distinguish from a bare
    ``sqlite://``. This check names the cause for the refusal message.
    """
    head, _, query = url.partition("?")
    raw_part = head.split("///", 1)[1] if "///" in head else ""
    if not raw_part.startswith("file:"):
        return False
    params = parse_qsl(query.partition("#")[0], keep_blank_values=True)
    uri_mode = any(
        key == "uri" and value.strip().lower() in _SQLITE_URI_TRUE_VALUES
        for key, value in params
    )
    if not uri_mode:
        return False
    body = raw_part[len("file:") :]
    if not body.startswith("//"):
        return False
    authority = body[2:].partition("/")[0]
    return authority not in ("", "localhost")


def database_file_for_url(url: str) -> Path:
    """The SQLite file ``url`` makes SQLAlchemy open, canonicalised to its real path.

    Mirrors the engine exactly: the ``file:`` prefix is URI syntax only when
    ``uri=true`` is in the query (without it SQLite opens a literal file named
    ``file:...``), percent-encoding is decoded only inside a ``file:`` URI -
    a plain path keeps its ``%XX`` verbatim, the way the driver receives it -
    and relative paths resolve against the process cwd, the same base the
    engine uses. Symlinks are resolved so two spellings of one database select
    one file.

    Raises :class:`DatabaseFileUnresolvableError` when the URL names no file
    (``sqlite://``, ``:memory:``, a ``mode=memory`` URI) or is not SQLite at
    all: there is no file to act on, and guessing one would be a lock that
    excludes nobody.

    The parser edge cases this mirrors - ``file:`` URI authority rules,
    ``uri=true`` gating, ``#`` and ``%XX`` handling - are pinned by
    ``TestEngineParity`` in ``tests/live_runner/test_daemon_supervisor.py``,
    which creates real engines and the files they open. For the dominant
    plain-path spelling there is also a runtime check below: the filename
    must equal what ``make_url`` hands the driver, so a SQLAlchemy upgrade
    that splits the URL differently refuses at startup instead of moving
    the lock. ``file:`` URIs are exempt - the resolver decodes them the way
    the driver does, which ``make_url`` deliberately does not.
    """
    url = url.strip()
    if not _is_sqlite_url(url):
        raise DatabaseFileUnresolvableError(
            f"DATABASE_URL with {_url_for_refusal(url)} is not a SQLite URL; "
            "there is no SQLite file for the daemon's "
            "single-instance lock to sit beside"
        )
    extracted_path = sqlite_url_file(url)
    if extracted_path == ":memory:" or (
        not extracted_path and _sqlite_url_requests_memory_db(url)
    ):
        raise DatabaseFileUnresolvableError(
            f"DATABASE_URL {_url_for_refusal(url, sqlite_path=extracted_path)} "
            "is an in-memory SQLite database; the live daemon needs a file "
            "so its single-instance lock has somewhere to sit"
        )
    if not extracted_path:
        if _sqlite_url_has_non_localhost_authority(url):
            raise DatabaseFileUnresolvableError(
                f"DATABASE_URL {_url_for_refusal(url, sqlite_path=extracted_path)} "
                "names a non-localhost file: URI authority; SQLite accepts only an "
                "empty or localhost authority, so there is no file for the "
                "daemon's single-instance lock to sit beside"
            )
        raise DatabaseFileUnresolvableError(
            f"DATABASE_URL {_url_for_refusal(url, sqlite_path=extracted_path)} "
            "has no SQLite file path; refusing to guess one"
        )
    # Runtime parity for the dominant spelling: when the URL carries no
    # ``file:`` prefix, SQLAlchemy's own parser must hand the driver the same
    # filename this resolver did. A dialect or driver upgrade that splits the
    # URL differently fails here - at startup, before the lock is taken -
    # instead of silently moving the lock beside a file the daemon is not
    # trading. Paths starting with ``file:`` are exempt: with ``uri=true``
    # this resolver decodes them the way the driver does, which ``make_url``
    # deliberately does not; without it they are literal filenames where
    # neither side decodes, so the comparison would be vacuous anyway. The
    # engine-parity tests in ``TestEngineParity`` are the ``uri=true``
    # enforcement.
    url_head = url.split("?", 1)[0]
    raw_part = url_head.split("///", 1)[1] if "///" in url_head else ""
    if raw_part and not raw_part.startswith("file:"):
        try:
            engine_file = make_url(url).database
        except Exception as exc:  # the engine could not parse what we accepted - fail closed
            # The exception text is not included: SQLAlchemy's parse errors
            # echo the URL they failed on, credentials and query included.
            raise DatabaseFileUnresolvableError(
                f"DATABASE_URL {_url_for_refusal(url, sqlite_path=extracted_path)} "
                "could not be parsed by SQLAlchemy's own URL parser "
                f"({type(exc).__name__}); refusing to place the "
                "single-instance lock beside a file the engine may not open"
            ) from exc
        if engine_file != extracted_path:
            raise DatabaseFileUnresolvableError(
                f"DATABASE_URL {_url_for_refusal(url, sqlite_path=extracted_path)} "
                f"resolves to {extracted_path!r} here but SQLAlchemy's parser hands "
                f"the driver {engine_file!r}; refusing to place the "
                "single-instance lock beside a file the engine may not open"
            )
    return Path(extracted_path).resolve()


def database_lock_path(db_path: Path) -> Path:
    """``<db>.lock`` - the single-instance lock file beside a SQLite database.

    The one spelling of the lock's name and place: the daemon's
    ``live_runner.daemon_supervisor.daemon_lock_path`` and the backup tool's
    ``scripts/db_backup.daemon_lock_path`` both resolve through here, so a
    rename cannot leave one of them probing a file no daemon holds. The path
    is canonicalised through ``realpath`` first: a symlink can rename as well
    as redirect, and two spellings of one database must not be two locks.
    """
    resolved = Path(db_path).resolve()
    return resolved.with_name(f"{resolved.name}.lock")


def live_db_path() -> Path:
    """The live database file this process trades.

    The SQLite file ``DATABASE_URL`` names when it names one, resolved so the
    single-instance lock beside it (``live_runner.daemon_supervisor.daemon_lock_path``)
    sees the file the engine really opens. With no ``DATABASE_URL`` the default
    ``DATA_DIR/backtests.db`` is used, exactly as ``_create_database_engine``
    resolves it. A URL that names no file - in-memory, a bare ``sqlite://``, or
    another dialect - raises :class:`DatabaseFileUnresolvableError` rather than
    silently locking beside a database the daemon is not trading.
    """
    url = os.environ.get("DATABASE_URL", "").strip()
    if url:
        return database_file_for_url(url)
    return (DATA_DIR / DB_FILENAME).resolve()


def _create_database_engine() -> Any:
    url = os.environ.get("DATABASE_URL") or _default_database_url()
    # SQLite-specific connect args (and the WAL pragma listener) are only
    # meaningful for SQLite: passing check_same_thread/timeout to another
    # dialect is an error. This factory stays dialect-agnostic on purpose -
    # ``shared.database`` serves backtests and tools too - while the daemon's
    # file-based single-instance lock is what refuses non-SQLite URLs
    # (``database_file_for_url``).
    connect_args = (
        {"check_same_thread": False, "timeout": 30.0} if _is_sqlite_url(url) else {}
    )
    engine = create_engine(url, echo=False, connect_args=connect_args)
    if _is_sqlite_url(url):
        event.listen(engine, "connect", _configure_sqlite_connection)
    return engine


_ENGINE: Any = None
_ENGINE_LOCK = threading.Lock()
_WARNED_DRIFT = False


def _warn_if_data_dir_drifted() -> None:
    """Warn when this module's DATA_DIR diverged from shared.constants'.

    ``shared.constants.set_data_dir()`` is the only supported way to move the
    data directory: it re-binds ``database.DATA_DIR``/``DB_PATH`` and resets the
    engine. A direct ``constants.DATA_DIR = ...`` assignment (or any future
    second writer) leaves this module's by-value copy behind — every engine and
    session then silently keeps reading/writing the OLD directory. The check is
    warn-once and never raises: production behaviour must not depend on it, but
    the drift must be visible in the logs.
    """
    global _WARNED_DRIFT
    if _WARNED_DRIFT:
        return
    try:
        from shared import constants as _constants
    except Exception:  # pragma: no cover - constants is always importable here
        return
    if DATA_DIR != _constants.DATA_DIR:
        _WARNED_DRIFT = True
        logger.warning(
            "DATA_DIR drift detected: shared.database is using %s while "
            "shared.constants uses %s. Rebind via shared.constants.set_data_dir() "
            "only — direct assignment does not update the database paths.",
            DATA_DIR,
            _constants.DATA_DIR,
        )


def get_engine() -> Any:
    """Return the process-wide SQLAlchemy engine, creating it on first use.

    Lazy creation keeps imports side-effect free (no engine bound to a
    possibly stale DATA_DIR) while guaranteeing a single engine per process.
    An explicit ``ENGINE`` override (set by tests or embedders via
    ``shared.database.ENGINE = engine``) always wins — it is used as handed
    over, so the override owns its own pragmas (the test fixtures register
    ``_configure_sqlite_connection`` themselves).
    """
    global _ENGINE
    if ENGINE is not None:
        return ENGINE
    _warn_if_data_dir_drifted()
    if _ENGINE is None:
        with _ENGINE_LOCK:
            if _ENGINE is None:
                # _create_database_engine registers the SQLite pragma listener
                # itself; no second listener here (it would fire twice).
                _ENGINE = _create_database_engine()
    return _ENGINE


def reset_engine() -> None:
    """Dispose and forget the lazily created engine (test isolation helper)."""
    global _ENGINE
    with _ENGINE_LOCK:
        if _ENGINE is not None:
            with contextlib.suppress(Exception):
                _ENGINE.dispose()
        _ENGINE = None


def reset_initialized() -> None:
    """Forget that the schema was initialized (test isolation helper)."""
    global _DB_INITIALIZED
    with _DB_INIT_LOCK:
        _DB_INITIALIZED = False


def _configure_sqlite_connection(dbapi_connection: Any, _connection_record: Any) -> None:
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()


_DB_INIT_LOCK = threading.Lock()
_DB_INITIALIZED = False
_CACHED_GIT_SHA: str | None = None
_EXECUTABLE_COMMAND_KEYS = frozenset(
    {"argv", "cmd", "command", "commandline", "entrypoint", "executable", "shell"}
)
TASK_STATUS_VALUES = frozenset(
    {
        "queued",
        "starting",
        "running",
        "paused",
        "completed",
        "failed",
        "cancelled",
        "interrupted",
        "partial",
        "skipped",
        "manual_required",
        "cleanup_pending",
        "cleanup_exhausted",
    }
)
ACTIVE_TASK_STATUSES = frozenset({"queued", "starting", "running", "paused"})
FINAL_TASK_STATUSES = frozenset(
    {
        "completed",
        "failed",
        "cancelled",
        "interrupted",
        "partial",
        "skipped",
        "manual_required",
        "cleanup_pending",
        "cleanup_exhausted",
    }
)
_FINAL_TASK_STATUSES = FINAL_TASK_STATUSES
_TASK_STATUS_TO_EVIDENCE_STATUS = {
    "queued": VerificationEvidenceStatus.PARTIAL.value,
    "starting": VerificationEvidenceStatus.PARTIAL.value,
    "running": VerificationEvidenceStatus.PARTIAL.value,
    "paused": VerificationEvidenceStatus.PARTIAL.value,
    "completed": VerificationEvidenceStatus.SUCCESS.value,
    "failed": VerificationEvidenceStatus.FAILED.value,
    "cancelled": VerificationEvidenceStatus.SKIPPED.value,
    "interrupted": VerificationEvidenceStatus.FAILED.value,
    "partial": VerificationEvidenceStatus.PARTIAL.value,
    "skipped": VerificationEvidenceStatus.SKIPPED.value,
    "manual_required": VerificationEvidenceStatus.FAILED.value,
    "cleanup_pending": VerificationEvidenceStatus.PARTIAL.value,
    "cleanup_exhausted": VerificationEvidenceStatus.FAILED.value,
}


def normalize_task_status(status: object) -> str:
    normalized = str(status or "").strip().lower()
    if normalized not in TASK_STATUS_VALUES:
        raise ValueError(f"unknown task status: {status!r}")
    return normalized


def _strip_executable_command_fields(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: _strip_executable_command_fields(child)
            for key, child in value.items()
            if re.sub(r"[^a-z0-9]", "", str(key).lower()) not in _EXECUTABLE_COMMAND_KEYS
        }
    if isinstance(value, list):
        return [_strip_executable_command_fields(child) for child in value]
    if isinstance(value, tuple):
        return tuple(_strip_executable_command_fields(child) for child in value)
    return value


def is_final_task_status(status: object) -> bool:
    """True when ``status`` is a known final background-task status."""
    try:
        return normalize_task_status(status) in FINAL_TASK_STATUSES
    except ValueError:
        return False


_MANUAL_VALIDATION_CATEGORIES = {
    "discord",
    "discord_bot",
    "scheduler",
    "service",
    "daemon",
    "websocket",
    "provider",
    "live",
}


class BacktestRecord(SQLModel, table=True):
    __tablename__ = "backtests"

    id: str = Field(primary_key=True)
    strategies: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    engine: str = Field(default="native", index=True)
    backtest_start: str = Field(default="")
    backtest_end: str = Field(default="")
    data: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    initial_capital: float = Field(default=100_000.0)
    parameters: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    tags_json: list[str] = Field(
        default_factory=list,
        sa_column=Column("tags", JSON, nullable=False, server_default=text("'[]'")),
    )
    stats: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    notes: str = Field(default="")
    created_at: str = Field(default="", index=True)
    equity_curve: list[dict[str, Any]] = Field(
        default_factory=list,
        # Production has this column NULLABLE with DEFAULT '[]'; the model says NOT NULL. The
        # nullability difference is left alone on purpose - narrowing it is a separate decision, and
        # a model that claimed NOT NULL where production allows NULL is a much smaller problem than
        # one that writes where it cannot.
        sa_column=Column("equity_curve", JSON, nullable=False, server_default=text("'[]'")),
    )
    # These four columns have existed in the physical table for some time - NOT NULL, with defaults
    # 0.0/0.0/0.0/1.0 - but the model never mapped them. Two consequences, both live:
    #
    #   * every INSERT took `DEFAULT 0.0`, so the fabricated 0.0 a corpus audit kept finding
    #     was **manufactured by the schema**, not by a legacy backward-compatibility path;
    #   * `session.merge()` issues an UPDATE over *mapped* columns only, so re-saving a backtest
    #     with freshly computed stats left the scalar column at its old value forever - so the JSON
    #     `stats` blob and the scalar column could disagree permanently, by construction.
    #
    # Mapped here so the columns can hold what the code computed. The defaults match the physical
    # definitions exactly, so a row that says nothing still stores what it stored before.
    # `Field(default=...)` is a *Python-side* default only, so `create_all` would produce NOT NULL
    # columns with **no database default** - a schema that diverges from production's, where these
    # carry DEFAULT 0.0/0.0/0.0/1.0. Any INSERT not going through the ORM would then fail outright,
    # and a fresh install would not match the database it is supposed to replace. So the defaults
    # are declared at the schema level too, matching production exactly - verified read-only
    # against the production database.
    sharpe_ratio: float = Field(
        default=0.0,
        sa_column=Column("sharpe_ratio", Float, nullable=False, server_default="0.0"),
    )
    psr: float = Field(
        default=0.0,
        sa_column=Column("psr", Float, nullable=False, server_default="0.0"),
    )
    cagr: float = Field(
        default=0.0,
        sa_column=Column("cagr", Float, nullable=False, server_default="0.0"),
    )
    p_value: float = Field(
        default=1.0,
        sa_column=Column("p_value", Float, nullable=False, server_default="1.0"),
    )


class PortfolioRecord(SQLModel, table=True):
    __tablename__ = "portfolios"

    id: str = Field(primary_key=True)
    name: str = Field(default="", index=True)
    created_at: str = Field(default="", index=True)
    account_capital: float = Field(default=100_000.0)
    combined_stats: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    combined_equity: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    strategy_contributions: list[dict[str, Any]] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
    )
    component_contributions: list[dict[str, Any]] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
    )
    trades: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))

    @classmethod
    def from_portfolio(cls, portfolio: PortfolioModel) -> "PortfolioRecord":
        return cls(
            id=str(portfolio.id),
            name=portfolio.name,
            created_at=portfolio.created_at,
            account_capital=portfolio.account_capital,
            combined_stats=portfolio.combined_stats or {},
            combined_equity=portfolio.combined_equity or [],
            strategy_contributions=portfolio.strategy_contributions or [],
            component_contributions=portfolio.component_contributions or [],
            trades=portfolio.trades or [],
        )

    def to_portfolio(self, components: list["PortfolioComponentRecord"]) -> PortfolioModel:
        return PortfolioModel(
            id=self.id,
            name=self.name or "",
            created_at=self.created_at or "",
            account_capital=float(self.account_capital or 100_000.0),
            components=[item.to_model() for item in components],
            combined_stats=self.combined_stats or {},
            combined_equity=self.combined_equity or [],
            strategy_contributions=self.strategy_contributions or [],
            component_contributions=self.component_contributions or [],
            trades=self.trades or [],
        )


class PortfolioComponentRecord(SQLModel, table=True):
    __tablename__ = "portfolio_components"

    id: int | None = Field(default=None, primary_key=True)
    portfolio_id: str = Field(foreign_key="portfolios.id", index=True)
    component_id: str = Field(default="", index=True)
    strategy_name: str = Field(default="", index=True)
    symbol: str = Field(default="", index=True)
    timeframe: str = Field(default="", index=True)
    weight: float = Field(default=1.0)
    risk_config: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    settings: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    backtest_id: str = Field(default="", index=True)

    @classmethod
    def from_model(
        cls,
        *,
        portfolio_id: str,
        component_id: str,
        component: PortfolioComponentModel,
    ) -> "PortfolioComponentRecord":
        return cls(
            portfolio_id=portfolio_id,
            component_id=component_id,
            strategy_name=component.strategy_name,
            symbol=component.symbol,
            timeframe=component.timeframe,
            weight=component.weight,
            risk_config=component.risk_config or {},
            settings=component.settings or {},
            backtest_id=str(component.backtest_id or ""),
        )

    def to_model(self) -> PortfolioComponentModel:
        return PortfolioComponentModel(
            strategy_name=self.strategy_name or "",
            symbol=self.symbol or "",
            timeframe=self.timeframe or "1h",
            weight=float(self.weight or 1.0),
            risk_config=self.risk_config or {},
            settings=self.settings or {},
            backtest_id=self.backtest_id or None,
        )


_BACKTESTS_FK = "backtests.id"


class TradeRecord(SQLModel, table=True):
    __tablename__ = "trades"

    id: int | None = Field(default=None, primary_key=True)
    backtest_id: str = Field(foreign_key=_BACKTESTS_FK, index=True)
    trade_nr: int = Field(index=True)
    symbol: str = Field(default="", index=True)
    direction: str = Field(default="LONG")
    entry_time: str = Field(default="", index=True)
    entry_price: float = Field(default=0.0)
    quantity: float = Field(default=0.0)
    position_size: float | None = Field(default=None)
    risk_amount: float | None = Field(default=None)
    risk_percent: float | None = Field(default=None)
    exits: list[dict[str, Any]] = Field(
        default_factory=list, sa_column=Column(JSON, nullable=False)
    )
    pnl: float = Field(default=0.0)
    pnl_pct: float | None = Field(default=None)
    fees: float | None = Field(default=None)
    net_pnl: float | None = Field(default=None)
    r_multiple: float | None = Field(default=None)
    mae: float | None = Field(default=None)
    mfe: float | None = Field(default=None)
    holding_bars: int | None = Field(default=None)
    exit_reason: str | None = Field(default=None)
    meta: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    tags: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))


class EquityPoint(SQLModel, table=True):
    __tablename__ = "equity_points"

    id: int | None = Field(default=None, primary_key=True)
    backtest_id: str = Field(foreign_key=_BACKTESTS_FK, index=True)
    time: str = Field(sa_column=Column(String, index=True))
    equity: float = Field(default=0.0)


class DrawingRecord(SQLModel, table=True):
    __tablename__ = "drawings"

    id: int | None = Field(default=None, primary_key=True)
    backtest_id: str = Field(foreign_key=_BACKTESTS_FK, index=True)
    trade_nr: int | None = Field(default=None, index=True)
    type: str = Field(default="", index=True)
    data: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))


class IndicatorRecord(SQLModel, table=True):
    __tablename__ = "indicators"

    id: int | None = Field(default=None, primary_key=True)
    backtest_id: str = Field(foreign_key=_BACKTESTS_FK, index=True)
    series_nr: int = Field(default=0, index=True)
    data: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))


class GridRecord(SQLModel, table=True):
    """Model for grid strategy tester results stored in SQLite."""

    __tablename__ = "grid_results"

    id: str = Field(primary_key=True)
    strategy: str = Field(index=True)
    created_at: str = Field(default="", index=True)
    symbols_json: list[str] = Field(
        default_factory=list,
        sa_column=Column("symbols", JSON, nullable=False),
    )
    timeframes_json: list[str] = Field(
        default_factory=list,
        sa_column=Column("timeframes", JSON, nullable=False),
    )
    results_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column("results", JSON, nullable=False),
    )
    engine: str = Field(default="native", index=True)


def _utcnow_naive() -> datetime:
    """Timezone-aware UTC now, stored naive to keep the existing schema."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utcnow_naive() -> datetime:
    """Public alias for :func:`_utcnow_naive`.

    The viewer needs the same clock the database writes with, and reaching into
    a private name from another module is how two clocks start to drift.
    """
    return _utcnow_naive()


def _normalize_optional_id(value: Any) -> str | None:
    """Normalize an optional external id to a real ``None`` or a clean string.

    Missing values (``None``), empty strings and whitespace-only strings all
    collapse to ``None`` so they stay real SQL ``NULL`` (never the literal
    ``"None"``). Any present value becomes its stripped string form.
    """
    if value is None:
        return None
    normalized = str(value).strip()
    return normalized or None


def _lift_optional_float(value: Any) -> float | None:
    """A metadata value as a float column, or ``None`` when it is not one.

    The quote snapshot columns are a projection of untrusted signal metadata:
    a malformed value must degrade to NULL (the raw value stays in
    ``metadata_json``), never raise inside ``save_live_signal`` and never be
    stored as a number the broker did not send.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _lift_optional_text(value: Any) -> str | None:
    """A metadata value as a text column, or ``None`` when absent/blank."""
    if value is None:
        return None
    text_value = str(value).strip()
    return text_value or None


def _lift_optional_datetime(value: Any) -> datetime | None:
    """A metadata timestamp (datetime or ISO-8601 text) as a datetime column.

    Naive values are read as UTC, the same convention ``timestamp`` uses on
    the way in. Anything unparseable degrades to ``None``: a timestamp that
    cannot be read is "unknown", not "now".
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    try:
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (OverflowError, ValueError, TypeError):
        # Producer-controlled stamps can name dates no datetime can hold
        # (e.g. year 1 with a non-UTC offset); "unknown", never a raise.
        return None


#: Metadata keys projected into the ``live_signals`` quote-snapshot columns
#: (#134). The #125 entry-deviation gate writes all of them on accepted
#: entries; exits and pre-gate refusals leave them absent, which the columns
#: record as NULL.
_LIVE_SIGNAL_QUOTE_FLOAT_METADATA_KEYS = (
    "entry_quote_bid",
    "entry_quote_ask",
    "entry_quote_price",
)
_LIVE_SIGNAL_QUOTE_TEXT_METADATA_KEYS = (
    "entry_quote_side",
    "entry_quote_source",
    "entry_quote_time_source",
)

#: Metadata keys projected into the ``live_signals`` timing columns (#134).
#: ``received_at`` is the producer-stated time (Discord message ``created_at``);
#: ``signal_timestamp`` is the fallback producer stamp internal/replay signals
#: carry. ``received_at_local`` is stamped by the Discord source when this
#: process handled the message. ``timestamp`` is deliberately NOT a fallback:
#: it is ambiguous producer-vs-processing time.
_LIVE_SIGNAL_PRODUCER_AT_METADATA_KEYS = ("received_at", "signal_timestamp")
_LIVE_SIGNAL_TIMING_METADATA_KEYS = {
    "producer_at": _LIVE_SIGNAL_PRODUCER_AT_METADATA_KEYS,
    "message_received_at": ("received_at_local",),
}


def _live_signal_quote_snapshot_fields(metadata: Mapping[str, Any]) -> dict[str, Any]:
    """Column values for the #134 quote snapshot, lifted from signal metadata.

    Analytics only: this projection runs inside the order path, so it must
    never raise - a malformed producer value degrades the whole snapshot to
    NULLs with a warning rather than vetoing the trade.
    """
    field_names = (
        list(_LIVE_SIGNAL_QUOTE_FLOAT_METADATA_KEYS)
        + list(_LIVE_SIGNAL_QUOTE_TEXT_METADATA_KEYS)
        + ["entry_quote_time"]
        + list(_LIVE_SIGNAL_TIMING_METADATA_KEYS)
    )
    fields: dict[str, Any] = {name: None for name in field_names}
    try:
        for key in _LIVE_SIGNAL_QUOTE_FLOAT_METADATA_KEYS:
            fields[key] = _lift_optional_float(metadata.get(key))
        for key in _LIVE_SIGNAL_QUOTE_TEXT_METADATA_KEYS:
            fields[key] = _lift_optional_text(metadata.get(key))
        fields["entry_quote_time"] = _lift_optional_datetime(
            metadata.get("entry_quote_time")
        )
        for column, keys in _LIVE_SIGNAL_TIMING_METADATA_KEYS.items():
            value = None
            for key in keys:
                value = _lift_optional_datetime(metadata.get(key))
                if value is not None:
                    break
            fields[column] = value
    except Exception:
        logger.warning(
            "Live signal quote snapshot projection failed; storing NULLs",
            extra={"data": {"error": "projection_failed"}},
            exc_info=True,
        )
        return {name: None for name in field_names}
    return fields


class LiveSignalModel(SQLModel, table=True):
    __tablename__ = "live_signals"

    id: str = Field(primary_key=True, default_factory=lambda: str(uuid4()))
    # Declared here, not only by `_migrate_schema`. A schema built by `create_all` used to have no
    # foreign key on this column at all, so whether an orphan signal was even possible depended on
    # which path created the database - and two test fixtures were relying on the difference. The
    # migration still exists because SQLite cannot add a foreign key to an existing table; it now
    # only has work to do on databases that predate this declaration.
    deployment_id: str = Field(foreign_key="live_deployments.id", index=True)
    symbol: str = Field(index=True)
    action: str = Field(index=True)
    theoretical_price: float = Field(default=0.0)
    timestamp: datetime = Field(index=True)
    # Production stores DEFAULT 'internal' on this column; the model declared only the Python-side
    # default, so a fresh install produced a NOT NULL column with no database default. `index` moves
    # onto the Column because SQLAlchemy rejects it on Field when `sa_column` is given.
    source: str = Field(
        default="internal",
        sa_column=Column("source", String, nullable=False, index=True,
                         server_default=text("'internal'")),
    )
    broker_order_id: str = Field(
        default="",
        sa_column=Column("broker_order_id", String, nullable=False, index=True,
                         server_default=text("''")),
    )
    discord_message_id: str | None = Field(
        default=None,
        sa_column=Column("discord_message_id", String, nullable=True, index=True),
    )
    # C1: idempotency key for non-Discord signals (internal/replay). Discord
    # redeliveries dedup on (deployment_id, discord_message_id); everything
    # else carries a producer-stable key here so a redelivery returns the
    # canonical row instead of opening a second broker order.
    idempotency_key: str | None = Field(
        default=None,
        sa_column=Column("idempotency_key", String, nullable=True, index=True),
    )
    # ── Quote snapshot and timing (#134) ──────────────────────────────────────
    #
    # The #125 entry-deviation gate already writes the broker quote it judged
    # into signal metadata (`entry_quote_*`). These columns project the same
    # values so the slippage decomposition can join on them without parsing
    # JSON, and so a fill whose signal carries no snapshot is visibly flagged
    # rather than silently zero. All nullable: exits never see the gate, and
    # rows written before this change have no snapshot - "no snapshot" must
    # stay distinguishable from "snapshot at zero".
    entry_quote_bid: float | None = Field(default=None, nullable=True)
    entry_quote_ask: float | None = Field(default=None, nullable=True)
    entry_quote_side: str | None = Field(default=None, nullable=True)
    entry_quote_price: float | None = Field(default=None, nullable=True)
    entry_quote_time: datetime | None = Field(default=None, nullable=True)
    entry_quote_source: str | None = Field(default=None, nullable=True)
    entry_quote_time_source: str | None = Field(default=None, nullable=True)
    # Timing chain for one order: when the producer stamped the signal
    # (Discord message ``created_at``), when this process received it, when the
    # order request was sent to the broker and when the broker answered. The
    # last two are written by ``set_live_signal_broker_order_id`` after the
    # submit call returns; a signal whose order outcome is unknown keeps them
    # NULL, which is exactly the flag a later audit needs.
    producer_at: datetime | None = Field(default=None, nullable=True)
    message_received_at: datetime | None = Field(default=None, nullable=True)
    order_submitted_at: datetime | None = Field(default=None, nullable=True)
    broker_ack_at: datetime | None = Field(default=None, nullable=True)
    metadata_json: dict[str, Any] = Field(
        default_factory=dict, sa_column=Column("metadata", JSON, nullable=False)
    )

    @classmethod
    def from_live_signal(cls, signal: LiveSignal) -> "LiveSignalModel":
        discord_msg_id = _normalize_optional_id(signal.metadata.get("discord_message_id"))
        broker_order_id = _normalize_optional_id(signal.metadata.get("broker_order_id")) or ""
        idempotency_key = _normalize_optional_id(signal.metadata.get("idempotency_key"))
        metadata = dict(signal.metadata)
        if BROKER_ORDER_CONFLICTS_KEY in metadata:
            # The conflict ledger is the only writer of this key; a producer must not be able
            # to pre-seed or forge the list of untracked broker orders.
            logger.warning(
                "Dropping producer-supplied %s from live signal metadata (signal_id=%s)",
                BROKER_ORDER_CONFLICTS_KEY,
                signal.id,
            )
            del metadata[BROKER_ORDER_CONFLICTS_KEY]

        return cls(
            id=str(signal.id),
            deployment_id=signal.deployment_id,
            symbol=signal.symbol,
            action=signal.action,
            theoretical_price=signal.theoretical_price,
            timestamp=(
                signal.timestamp.replace(tzinfo=timezone.utc)
                if signal.timestamp.tzinfo is None
                else signal.timestamp.astimezone(timezone.utc)
            ),
            source=str(signal.metadata.get("source", "internal")),
            broker_order_id=broker_order_id or "",
            discord_message_id=discord_msg_id,
            idempotency_key=idempotency_key,
            **_live_signal_quote_snapshot_fields(signal.metadata),
            metadata_json=metadata,
        )

    def to_live_signal(self) -> LiveSignal:
        return LiveSignal(
            id=self.id,
            deployment_id=self.deployment_id,
            symbol=self.symbol,
            action=self.action,
            theoretical_price=self.theoretical_price,
            timestamp=self.timestamp,
            metadata={
                **(self.metadata_json or {}),
                "source": self.source or "internal",
                **(
                    {"discord_message_id": self.discord_message_id}
                    if self.discord_message_id
                    else {}
                ),
            },
        )


class LiveExecutionModel(SQLModel, table=True):
    __tablename__ = "live_executions"

    id: str = Field(primary_key=True)
    signal_id: str = Field(foreign_key="live_signals.id", index=True)
    actual_price: float = Field(default=0.0)
    filled_qty: float = Field(default=0.0)
    # NULL is "fee not known yet" and 0.0 a known zero (#124). Nullable with no default, for the
    # same reason as `actual_price_observed`: a default would fabricate a fee nobody stated.
    # `_make_live_executions_commission_nullable` relaxes the NOT NULL a legacy table carries.
    commission: float | None = Field(default=None, nullable=True)
    timestamp: datetime = Field(index=True)
    broker_order_id: str = Field(index=True)
    dedupe_key: str | None = Field(
        default=None,
        sa_column=Column("dedupe_key", String, nullable=True, unique=True, index=True),
    )
    # The broker's own per-fill id. Nullable and unindexed on purpose: it is *evidence*, not a
    # uniqueness constraint - `dedupe_key` is what enforces uniqueness, and indexing this would
    # invite reading it as one. Adapters with no such id leave it NULL.
    broker_fill_id: int | None = Field(default=None, nullable=True)
    # The broker's per-position id the fill belongs to (cTrader `deal.positionId`, #422).
    # Same contract as `broker_fill_id`: evidence, not a constraint - nullable, unindexed,
    # and NULL both for adapters with no such id and for rows written before the column.
    broker_position_id: int | None = Field(default=None, nullable=True)
    # Whether `actual_price` is a price the broker stated: `observed`, `sent_bad`,
    # `absent`, or - for a reconcile remainder - `derived` / `derived_unavailable`.
    # Nullable and with no database default: a row written before this column existed has no
    # verdict, and "no verdict" must not be fabricated into "observed".
    actual_price_observed: str | None = Field(default=None, nullable=True)
    # Order context for the slippage decomposition (#134): the broker's own
    # order-type label and the quantity the order requested, in the same qty
    # units as `filled_qty`. Both stay NULL when the broker payload does not
    # state them - never an invented value.
    order_type: str | None = Field(default=None, nullable=True)
    requested_qty: float | None = Field(default=None, nullable=True)

    @classmethod
    def from_live_execution(cls, execution: LiveExecution) -> "LiveExecutionModel":
        return cls(
            id=str(execution.id),
            signal_id=str(execution.signal_id),
            actual_price=execution.actual_price,
            filled_qty=execution.filled_qty,
            # The write guard again at the persistence boundary (#285): `LiveExecution`
            # already validates, but `model_construct` or a future caller could bypass
            # it, and a wrong-sign commission silently flips `gross - commission` PnL.
            # SQLModel table models do not run pydantic validators, so the check is
            # explicit here - the funnel every save path (plain and cumulative) uses.
            commission=validate_commission_cost(execution.commission),
            timestamp=execution.timestamp,
            broker_order_id=execution.broker_order_id,
            dedupe_key=(str(execution.dedupe_key).strip() or None)
            if execution.dedupe_key is not None
            else None,
            broker_fill_id=execution.broker_fill_id,
            broker_position_id=execution.broker_position_id,
            actual_price_observed=execution.actual_price_observed,
            order_type=_lift_optional_text(execution.order_type),
            requested_qty=(
                _lift_optional_float(execution.requested_qty)
                if execution.requested_qty is not None
                else None
            ),
        )

    def to_live_execution(self) -> LiveExecution:
        """Rehydrate the domain model — the ``commission`` guard runs again on read.

        ``LiveExecution`` validates ``commission`` (#285), so a row stored before the
        guard existed (or written around it, e.g. via ``session.add``) with a negative
        cost raises ``ValidationError`` here instead of silently flipping
        ``gross - commission`` net PnL. ``init_db``'s one-time
        ``_migrate_ctrader_commission_to_cost`` ``abs``-converted legacy negatives on
        resolved cTrader accounts — orphan rows whose broker cannot be determined are
        skipped — so this fires on corrupt data or such orphans.
        """
        return LiveExecution(
            id=self.id,
            signal_id=self.signal_id,
            actual_price=self.actual_price,
            filled_qty=self.filled_qty,
            commission=self.commission,
            timestamp=self.timestamp,
            broker_order_id=self.broker_order_id,
            dedupe_key=self.dedupe_key,
            broker_fill_id=self.broker_fill_id,
            broker_position_id=self.broker_position_id,
            actual_price_observed=self.actual_price_observed,
            order_type=self.order_type,
            requested_qty=self.requested_qty,
        )


class LiveSignalRejectionModel(SQLModel, table=True):
    """A live signal refused before its order reached the broker (#134).

    Rejections are part of the cost picture a later slippage model needs: a
    signal the entry-deviation gate refused still carries the quote it was
    judged against, and a signal refused earlier still carries its provenance
    and timing. These rows deliberately live OUTSIDE ``live_signals``: a
    ``live_signals`` row asserts "an order may exist for this signal", which
    dedupe, reconciliation and recovery all rely on. A rejection has no order,
    so it gets its own table rather than a status column that every one of
    those readers would have to learn to ignore.

    The quote/timing columns mirror the ``live_signals`` #134 projection so a
    rejection and an accepted signal answer the same questions. All nullable:
    a refusal before the gate ran has no quote, and "no quote" must stay
    distinguishable from "quote at zero".
    """

    __tablename__ = "live_signal_rejections"

    id: str = Field(primary_key=True, default_factory=lambda: str(uuid4()))
    deployment_id: str = Field(foreign_key="live_deployments.id", index=True)
    # The in-memory ``LiveSignal.id`` that was refused. Not a foreign key:
    # refused signals never get a ``live_signals`` row.
    signal_id: str = Field(index=True)
    symbol: str = Field(index=True)
    action: str
    theoretical_price: float = Field(default=0.0)
    # When the daemon evaluated the signal (``LiveSignal.timestamp``).
    timestamp: datetime = Field(index=True)
    # Where the refusal happened (e.g. ``prepare``, ``prepare_exit``) and why
    # (``str(exc)``). ``gate_rejection_rule`` carries the entry-deviation
    # gate's rule name when the refusal came from it.
    stage: str
    reason: str = Field(sa_column=Column("reason", Text, nullable=False))
    gate_rejection_rule: str | None = Field(default=None, nullable=True)
    source: str = Field(default="internal")
    discord_message_id: str | None = Field(default=None, nullable=True)
    idempotency_key: str | None = Field(default=None, nullable=True)
    producer_at: datetime | None = Field(default=None, nullable=True)
    message_received_at: datetime | None = Field(default=None, nullable=True)
    entry_quote_bid: float | None = Field(default=None, nullable=True)
    entry_quote_ask: float | None = Field(default=None, nullable=True)
    entry_quote_side: str | None = Field(default=None, nullable=True)
    entry_quote_price: float | None = Field(default=None, nullable=True)
    entry_quote_time: datetime | None = Field(default=None, nullable=True)
    entry_quote_source: str | None = Field(default=None, nullable=True)
    entry_quote_time_source: str | None = Field(default=None, nullable=True)
    # Content hash making a redelivery of the same refused signal a no-op
    # instead of a second row (same contract as ``live_signals`` dedupe).
    dedupe_key: str | None = Field(
        default=None,
        sa_column=Column("dedupe_key", String, nullable=True, unique=True, index=True),
    )
    metadata_json: dict[str, Any] = Field(
        default_factory=dict, sa_column=Column("metadata", JSON, nullable=False)
    )


class LiveBalanceModel(SQLModel, table=True):
    __tablename__ = "live_balances"

    id: str = Field(primary_key=True)
    account_id: str = Field(index=True)
    timestamp: datetime = Field(index=True)
    balance: float = Field(default=0.0)
    equity: float = Field(default=0.0)

    @classmethod
    def from_live_balance(cls, record: LiveBalanceRecord) -> "LiveBalanceModel":
        return cls(
            id=str(record.id),
            account_id=record.account_id,
            timestamp=record.timestamp,
            balance=record.balance,
            equity=record.equity,
        )

    def to_live_balance(self) -> LiveBalanceRecord:
        return LiveBalanceRecord(
            id=self.id,
            account_id=self.account_id,
            timestamp=self.timestamp,
            balance=self.balance,
            equity=self.equity,
        )


class LiveLossBreakerStateModel(SQLModel, table=True):
    """One loss circuit-breaker row per scope (#301); see LiveLossBreakerRecord."""

    __tablename__ = "live_loss_breaker_state"

    scope: str = Field(primary_key=True)
    account_id: str = Field(index=True)
    utc_day: str
    day_start_equity: float
    peak_equity: float
    daily_breached: bool = Field(default=False)
    drawdown_breached: bool = Field(default=False)
    last_equity: float | None = Field(default=None)
    last_observed_at: datetime | None = Field(default=None)
    # Deployment scopes only: the anchored base the synthetic equity is
    # measured from (``equity = equity_anchor + own trading P&L``). NULL on
    # account scopes and on deployment rows not yet anchored; the first
    # anchored observation fills it and it is never rewritten by ``observe``.
    equity_anchor: float | None = Field(default=None)
    breach_detail_json: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSON, nullable=True)
    )
    updated_at: datetime = Field(default_factory=_utcnow_naive)

    @classmethod
    def from_record(cls, record: LiveLossBreakerRecord) -> "LiveLossBreakerStateModel":
        return cls(
            scope=record.scope,
            account_id=record.account_id,
            utc_day=record.utc_day,
            day_start_equity=record.day_start_equity,
            peak_equity=record.peak_equity,
            daily_breached=record.daily_breached,
            drawdown_breached=record.drawdown_breached,
            last_equity=record.last_equity,
            last_observed_at=record.last_observed_at,
            equity_anchor=record.equity_anchor,
            breach_detail_json=record.breach_detail,
        )

    def to_record(self) -> LiveLossBreakerRecord:
        return LiveLossBreakerRecord(
            scope=self.scope,
            account_id=self.account_id,
            utc_day=self.utc_day,
            day_start_equity=self.day_start_equity,
            peak_equity=self.peak_equity,
            daily_breached=bool(self.daily_breached),
            drawdown_breached=bool(self.drawdown_breached),
            last_equity=self.last_equity,
            last_observed_at=self.last_observed_at,
            equity_anchor=self.equity_anchor,
            breach_detail=self.breach_detail_json,
        )


class LiveAccountModel(SQLModel, table=True):
    __tablename__ = "live_accounts"

    id: str = Field(primary_key=True)
    broker: str = Field(index=True)
    name: str = Field(default="", index=True)
    ctid: str | None = Field(default=None, index=True)
    broker_login: str | None = Field(default=None, index=True)
    is_demo: bool = Field(
        default=False,
        sa_column=Column("is_demo", Boolean, nullable=False, index=True, server_default=text("0")),
    )

    @classmethod
    def from_live_account(cls, account: LiveAccountConfig) -> "LiveAccountModel":
        return cls(
            id=account.id,
            broker=account.broker,
            name=account.name,
            ctid=account.ctid,
            broker_login=account.broker_login,
        )

    def to_live_account(self) -> LiveAccountConfig:
        return LiveAccountConfig(
            id=self.id,
            broker=self.broker,
            name=self.name,
            ctid=self.ctid or "",
            broker_login=self.broker_login or "",
        )


class LiveAdapterStateModel(SQLModel, table=True):
    """Small persisted key/value store for adapter runtime state.

    Adapters need a durable place for pass-to-pass bookkeeping that is not a
    signal, an execution or an account attribute - e.g. the Alpaca
    re-protect reconciliation watermark (#350 review). ``id`` is
    ``"{account_id}|{key}"`` so one account can hold several keys; neither
    part may contain ``|`` (rejected by the accessors), which keeps the
    concatenation unambiguous - ``("a|b", "c")`` and ``("a", "b|c")`` can
    never alias one row. ``account_id`` is the same id the account
    order-placement lock uses (``order_placement_account_id`` /
    ``live_accounts.id`` for Alpaca), so two spellings of one account cannot
    split its state across rows. #415 (cTrader) adopts this definition
    verbatim: keep the id format and the account-id convention stable once
    rows exist - there is no migration framework, the table comes from
    ``create_all``.
    """

    __tablename__ = "live_adapter_state"

    id: str = Field(primary_key=True)
    account_id: str = Field(index=True)
    key: str = Field(index=True)
    value_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column("value", JSON, nullable=False),
    )
    updated_at: datetime = Field(default_factory=_utcnow_naive)


def _adapter_state_part(value: Any, field_name: str) -> str:
    """One ``live_adapter_state`` key part, or a refusal.

    ``|`` is the id separator, so a part containing it would make
    ``("a|b", "c")`` and ``("a", "b|c")`` the same row; empty parts can
    never name a row either.
    """
    normalized = str(value or "").strip()
    if not normalized:
        raise ValueError(f"adapter state {field_name} is required")
    if "|" in normalized:
        raise ValueError(
            f"adapter state {field_name} must not contain '|': it is the "
            "row-id separator"
        )
    return normalized


def _adapter_state_id(account_id: str, key: str) -> str:
    return f"{account_id}|{key}"


def get_live_adapter_state(account_id: str, key: str) -> dict[str, Any] | None:
    """The persisted value for ``(account_id, key)``, or ``None`` when unset.

    ``account_id`` is the id the account order-placement lock uses
    (``order_placement_account_id``); ``key`` is a free-form namespaced key
    under the broker prefix convention (``alpaca_…``, ``ctrader_…``).
    """
    normalized_account_id = str(account_id or "").strip()
    normalized_key = str(key or "").strip()
    if not normalized_account_id or not normalized_key:
        return None
    _adapter_state_part(normalized_account_id, "account_id")
    _adapter_state_part(normalized_key, "key")
    init_db()
    state_id = _adapter_state_id(normalized_account_id, normalized_key)
    with get_session() as session:
        record = session.get(LiveAdapterStateModel, state_id)
    if record is None or not isinstance(record.value_json, dict):
        return None
    return dict(record.value_json)


def set_live_adapter_state(
    account_id: str, key: str, value: Mapping[str, Any]
) -> None:
    """Persist ``value`` for ``(account_id, key)``, replacing any earlier one."""
    normalized_account_id = _adapter_state_part(account_id, "account_id")
    normalized_key = _adapter_state_part(key, "key")
    init_db()
    state_id = _adapter_state_id(normalized_account_id, normalized_key)
    with get_session() as session:
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        record = session.get(LiveAdapterStateModel, state_id)
        if record is None:
            record = LiveAdapterStateModel(
                id=state_id,
                account_id=normalized_account_id,
                key=normalized_key,
            )
            session.add(record)
        record.value_json = dict(value)
        record.updated_at = _utcnow_naive()
        session.add(record)
        session.commit()


class LiveControlAuditModel(SQLModel, table=True):
    """Durable record of every state-changing live control.

    Arming, stopping, re-pointing and deleting a live deployment are the
    operations with real consequences, and until now nothing recorded that they
    happened. The request log is a debug line: it is not queryable, it does not
    survive a log rotation, and it cannot answer "what changed, and when".

    ``actor`` is attribution by claim, not authentication - this platform has no
    auth, so the value comes from an operator-supplied header and is only as
    trustworthy as the operator. It is recorded rather than inferred because an
    unattributed change is worse than a self-declared one.
    """

    __tablename__ = "live_control_audit"

    id: str = Field(primary_key=True)
    created_at: datetime = Field(default_factory=_utcnow_naive, index=True)
    actor: str = Field(default="unknown", index=True)
    action: str = Field(index=True)
    target_type: str = Field(index=True)
    target_id: str = Field(index=True)
    succeeded: bool = Field(default=True, index=True)
    detail_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column("detail", JSON, nullable=False),
    )


#: Reserved ``scope`` of the halt that covers every account. Refused as an account
#: id on both sides: the account row cannot be created with it (see
#: :func:`_assert_not_reserved_kill_switch_scope`), and a halt scope spelled that
#: way is the platform-wide halt rather than one account's. An account literally
#: named ``global`` would otherwise be indistinguishable from the halt that covers
#: everything, and halting it would halt the world.
KILL_SWITCH_GLOBAL_SCOPE = "global"

#: The halt modes, least restrictive first.
#:
#: ``entries``  refuse new entries. Working orders and open positions are left
#:              alone, so an operator can stop adding risk without liquidating.
#: ``orders``   also cancel every working order.
#: ``flatten``  also close every open position and sweep the protections the
#:              flatten orphaned.
#:
#: The order is load-bearing: it is the strictness ranking
#: ``live_runner.kill_switch.strictest_kill_switch_mode`` uses to combine a
#: global halt with a per-account one. Defined here, not there, because this is
#: the layer that stores a mode and has to refuse one it cannot interpret.
KILL_SWITCH_MODES: tuple[str, ...] = ("entries", "orders", "flatten")


@dataclass(frozen=True)
class LiveKillSwitchState:
    """One halt scope as stored, with the history of its latest episode."""

    scope: str
    mode: str
    halted_at: datetime | None = None
    halted_by: str = "unknown"
    reason: str = ""
    cleared_at: datetime | None = None
    cleared_by: str | None = None

    @property
    def active(self) -> bool:
        """Whether this scope is halted right now.

        A cleared row is kept rather than deleted, so "who halted this account,
        when, and who lifted it" stays answerable after the fact.
        """
        return self.cleared_at is None


class LiveKillSwitchModel(SQLModel, table=True):
    """Durable operator halt (kill switch), one row per scope.

    ``scope`` is either :data:`KILL_SWITCH_GLOBAL_SCOPE` or a live account id.
    The daemon reads it before every entry and on every tick, so it has to
    survive a restart: an in-process flag would leave a halted account trading
    again the moment the daemon was redeployed, which is exactly the window an
    operator uses the halt for.

    Clearing writes ``cleared_at`` instead of deleting the row, so the audit
    question "was this account halted during the incident, and by whom" is
    still answerable. Only rows with ``cleared_at IS NULL`` are read as active.
    """

    __tablename__ = "live_kill_switch"

    scope: str = Field(primary_key=True)
    mode: str = Field(default="")
    halted_at: datetime | None = Field(default=None)
    halted_by: str = Field(default="unknown")
    reason: str = Field(default="")
    cleared_at: datetime | None = Field(default=None)
    cleared_by: str | None = Field(default=None)

    def to_state(self) -> LiveKillSwitchState:
        return LiveKillSwitchState(
            scope=self.scope,
            mode=self.mode,
            halted_at=self.halted_at,
            halted_by=self.halted_by,
            reason=self.reason,
            cleared_at=self.cleared_at,
            cleared_by=self.cleared_by,
        )


class ServiceModel(SQLModel, table=True):
    __tablename__ = "services"
    __table_args__ = (UniqueConstraint("name", "type", name="uq_services_name_type"),)

    id: str = Field(primary_key=True)
    name: str = Field(index=True)
    type: str = Field(index=True)
    status: str = Field(default=ServiceStatus.STOPPED.value, index=True)
    config_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column("config", JSON, nullable=False),
    )
    last_activity: datetime | None = Field(default=None, index=True)
    # When the service was last *tried*, successfully or not. `last_activity`
    # only advances on a successful read, so a service failing for days keeps
    # showing the last time it worked and reads as idle when it is retrying.
    last_attempt_at: datetime | None = Field(default=None, index=True)
    created_at: datetime = Field(default_factory=_utcnow_naive, index=True)
    updated_at: datetime = Field(default_factory=_utcnow_naive, index=True)

    @classmethod
    def from_service(cls, service: Service) -> "ServiceModel":
        now = _utcnow_naive()
        return cls(
            id=str(service.id),
            name=str(service.name or "").strip(),
            type=str(service.type.value if isinstance(service.type, ServiceType) else service.type),
            status=str(
                service.status.value
                if isinstance(service.status, ServiceStatus)
                else service.status
            ),
            config_json=dict(service.config or {}),
            last_activity=service.last_activity,
            last_attempt_at=service.last_attempt_at,
            created_at=service.created_at,
            updated_at=now,
        )

    def to_service(self) -> Service:
        service_type = str(self.type or "").strip().lower()
        service_status = str(self.status or "").strip().lower()
        try:
            parsed_type = ServiceType(service_type)
        except ValueError:
            parsed_type = ServiceType.SCHEDULED_JOB
        try:
            parsed_status = ServiceStatus(service_status)
        except ValueError:
            parsed_status = ServiceStatus.STOPPED
        return Service(
            id=self.id,
            name=self.name,
            type=parsed_type,
            status=parsed_status,
            config=dict(self.config_json or {}),
            last_activity=self.last_activity,
            last_attempt_at=self.last_attempt_at,
            created_at=self.created_at,
        )


class LiveDeploymentModel(SQLModel, table=True):
    __tablename__ = "live_deployments"

    id: str = Field(primary_key=True)
    strategy_name: str = Field(index=True)
    account_id: str = Field(foreign_key="live_accounts.id", index=True)
    symbols_json: list[str] = Field(
        default_factory=list,
        sa_column=Column("symbols", JSON, nullable=False),
    )
    timeframe: str = Field(index=True)
    status: str = Field(default="ACTIVE", index=True)
    stopped_enforced_at: datetime | None = Field(default=None, index=True)
    signal_source: str = Field(
        default="internal",
        sa_column=Column(
            "signal_source", String, nullable=False, index=True, server_default=text("'internal'")
        ),
    )
    signal_source_type: str = Field(
        default="internal",
        sa_column=Column(
            "signal_source_type",
            String,
            nullable=False,
            index=True,
            server_default=text("'internal'"),
        ),
    )
    signal_source_id: str = Field(
        default="",
        sa_column=Column(
            "signal_source_id", String, nullable=False, index=True, server_default=text("''")
        ),
    )
    symbol_filter_json: list[str] = Field(
        default_factory=list,
        sa_column=Column("symbol_filter", JSON, nullable=False, server_default=text("'[]'")),
    )
    signal_config_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column("signal_config", JSON, nullable=False, server_default=text("'{}'")),
    )
    settings_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column("settings", JSON, nullable=False, server_default=text("'{}'")),
    )
    created_at: datetime = Field(default_factory=_utcnow_naive, index=True)
    updated_at: datetime = Field(default_factory=_utcnow_naive, index=True)

    @classmethod
    def from_live_deployment(cls, deployment: LiveDeploymentConfig) -> "LiveDeploymentModel":
        now = _utcnow_naive()
        source_type, source_name = resolve_signal_source_columns(
            deployment.signal_source, deployment.signal_source_type
        )
        source_id = str(deployment.signal_source_id or "").strip()
        symbol_filter = normalize_symbols(deployment.symbol_filter)
        return cls(
            id=str(deployment.id),
            strategy_name=deployment.strategy_name,
            account_id=deployment.account_id,
            symbols_json=deployment.symbols,
            timeframe=deployment.timeframe,
            status=deployment.status,
            # Preserved across a status write so stamping enforcement does not
            # reset it. A transition out of STOPPED clears it explicitly in
            # `update_live_deployment_status`.
            stopped_enforced_at=deployment.stopped_enforced_at,
            signal_source=source_name,
            signal_source_type=source_type,
            signal_source_id=source_id,
            symbol_filter_json=symbol_filter,
            signal_config_json=deployment.signal_config or {},
            settings_json=deployment.settings or {},
            created_at=now,
            updated_at=now,
        )

    def to_live_deployment(self) -> LiveDeploymentConfig:
        # The same reconciliation the write path applies, so a stored row reads
        # back exactly as a rewrite of it would persist (G05: one normaliser).
        source_type, source_name = resolve_signal_source_columns(
            self.signal_source, self.signal_source_type
        )
        # Rehydrating a stored row must not raise on the write-path trailing
        # check: one bad row would otherwise break every deployment listing.
        # See STORED_ROW_CONTEXT in shared/models.py.
        return LiveDeploymentConfig.model_validate(
            {
                "id": self.id,
                "strategy_name": self.strategy_name,
                "account_id": self.account_id,
                "symbols": self.symbols_json or [],
                "timeframe": self.timeframe,
                "status": self.status,
                "stopped_enforced_at": self.stopped_enforced_at,
                "signal_source_type": source_type,
                "signal_source_id": str(self.signal_source_id or "").strip() or None,
                "symbol_filter": normalize_symbols(self.symbol_filter_json),
                "signal_source": source_name,
                "signal_config": self.signal_config_json or {},
                "settings": self.settings_json or {},
            },
            context={STORED_ROW_CONTEXT: True},
        )


class LiveDeploymentSubmissionClaimModel(SQLModel, table=True):
    """One in-flight submission lease per deployment.

    The claim turns "still ACTIVE" from a snapshot taken earlier in the dispatch
    into a single atomic database fact read immediately before the broker call.
    A PAUSE either wins the race (the claim fails and nothing is sent) or is
    already in effect while the claimed order finishes.

    ``UNIQUE(deployment_id)`` is the point: with a non-unique index a second
    dispatcher could claim the same ACTIVE deployment and both submit. Expired
    leases are reaped by :func:`claim_live_deployment_submission`, and a live
    submission renews its lease, so a slow broker call cannot silently lose it.
    """

    __tablename__ = "live_deployment_submission_claims"
    __table_args__ = (
        UniqueConstraint(
            "deployment_id", name="uq_live_deployment_submission_claims_deployment"
        ),
    )

    token: str = Field(primary_key=True)
    deployment_id: str = Field(index=True)
    claimed_at: datetime = Field(default_factory=_utcnow_naive, index=True)
    expires_at: datetime = Field(index=True)


class BackgroundTaskRecord(SQLModel, table=True):
    __tablename__ = "background_tasks"

    id: str = Field(primary_key=True)
    type: str = Field(index=True)
    status: str = Field(index=True)
    config_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column("config_json", JSON, nullable=False),
    )
    progress_message: str = Field(default="")
    name: str = Field(default="")
    description: str = Field(default="")
    source: str = Field(default="")
    created_at: str = Field(default="", index=True)
    updated_at: str = Field(default="", index=True)


class VerificationEvidenceModel(SQLModel, table=True):
    __tablename__ = "verification_evidence"

    id: str = Field(primary_key=True)
    run_id: str = Field(
        sa_column=Column(String, nullable=False, unique=True, index=True),
    )
    component: str = Field(default="", index=True)
    flow_name: str = Field(default="", index=True)
    category: str = Field(default="", index=True)
    status: str = Field(default=VerificationEvidenceStatus.SKIPPED.value, index=True)
    started_at: str = Field(default="", index=True)
    finished_at: str = Field(default="", index=True)
    duration_seconds: float | None = Field(default=None)
    git_sha: str = Field(default="", index=True)
    environment: str = Field(default="", index=True)
    mode: str = Field(default="", index=True)
    metadata_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column("metadata", JSON, nullable=False),
    )
    error_summary: str = Field(default="")
    evidence_ref: str = Field(default="")
    manual_validation_required: bool = Field(default=False, index=True)
    source: str = Field(default="", index=True)
    created_at: str = Field(default="", index=True)
    updated_at: str = Field(default="", index=True)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso_datetime(value: str | None) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _safe_duration_seconds(
    *,
    started_at: str,
    finished_at: str,
    duration_seconds: float | None,
) -> float | None:
    if duration_seconds is not None:
        try:
            return max(float(duration_seconds), 0.0)
        except (TypeError, ValueError):
            return None
    started_dt = _parse_iso_datetime(started_at)
    finished_dt = _parse_iso_datetime(finished_at)
    if started_dt is None or finished_dt is None:
        return None
    return max((finished_dt - started_dt).total_seconds(), 0.0)


def _detect_git_sha() -> str:
    global _CACHED_GIT_SHA
    if _CACHED_GIT_SHA is not None:
        return _CACHED_GIT_SHA

    env_sha = str(os.environ.get("GIT_SHA", "")).strip()
    if env_sha:
        _CACHED_GIT_SHA = env_sha
        return _CACHED_GIT_SHA

    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        _CACHED_GIT_SHA = ""
        return _CACHED_GIT_SHA

    _CACHED_GIT_SHA = result.stdout.strip() if result.returncode == 0 else ""
    return _CACHED_GIT_SHA


def _normalize_evidence_status(value: str) -> str:
    normalized = str(value or "").strip().lower()
    allowed = {item.value for item in VerificationEvidenceStatus}
    if normalized not in allowed:
        raise ValueError(f"Invalid verification evidence status '{value}'")
    return normalized


def _verification_evidence_core_fields(row: VerificationEvidenceModel) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "run_id": str(row.run_id or ""),
        "component": str(row.component or ""),
        "flow_name": str(row.flow_name or ""),
        "category": str(row.category or ""),
        "status": str(row.status or VerificationEvidenceStatus.SKIPPED.value),
        "started_at": str(row.started_at or ""),
        "finished_at": str(row.finished_at or ""),
        "duration_seconds": (
            float(row.duration_seconds) if row.duration_seconds is not None else None
        ),
        "git_sha": str(row.git_sha or ""),
    }


def _verification_evidence_context_fields(
    row: VerificationEvidenceModel,
) -> dict[str, Any]:
    return {
        "environment": str(row.environment or ""),
        "mode": str(row.mode or ""),
        "metadata": dict(row.metadata_json or {}),
        "error_summary": str(row.error_summary or "") or None,
        "evidence_ref": str(row.evidence_ref or "") or None,
        "manual_validation_required": bool(row.manual_validation_required),
        "source": str(row.source or ""),
        "created_at": str(row.created_at or ""),
        "updated_at": str(row.updated_at or ""),
    }


def _verification_evidence_payload(row: VerificationEvidenceModel) -> dict[str, Any]:
    payload = _verification_evidence_core_fields(row)
    payload.update(_verification_evidence_context_fields(row))
    return payload


def _serialize_verification_evidence(row: VerificationEvidenceModel) -> dict[str, Any]:
    return _verification_evidence_payload(row)


def _normalize_task_record(row: Any) -> BackgroundTaskRecord | None:
    if row is None:
        return None
    if isinstance(row, BackgroundTaskRecord):
        return row
    if hasattr(row, "_mapping"):
        values = list(row._mapping.values())
        if values:
            return _normalize_task_record(values[0])
        return None
    if isinstance(row, (tuple, list)):
        return _normalize_task_record(row[0]) if row else None
    return None


@contextmanager
def get_session() -> Iterator[Session]:
    with Session(get_engine()) as session:
        yield session


def init_db() -> None:
    global _DB_INITIALIZED
    _warn_if_data_dir_drifted()
    if _DB_INITIALIZED:
        # The data directory may have moved (set_data_dir) since the last
        # initialization; make sure it exists before any session touches it.
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        return

    with _DB_INIT_LOCK:
        if _DB_INITIALIZED:
            return
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        SQLModel.metadata.create_all(get_engine())
        _migrate_schema()
        _DB_INITIALIZED = True


def _table_column_names(connection: Connection, table_name: str) -> set[str]:
    rows = connection.execute(text(f"PRAGMA table_info('{table_name}')")).fetchall()
    return {str(row[1]) for row in rows}


def _rebuild_live_signals_without_global_discord_unique(connection: Connection) -> None:
    """Remove a SQLite table-backed global Discord UNIQUE without losing rows."""
    table_sql = connection.execute(
        text(
            "SELECT sql FROM sqlite_master "
            "WHERE type = 'table' AND name = 'live_signals'"
        )
    ).scalar_one_or_none()
    if not table_sql:
        raise RuntimeError("Cannot rebuild live_signals: table definition is missing")

    discord_unique = re.compile(
        r",?\s*(?:CONSTRAINT\s+(?:\"[^\"]+\"|`[^`]+`|\[[^\]]+\]|\w+)\s+)?"
        r"UNIQUE\s*\(\s*(?:\"discord_message_id\"|`discord_message_id`|"
        r"\[discord_message_id\]|discord_message_id)\s*\)",
        flags=re.IGNORECASE,
    )
    rebuilt_sql, replacements = discord_unique.subn("", str(table_sql))
    if replacements != 1:
        raise RuntimeError(
            "Cannot safely rebuild live_signals: expected exactly one table-backed "
            "UNIQUE(discord_message_id) constraint"
        )

    index_sql = [
        str(row[0])
        for row in connection.execute(
            text(
                "SELECT sql FROM sqlite_master WHERE type = 'index' "
                "AND tbl_name = 'live_signals' AND sql IS NOT NULL"
            )
        ).fetchall()
        if row[0]
    ]
    column_names = [
        str(row[1])
        for row in connection.execute(text("PRAGMA table_info('live_signals')")).fetchall()
    ]
    quoted_columns = ", ".join(
        connection.dialect.identifier_preparer.quote(column) for column in column_names
    )

    legacy_alter_table = int(
        connection.execute(text("PRAGMA legacy_alter_table")).scalar_one()
    )
    try:
        connection.execute(text("PRAGMA legacy_alter_table = ON"))
        connection.execute(text("ALTER TABLE live_signals RENAME TO live_signals__discord_legacy"))
        connection.execute(text(rebuilt_sql))
        connection.execute(
            text(
                f"INSERT INTO live_signals ({quoted_columns}) "
                f"SELECT {quoted_columns} FROM live_signals__discord_legacy"
            )
        )
        connection.execute(text("DROP TABLE live_signals__discord_legacy"))
    finally:
        connection.execute(
            text(f"PRAGMA legacy_alter_table = {legacy_alter_table}")
        )
    for statement in index_sql:
        connection.execute(text(statement))


def _add_live_signal_identity_columns(connection: Connection, column_names: set[str]) -> None:
    """Add the columns required for deployment-scoped Discord identity."""
    if "source" not in column_names:
        connection.execute(
            text("ALTER TABLE live_signals ADD COLUMN source TEXT NOT NULL DEFAULT 'internal'")
        )
    if "broker_order_id" not in column_names:
        connection.execute(
            text(
                "ALTER TABLE live_signals "
                "ADD COLUMN broker_order_id TEXT NOT NULL DEFAULT ''"
            )
        )
    if "discord_message_id" not in column_names:
        connection.execute(text("ALTER TABLE live_signals ADD COLUMN discord_message_id TEXT"))


def _drop_live_signals_global_discord_unique_indexes(connection: Connection) -> bool:
    """Drop every Discord-only global unique constraint on live_signals."""
    # Named indexes can be dropped directly; SQLite table-backed constraints
    # require one controlled transactional rebuild before the remaining
    # migration continues.
    table_rebuild_required = False
    for row in connection.execute(text("PRAGMA index_list('live_signals')")).fetchall():
        index_name = str(row[1])
        is_unique = bool(row[2])
        origin = str(row[3]) if len(row) > 3 else "c"
        index_columns = [
            str(info[2])
            for info in connection.execute(
                text(f"PRAGMA index_info({connection.dialect.identifier_preparer.quote(index_name)})")
            ).fetchall()
        ]
        if is_unique and index_columns == ["discord_message_id"]:
            if origin != "c":
                table_rebuild_required = True
                continue
            quoted_name = connection.dialect.identifier_preparer.quote(index_name)
            connection.execute(text(f"DROP INDEX {quoted_name}"))
    if table_rebuild_required:
        _rebuild_live_signals_without_global_discord_unique(connection)
    return True


def _backfill_live_signal_discord_message_ids(connection: Connection) -> None:
    """Backfill discord_message_id from signal metadata after uniqueness drops."""
    # Backfill only after global uniqueness is gone so legitimate historical
    # fan-out rows in different deployments are not rejected mid-migration.
    signals_to_fill = connection.execute(
        text(
            "SELECT id, metadata FROM live_signals "
            "WHERE discord_message_id IS NULL OR discord_message_id = ''"
        )
    ).fetchall()
    for sig_id, meta_json in signals_to_fill:
        if not meta_json:
            continue
        try:
            metadata = json.loads(meta_json) if isinstance(meta_json, str) else meta_json
            discord_msg_id = metadata.get("discord_message_id")
        except (TypeError, ValueError, AttributeError):
            continue
        if discord_msg_id:
            connection.execute(
                text(
                    "UPDATE live_signals SET discord_message_id = :discord_message_id "
                    "WHERE id = :id"
                ),
                {"discord_message_id": str(discord_msg_id), "id": sig_id},
            )


def _raise_on_duplicate_live_signal_discord_ids(connection: Connection) -> None:
    """Refuse to create deployment-scoped uniqueness over conflicting rows."""
    duplicate = connection.execute(
        text(
            "SELECT deployment_id, discord_message_id, COUNT(*) AS duplicate_count "
            "FROM live_signals WHERE discord_message_id IS NOT NULL "
            "GROUP BY deployment_id, discord_message_id HAVING COUNT(*) > 1 "
            "LIMIT 1"
        )
    ).first()
    if duplicate is not None:
        raise RuntimeError(
            "Cannot create deployment-scoped Discord uniqueness: live_signals "
            "contains duplicate (deployment_id, discord_message_id) execution intents. "
            "No rows were deleted; resolve the conflicting records explicitly."
        )


def _create_live_signal_discord_indexes(connection: Connection) -> None:
    """Create the non-unique and deployment-scoped unique Discord indexes."""
    connection.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_live_signals_discord_message_id "
            "ON live_signals(discord_message_id)"
        )
    )
    connection.execute(
        text(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "uq_live_signals_deployment_discord_msg "
            "ON live_signals(deployment_id, discord_message_id) "
            "WHERE discord_message_id IS NOT NULL"
        )
    )


def _migrate_live_signal_idempotency_key(connection: Connection) -> None:
    """Add the idempotency_key column + deployment-scoped unique index (C1).

    Non-Discord signals dedup on (deployment_id, idempotency_key) exactly
    like Discord signals dedup on (deployment_id, discord_message_id).
    """
    column_names = _table_column_names(connection, "live_signals")
    if not column_names:
        return
    if "idempotency_key" not in column_names:
        connection.execute(text("ALTER TABLE live_signals ADD COLUMN idempotency_key TEXT"))
    connection.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_live_signals_idempotency_key "
            "ON live_signals(idempotency_key)"
        )
    )
    connection.execute(
        text(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "uq_live_signals_deployment_idempotency_key "
            "ON live_signals(deployment_id, idempotency_key) "
            "WHERE idempotency_key IS NOT NULL"
        )
    )


def _migrate_live_signal_discord_identity(connection: Connection) -> None:
    """Migrate Discord execution identity from global to deployment scope."""
    column_names = _table_column_names(connection, "live_signals")
    if not column_names:
        return

    _add_live_signal_identity_columns(connection, column_names)
    _drop_live_signals_global_discord_unique_indexes(connection)
    _backfill_live_signal_discord_message_ids(connection)
    _raise_on_duplicate_live_signal_discord_ids(connection)
    _create_live_signal_discord_indexes(connection)


_FK_VIOLATION_REPORT_LIMIT = 10


def _quote_identifier(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _describe_foreign_key_violations(connection: Connection, violations: list) -> str:
    """Build the fail-closed error for a failed ``PRAGMA foreign_key_check``.

    Names the blocking rows (table, rowid, the dangling value and the parent it points at, capped)
    and says how to fix them, so an operator can act instead of guessing. Never raises: a problem
    while describing must not mask the violation itself.
    """
    lines: list[str] = []
    for violation in violations[:_FK_VIOLATION_REPORT_LIMIT]:
        table, rowid, parent, fkid = violation[0], violation[1], violation[2], violation[3]
        detail = ""
        try:
            fk_rows = connection.exec_driver_sql(
                f"PRAGMA foreign_key_list({_quote_identifier(table)})"
            ).fetchall()
            column = next((row[3] for row in fk_rows if row[0] == fkid), None)
            if column is not None and rowid is not None:
                value = connection.exec_driver_sql(
                    f"SELECT {_quote_identifier(column)} FROM {_quote_identifier(table)} "
                    "WHERE rowid = ?",
                    (rowid,),
                ).scalar()
                detail = f", {column}={value!r}"
        except Exception:  # pragma: no cover - best-effort description only
            logger.debug("Could not describe foreign key violation %r", violation, exc_info=True)
        lines.append(f"  {table} rowid={rowid}{detail} -> missing row in {parent}")
    extra = len(violations) - len(lines)
    if extra > 0:
        lines.append(f"  ... and {extra} more")
    return (
        f"Cannot safely migrate schema: foreign key violations remain "
        f"({len(violations)} row(s); nothing was changed):\n"
        + "\n".join(lines)
        + "\nFix: re-point each row at an existing parent row, restore the missing parent, or "
        "delete the orphan row after backing up the database, then restart."
    )


@contextmanager
def _schema_migration_connection(engine: Engine | None = None) -> Iterator[Connection]:
    """Run SQLite schema changes with FK DDL disabled, then validate before commit.

    ``engine`` defaults to the live engine from ``get_engine()``; callers
    migrating a database file other than the live one (the regeneration
    restore path) pass an engine bound to that file so the same migration
    steps run against it.
    """
    with (engine if engine is not None else get_engine()).connect() as connection:
        foreign_keys_enabled = int(
            connection.execute(text("PRAGMA foreign_keys")).scalar_one()
        )
        connection.commit()
        if foreign_keys_enabled:
            connection.execute(text("PRAGMA foreign_keys = OFF"))
            connection.commit()
        try:
            # Python's sqlite3 legacy transaction mode does not necessarily emit
            # BEGIN for DDL. Start the transaction explicitly so ALTER/DROP INDEX
            # statements roll back together with data backfills on any failure.
            connection.exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
            try:
                yield connection
                violations = connection.execute(text("PRAGMA foreign_key_check")).fetchall()
                if violations:
                    raise RuntimeError(_describe_foreign_key_violations(connection, violations))
            except BaseException:
                connection.rollback()
                raise
            else:
                connection.commit()
        finally:
            if connection.in_transaction():
                connection.rollback()
            if foreign_keys_enabled:
                connection.execute(text("PRAGMA foreign_keys = ON"))
                connection.commit()


def _add_live_deployment_columns(connection: Connection, column_names: set[str]) -> None:
    """Add live_deployments signal-source and filter columns when missing."""
    if "settings" not in column_names:
        connection.execute(
            text(
                "ALTER TABLE live_deployments "
                "ADD COLUMN settings JSON NOT NULL DEFAULT '{}'"
            )
        )
    if "signal_source" not in column_names:
        connection.execute(
            text(
                "ALTER TABLE live_deployments "
                "ADD COLUMN signal_source TEXT NOT NULL DEFAULT 'internal'"
            )
        )
    if "signal_config" not in column_names:
        connection.execute(
            text(
                "ALTER TABLE live_deployments "
                "ADD COLUMN signal_config JSON NOT NULL DEFAULT '{}'"
            )
        )
    if "signal_source_type" not in column_names:
        connection.execute(
            text(
                "ALTER TABLE live_deployments "
                "ADD COLUMN signal_source_type TEXT NOT NULL DEFAULT 'internal'"
            )
        )
        connection.execute(
            text(
                "UPDATE live_deployments "
                "SET signal_source_type = LOWER(COALESCE(signal_source, 'internal')) "
                "WHERE signal_source_type = 'internal'"
            )
        )
    if "signal_source_id" not in column_names:
        connection.execute(
            text(
                "ALTER TABLE live_deployments "
                "ADD COLUMN signal_source_id TEXT NOT NULL DEFAULT ''"
            )
        )
    if "symbol_filter" not in column_names:
        connection.execute(
            text(
                "ALTER TABLE live_deployments "
                "ADD COLUMN symbol_filter JSON NOT NULL DEFAULT '[]'"
            )
        )
    if "stopped_enforced_at" not in column_names:
        # The STOPPED enforcement ledger used to be a set in daemon memory, so a
        # restart re-ran cancel/flatten for deployments that were already
        # stopped. Persisting the stamp makes the ledger survive the process.
        connection.execute(
            text(
                "ALTER TABLE live_deployments "
                "ADD COLUMN stopped_enforced_at DATETIME"
            )
        )


def _add_backtests_stat_columns(connection: Connection) -> None:
    """Add the scalar stat columns to `backtests`, which were never migrated.

    `sharpe_ratio`, `psr`, `cagr` and `p_value` exist in the production table and have done for some
    time, but **no migration creates them**. They are absent from this model, so `create_all` never
    made them, and there is no `_add_*_column` step for them either. Every database in existence
    therefore splits two ways: production, where somebody added the columns by hand, and every other
    database - a fresh install, a developer's sandbox, a test fixture - built from the model, where
    they simply do not exist.

    That is why the columns read `0.0` on 2,600 rows rather than being absent: on those rows the
    *schema default* was taken, because nothing could write anything else.

    It stayed invisible while the model ignored the columns, since nothing ever named them. It stops
    being invisible the moment the model maps them, because then every `SELECT backtests.*` names
    them and a database without them fails outright - which is exactly how this surfaced.

    So the columns need the migration they should always have had. Definitions match production
    exactly, verified read-only against the production database:

        sharpe_ratio REAL NOT NULL DEFAULT 0.0
        psr         REAL NOT NULL DEFAULT 0.0
        cagr        REAL NOT NULL DEFAULT 0.0
        p_value     REAL NOT NULL DEFAULT 1.0

    `p_value` defaults to 1.0, not 0.0, because "no evidence against the null hypothesis" is the
    correct value for a p-value that was never computed; 0.0 would assert the opposite.

    No-ops when the columns are already present, so this is safe on production and on repeat runs.
    """
    column_names = _table_column_names(connection, "backtests")
    if not column_names:
        return
    for column, ddl in (
        ("sharpe_ratio", "REAL NOT NULL DEFAULT 0.0"),
        ("psr", "REAL NOT NULL DEFAULT 0.0"),
        ("cagr", "REAL NOT NULL DEFAULT 0.0"),
        ("p_value", "REAL NOT NULL DEFAULT 1.0"),
    ):
        if column not in column_names:
            connection.execute(
                text(f"ALTER TABLE backtests ADD COLUMN {column} {ddl}")
            )


def _add_backtests_tags_column(connection: Connection) -> None:
    """Add the tags column to legacy backtests tables."""
    column_names = _table_column_names(connection, "backtests")
    if column_names and "tags" not in column_names:
        connection.execute(
            text(
                "ALTER TABLE backtests "
                "ADD COLUMN tags JSON NOT NULL DEFAULT '[]'"
            )
        )


def _add_live_account_columns(connection: Connection) -> None:
    """Add broker identity columns to legacy live_accounts tables."""
    column_names = _table_column_names(connection, "live_accounts")
    if "ctid" not in column_names:
        connection.execute(text("ALTER TABLE live_accounts ADD COLUMN ctid TEXT"))
    if "broker_login" not in column_names:
        connection.execute(text("ALTER TABLE live_accounts ADD COLUMN broker_login TEXT"))
    # The model maps this now, so every `SELECT live_accounts.*` names it. A database built before
    # that mapping existed does not have the column, and production's definition is NOT NULL
    # DEFAULT 0 - matched here so a migrated database and a fresh one are the same shape.
    if "is_demo" not in column_names:
        connection.execute(
            text("ALTER TABLE live_accounts ADD COLUMN is_demo BOOLEAN NOT NULL DEFAULT 0")
        )
    # The model declares `index=True`, which `create_all` turns into this index. `ADD COLUMN`
    # cannot, so a migrated database would otherwise differ from a fresh one by exactly the index.
    connection.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_live_accounts_is_demo ON live_accounts (is_demo)"
        )
    )


def _add_service_columns(connection: Connection) -> None:
    """Add `services.last_attempt_at` to legacy tables.

    Separate from `last_activity` on purpose: that column only advances on a
    successful read, so a service failing for days shows the last time it worked.
    The two questions - "when did this last work?" and "when did anyone last try?"
    - need different answers, and conflating them makes a working retry look like
    an idle process.
    """
    column_names = _table_column_names(connection, "services")
    if "last_attempt_at" not in column_names:
        connection.execute(
            text("ALTER TABLE services ADD COLUMN last_attempt_at DATETIME")
        )


def _add_background_task_columns(connection: Connection) -> None:
    """Add tracking columns to legacy background_tasks tables."""
    column_names = _table_column_names(connection, "background_tasks")
    if not column_names:
        return
    if "progress_message" not in column_names:
        connection.execute(
            text("ALTER TABLE background_tasks ADD COLUMN progress_message TEXT NOT NULL DEFAULT ''")
        )
    if "name" not in column_names:
        connection.execute(
            text("ALTER TABLE background_tasks ADD COLUMN name TEXT NOT NULL DEFAULT ''")
        )
    if "description" not in column_names:
        connection.execute(
            text("ALTER TABLE background_tasks ADD COLUMN description TEXT NOT NULL DEFAULT ''")
        )
    if "source" not in column_names:
        connection.execute(
            text("ALTER TABLE background_tasks ADD COLUMN source TEXT NOT NULL DEFAULT ''")
        )
    if "created_at" not in column_names:
        connection.execute(
            text("ALTER TABLE background_tasks ADD COLUMN created_at TEXT NOT NULL DEFAULT ''")
        )
    if "updated_at" not in column_names:
        connection.execute(
            text("ALTER TABLE background_tasks ADD COLUMN updated_at TEXT NOT NULL DEFAULT ''")
        )


def _add_live_loss_breaker_state_columns(connection: Connection) -> None:
    """Add ``live_loss_breaker_state.equity_anchor`` to legacy tables.

    Deployment scopes anchor their synthetic equity to a persisted base
    (``equity = equity_anchor + own trading P&L``) so P&L no deployment owns,
    deposits/withdrawals and other deployments' P&L cannot move them. Existing
    rows get NULL: they anchor on their next observation, continuing from
    their last observed equity so the migration itself cannot trip a breaker.
    """
    column_names = _table_column_names(connection, "live_loss_breaker_state")
    if column_names and "equity_anchor" not in column_names:
        connection.execute(
            text(
                "ALTER TABLE live_loss_breaker_state "
                "ADD COLUMN equity_anchor FLOAT"
            )
        )


def _add_trade_columns(connection: Connection) -> None:
    """Add risk and exit columns to legacy trades tables."""
    column_names = _table_column_names(connection, "trades")
    if not column_names:
        return
    if "position_size" not in column_names:
        connection.execute(text("ALTER TABLE trades ADD COLUMN position_size FLOAT"))
    if "risk_amount" not in column_names:
        connection.execute(text("ALTER TABLE trades ADD COLUMN risk_amount FLOAT"))
    if "risk_percent" not in column_names:
        connection.execute(text("ALTER TABLE trades ADD COLUMN risk_percent FLOAT"))
    if "exit_reason" not in column_names:
        connection.execute(text("ALTER TABLE trades ADD COLUMN exit_reason TEXT"))


def _add_backtests_equity_curve_column(connection: Connection) -> bool:
    """Add equity_curve to backtests (for portfolio optimizer to read from SQLite)."""
    column_names = _table_column_names(connection, "backtests")
    if column_names and "equity_curve" not in column_names:
        connection.execute(text("ALTER TABLE backtests ADD COLUMN equity_curve TEXT DEFAULT '[]'"))
        return True
    return "equity_curve" in column_names


def _artifact_equity_curve(bt_id: str) -> list[Any]:
    """Load an id-matched equity_curve payload from the legacy JSON artifact."""
    artifact_path = DATA_DIR / "backtests" / f"{bt_id}.trades.json"
    try:
        payload = json.loads(artifact_path.read_text(encoding="utf-8"))
        artifact_id = str(payload.get("meta", {}).get("id", ""))
        candidate = payload.get("equity_curve", [])
        if artifact_id == str(bt_id) and isinstance(candidate, list):
            return candidate
    except (OSError, TypeError, ValueError):
        pass
    return []


def _equity_points_curve(connection: Connection, bt_id: str) -> list[dict[str, Any]]:
    """Build a curve from normalized equity_points ordered by time then id."""
    return [
        {"time": row[0], "equity": row[1]}
        for row in connection.execute(
            text(
                "SELECT time, equity FROM equity_points "
                "WHERE backtest_id = :id ORDER BY time, id"
            ),
            {"id": bt_id},
        ).fetchall()
    ]


def _backfill_backtest_equity_curves(connection: Connection) -> None:
    """Backfill equity_curve for existing backtests with empty equity_curve."""
    # Prefer normalized equity_points; fall back to the matching legacy JSON artifact.
    backtests_to_fill = connection.execute(
        text(
            "SELECT id FROM backtests "
            "WHERE equity_curve IS NULL OR equity_curve = '[]' OR equity_curve = ''"
        )
    ).fetchall()
    for (bt_id,) in backtests_to_fill:
        equity_curve = _equity_points_curve(connection, bt_id)
        if not equity_curve and Path(str(bt_id)).name == str(bt_id):
            equity_curve = _artifact_equity_curve(str(bt_id))
        if equity_curve:
            connection.execute(
                text("UPDATE backtests SET equity_curve = :eq WHERE id = :id"),
                {"eq": json.dumps(equity_curve), "id": bt_id},
            )


def _migrate_backtests_equity_curve(connection: Connection) -> None:
    """Ensure the backtests.equity_curve column exists and is backfilled."""
    has_equity_curve = _add_backtests_equity_curve_column(connection)
    if has_equity_curve:
        _backfill_backtest_equity_curves(connection)


def _add_live_executions_broker_fill_id(connection: Connection) -> None:
    """Add `live_executions.broker_fill_id`, the broker's per-fill identifier.

    The dedupe key is a string this codebase assembled, so "were these two rows the same broker
    fill?" is not answerable from the table afterwards. When two equal-sized fills on one order
    collide - the case backlog item 1 is about - taking the key apart is the only evidence there is,
    and it is ambiguous by construction.

    Nullable with no default and no index: recorded evidence, not a constraint. Uniqueness stays
    with `dedupe_key` and its partial unique index, and adapters with no such id leave this NULL.
    No-ops when the column already exists.
    """
    column_names = _table_column_names(connection, "live_executions")
    if not column_names:
        return
    if "broker_fill_id" not in column_names:
        connection.execute(text("ALTER TABLE live_executions ADD COLUMN broker_fill_id INTEGER"))


def _add_live_executions_broker_position_id(connection: Connection) -> None:
    """Add `live_executions.broker_position_id`, the broker's per-position id (#422).

    On a hedging book every entry opens its own position, so the id the broker states on the
    entry fill (`deal.positionId`) is the cheapest exact record of which position an entry
    opened - the exit resolver prefers it over re-deriving the mapping with an order-list
    read. Nullable with no default and no index: recorded evidence, not a constraint, exactly
    like `broker_fill_id`. No-ops when the column already exists.
    """
    column_names = _table_column_names(connection, "live_executions")
    if not column_names:
        return
    if "broker_position_id" not in column_names:
        connection.execute(
            text("ALTER TABLE live_executions ADD COLUMN broker_position_id INTEGER")
        )


def _add_live_executions_actual_price_observed(connection: Connection) -> None:
    """Add `live_executions.actual_price_observed`, the verdict on `actual_price`.

    `actual_price` cannot say whether the broker stated a price at all: the resolver's "could not
    be read" sentinel is `0.0`, so an omitted price, an explicitly-sent zero and a genuine zero
    are one stored value. Anything derived from such a row is meaningless, and nothing on the
    table said which rows those were.

    Nullable, no default, unindexed: a row written before this column existed has *no verdict*,
    which is a different fact from `observed` and must not be fabricated into one. Additive only -
    no existing row changes, and a reader that ignores the column behaves exactly as before.

    No-ops when the column already exists, because `init_db` runs on every process start.
    """
    column_names = _table_column_names(connection, "live_executions")
    if not column_names:
        return
    if "actual_price_observed" not in column_names:
        connection.execute(
            text("ALTER TABLE live_executions ADD COLUMN actual_price_observed TEXT")
        )


def _add_live_signal_quote_snapshot_columns(connection: Connection) -> None:
    """Add the #134 quote-snapshot and timing columns to ``live_signals``.

    The #125 entry-deviation gate already persists the broker quote it judged
    into signal metadata; these columns project it (plus the order timing
    chain) so the slippage decomposition does not have to parse JSON. Every
    column is nullable with no default: exits never pass the gate, rows
    predating this change have no snapshot, and "no snapshot" must stay
    distinguishable from a snapshot at zero. Additive only - no existing row
    changes. No-ops when the columns already exist.
    """
    column_names = _table_column_names(connection, "live_signals")
    if not column_names:
        return
    additions = {
        "entry_quote_bid": "FLOAT",
        "entry_quote_ask": "FLOAT",
        "entry_quote_side": "TEXT",
        "entry_quote_price": "FLOAT",
        "entry_quote_time": "DATETIME",
        "entry_quote_source": "TEXT",
        "entry_quote_time_source": "TEXT",
        "producer_at": "DATETIME",
        "message_received_at": "DATETIME",
        "order_submitted_at": "DATETIME",
        "broker_ack_at": "DATETIME",
    }
    for name, ddl in additions.items():
        if name not in column_names:
            connection.execute(
                text(f"ALTER TABLE live_signals ADD COLUMN {name} {ddl}")
            )


def _add_live_executions_order_context_columns(connection: Connection) -> None:
    """Add the #134 order-context columns to ``live_executions``.

    ``order_type`` is the broker's own label for the order a fill belongs to
    and ``requested_qty`` the quantity it asked for, both in the fill's qty
    units. Nullable with no default: a broker payload that does not state
    them leaves NULL, which is "unknown", never an invented value.
    """
    column_names = _table_column_names(connection, "live_executions")
    if not column_names:
        return
    if "order_type" not in column_names:
        connection.execute(text("ALTER TABLE live_executions ADD COLUMN order_type TEXT"))
    if "requested_qty" not in column_names:
        connection.execute(text("ALTER TABLE live_executions ADD COLUMN requested_qty FLOAT"))


_COMMISSION_NOT_NULL_RE = re.compile(
    r"((?:\"commission\"|`commission`|\[commission\]|\bcommission\b)\s+[A-Za-z]+(?:\s*\([^)]*\))?)"
    r"\s+NOT\s+NULL",
    flags=re.IGNORECASE,
)


def _make_live_executions_commission_nullable(connection: Connection) -> bool:
    """Relax ``live_executions.commission`` to nullable and un-fake the Alpaca crypto zeros (#124).

    An unknown fee is NULL and ``0.0`` is reserved for a known zero. SQLite cannot drop a NOT NULL
    constraint in place, so the table is rebuilt the same way `_migrate_live_signal_deployment_fk`
    rebuilds `live_signals`: capture the index DDL before anything is dropped, reuse the table's own
    CREATE text with only the constraint removed (a column-list rebuild loses the PRIMARY KEY and
    the ``signal_id`` foreign key), copy, drop, rename, restore the indexes.

    The data step runs only together with the rebuild, so it happens once. It turns ``0.0`` into
    NULL on every Alpaca row whose zero is not a provable known zero: crypto in any accepted
    spelling (``BTC/USD``, ``BTC-USD``, ``BTCUSD``), an orphan whose signal, deployment or account
    row is missing (its broker is unknowable), and any symbol `shared.alpaca_symbols` cannot classify as an equity
    (an option, a malformed symbol) - fail closed. Before #124 both Alpaca paths hard-coded
    ``0.0`` - alpaca-py has no commission field - while crypto fills do carry a fee. Alpaca equity zeros are a known zero and
    stay; other brokers' rows are not touched. The NULLs inside the backfill lookback get their
    ``CFEE`` from `AlpacaLiveAdapter.backfill_commissions`; older ones stay NULL, which readers
    report as "net PnL incomplete" - the truth, where ``0.0`` overstated it.

    Returns True when the rebuild ran. No-ops when the column is already nullable or missing.
    """
    columns = connection.execute(text("PRAGMA table_info('live_executions')")).fetchall()
    commission = next((row for row in columns if str(row[1]) == "commission"), None)
    if commission is None or not int(commission[3]):
        return False

    index_ddl = [
        row[0]
        for row in connection.execute(
            text(
                "SELECT sql FROM sqlite_master WHERE type = 'index' "
                "AND tbl_name = 'live_executions' AND sql IS NOT NULL"
            )
        ).fetchall()
    ]
    create_sql = connection.execute(
        text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'live_executions'")
    ).scalar_one_or_none()
    if not create_sql:
        raise RuntimeError("Cannot rebuild live_executions: table definition is missing")

    new_create_sql, relaxed = _COMMISSION_NOT_NULL_RE.subn(r"\1", str(create_sql), count=2)
    if relaxed != 1:
        raise RuntimeError(
            "Cannot safely rebuild live_executions: expected exactly one NOT NULL on commission"
        )
    new_create_sql, renamed = re.subn(
        r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
        r"(?:\"live_executions\"|`live_executions`|\[live_executions\]|live_executions)",
        "CREATE TABLE live_executions__commission_new",
        new_create_sql,
        count=1,
        flags=re.IGNORECASE,
    )
    if renamed != 1:
        raise RuntimeError(
            "Cannot rebuild live_executions: could not address the table in its own CREATE "
            "statement"
        )

    column_list = ", ".join(
        connection.dialect.identifier_preparer.quote(str(row[1])) for row in columns
    )
    foreign_keys_before = int(connection.execute(text("PRAGMA foreign_keys")).scalar_one())
    legacy_alter_table_before = int(
        connection.execute(text("PRAGMA legacy_alter_table")).scalar_one()
    )
    try:
        connection.execute(text("PRAGMA foreign_keys=OFF"))
        connection.execute(text("PRAGMA legacy_alter_table=ON"))
        connection.execute(text("DROP TABLE IF EXISTS live_executions__commission_new"))
        connection.execute(text(new_create_sql))
        connection.execute(
            text(
                f"INSERT INTO live_executions__commission_new ({column_list}) "
                f"SELECT {column_list} FROM live_executions"
            )
        )
        connection.execute(text("DROP TABLE live_executions"))
        connection.execute(
            text("ALTER TABLE live_executions__commission_new RENAME TO live_executions")
        )
    finally:
        connection.execute(text(f"PRAGMA legacy_alter_table={legacy_alter_table_before}"))
        connection.execute(text(f"PRAGMA foreign_keys={foreign_keys_before}"))
    for statement in index_ddl:
        connection.execute(text(statement))

    alpaca_zero_rows = connection.execute(
        text(
            "SELECT e.id, s.symbol FROM live_executions e"
            " LEFT JOIN live_signals s ON s.id = e.signal_id"
            " LEFT JOIN live_deployments d ON d.id = s.deployment_id"
            " LEFT JOIN live_accounts a ON a.id = d.account_id"
            # An orphan (signal/deployment/account row missing) has an undeterminable broker; the
            # zero is only kept when it is provably an equity, so it joins the Alpaca rows.
            " WHERE (a.broker IS NULL OR lower(a.broker) = 'alpaca') AND e.commission = 0.0"
        )
    ).fetchall()
    # Classified from the symbol's data, not from a slash (`BTCUSD` is crypto too). Only a provable
    # equity keeps its zero; crypto and anything undeterminable fail closed to unknown.
    unfaked_ids = [
        str(execution_id)
        for execution_id, symbol in alpaca_zero_rows
        if classify_alpaca_symbol(symbol) != "us_equity"
    ]
    for execution_id in unfaked_ids:
        connection.execute(
            text("UPDATE live_executions SET commission = NULL WHERE id = :id"),
            {"id": execution_id},
        )
    unfaked = len(unfaked_ids)
    logger.info(
        "Rebuilt live_executions with a nullable commission; %s non-equity Alpaca fill(s) had a "
        "hard-coded 0.0 commission and are now NULL (unknown), crypto until its CFEE is "
        "backfilled",
        unfaked,
    )
    return True


_CTRADER_COMMISSION_COST_MIGRATION = "ctrader_commission_positive_cost_v1"


def _migrate_ctrader_commission_to_cost(connection: Connection) -> bool:
    """Convert existing cTrader ``live_executions.commission`` rows to a positive cost (#205).

    Before the sign fix, cTrader rows stored ``ProtoOADeal.commission`` raw: a charge is a NEGATIVE
    cash flow. The convention is now a positive cost for every broker (net = gross - commission), so
    each cTrader row becomes ``abs`` of its stored value (maintainer decision 2026-11-16). Only
    accounts whose broker is ``ctrader`` are touched, NULL (unknown) and zero stay as they are, and
    a row whose broker cannot be determined (orphan) is left alone.

    ``abs`` is not safe to repeat blindly: any negative row still in the table is legacy or
    corrupt data, and a second pass would flip its sign. So the conversion is recorded in
    ``schema_data_migrations`` and runs exactly once; ``init_db`` runs on every process start.

    Returns True when the conversion ran. No-ops when it is already recorded.
    """
    connection.execute(
        text(
            "CREATE TABLE IF NOT EXISTS schema_data_migrations ("
            "name TEXT NOT NULL PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
    )
    already_applied = connection.execute(
        text("SELECT 1 FROM schema_data_migrations WHERE name = :name"),
        {"name": _CTRADER_COMMISSION_COST_MIGRATION},
    ).first()
    if already_applied is not None:
        return False

    converted = 0
    # Recorded even when the table is absent: a table created later only ever holds rows from the
    # fixed adapter, and a converting re-run would turn their rebates into charges.
    if _table_column_names(connection, "live_executions"):
        converted = int(
            connection.execute(
                text(
                    "UPDATE live_executions SET commission = abs(commission) "
                    "WHERE commission < 0 AND signal_id IN ("
                    "SELECT s.id FROM live_signals s "
                    "JOIN live_deployments d ON d.id = s.deployment_id "
                    "JOIN live_accounts a ON a.id = d.account_id "
                    "WHERE lower(a.broker) = 'ctrader')"
                )
            ).rowcount
            or 0
        )
    connection.execute(
        text("INSERT INTO schema_data_migrations (name, applied_at) VALUES (:name, :now)"),
        {
            "name": _CTRADER_COMMISSION_COST_MIGRATION,
            "now": datetime.now(timezone.utc).isoformat(),
        },
    )
    logger.info(
        "Converted %s cTrader live_executions commission(s) from the raw broker sign to a "
        "positive cost",
        converted,
    )
    return True


def _migrate_live_executions_dedupe_key(connection: Connection) -> None:
    """Add the dedupe_key column and its unique index to live_executions."""
    execution_column_names = _table_column_names(connection, "live_executions")
    if execution_column_names and "dedupe_key" not in execution_column_names:
        connection.execute(text("ALTER TABLE live_executions ADD COLUMN dedupe_key TEXT"))
    if _table_column_names(connection, "live_executions"):
        connection.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_live_executions_dedupe_key "
                "ON live_executions(dedupe_key) WHERE dedupe_key IS NOT NULL"
            )
        )


_SMOKE_DEPLOYMENT_PREFIX = "ctrader-demo-smoke-"


def _backfill_smoke_deployments(connection: Connection) -> int:
    """Give smoke-sourced orphan signals the parent deployment row they were always meant to have.

    ``live_smoke`` writes ``deployment_id = ctrader-demo-smoke-<account>`` but historically created
    no deployment row, so those signals were invisible to every deployment-scoped query. This
    recreates the row ``_ensure_ctrader_smoke_deployment`` writes on new runs. Where it has to
    create one it names every symbol the orphaned signals traded, because the backfill sees all of
    them at once while a single run only knows its own; an adopted row keeps the symbols it already
    carries, since rewriting a JSON column inside the migration would turn one malformed value into
    a startup failure.

    Three deliberate restrictions, each a guard against fabricating a trading record:

    * only ids carrying the smoke prefix are touched - anything else is somebody's real deployment;
    * the account must already exist in ``live_accounts``, because ``live_deployments.account_id``
      carries a foreign key and an invented account would be worse than an orphan;
    * the row is ``PAUSED`` with the smoke label as ``strategy_name``, following the existing
      ``discord::`` convention for synthetic deployments, so no runner trades it.

    **Adoption, not just creation.** ``live_deployments.id`` is typed ``uuid.UUID`` on
    ``LiveDeploymentConfig``, so the readable label lives in ``strategy_name`` and the key is a
    UUID. That means a parent can already exist under the same label with a different key - the
    shape left by a run that predates this backfill - and the signals naming the label are still
    orphans.
    An earlier version skipped that case, which left the signals orphaned *and* the parent present:
    the migration then failed its ``foreign_key_check`` and ``init_db()`` raised. So an existing
    parent is adopted and the signals are repointed at it, exactly as a newly created one is.

    Never deletes. Non-smoke orphans are left untouched and reported.

    Returns the number of smoke deployment rows created *or* adopted.
    """
    column_names = _table_column_names(connection, "live_deployments")
    signal_columns = _table_column_names(connection, "live_signals")
    if "account_id" not in column_names or "deployment_id" not in signal_columns:
        return 0

    orphans = connection.execute(
        text(
            "SELECT s.deployment_id, s.symbol "
            "FROM live_signals s "
            "WHERE s.deployment_id LIKE :prefix "
            "AND s.deployment_id NOT IN (SELECT id FROM live_deployments)"
        ),
        {"prefix": _SMOKE_DEPLOYMENT_PREFIX + "%"},
    ).fetchall()
    if not orphans:
        return 0

    # One row per deployment, not per signal: the same smoke label covers every signal of that
    # account, so iterating the pairs would count a deployment twice and give its `symbols` column
    # whichever symbol happened to come back first.
    symbols_by_deployment: dict[str, set[str]] = {}
    for deployment_id, symbol in orphans:
        symbols = symbols_by_deployment.setdefault(str(deployment_id), set())
        if symbol:
            symbols.add(str(symbol).upper())

    resolved = 0
    for deployment_id, symbols in symbols_by_deployment.items():
        account_id = str(deployment_id)[len(_SMOKE_DEPLOYMENT_PREFIX):].strip()
        if not account_id:
            continue
        known = connection.execute(
            text("SELECT 1 FROM live_accounts WHERE id = :id"), {"id": account_id}
        ).first()
        if known is None:
            # Refuse to invent an account. Leave the orphan and let the FK stay blocked.
            logger.warning(
                "Leaving smoke orphan %s: account %s is not in live_accounts",
                deployment_id,
                account_id,
            )
            continue
        # A readable lookup keys on `strategy_name`, because the id is a UUID.
        # `strategy_name` is not unique, so adoption must be unambiguous: more than one candidate,
        # or a candidate that belongs to a different account, would make "the" parent a guess.
        # Re-parenting signals onto the wrong deployment is worse than refusing to start.
        candidates = connection.execute(
            text(
                "SELECT id, account_id FROM live_deployments "
                "WHERE strategy_name = :name ORDER BY id"
            ),
            {"name": deployment_id},
        ).fetchall()
        if len(candidates) > 1:
            raise RuntimeError(
                f"Cannot safely adopt a parent for smoke signals labelled {deployment_id!r}: "
                f"{len(candidates)} live_deployments rows share that strategy_name "
                f"(ids: {', '.join(str(c[0]) for c in candidates[:10])}). Remove or rename the "
                "extra rows so exactly one remains, then restart."
            )
        if candidates and str(candidates[0][1]) != account_id:
            raise RuntimeError(
                f"Cannot safely adopt live_deployments row {candidates[0][0]} for smoke signals "
                f"labelled {deployment_id!r}: it belongs to account {candidates[0][1]!r}, the "
                f"label names account {account_id!r}. Fix the row's account_id or rename it, "
                "then restart."
            )
        existing = candidates[0] if candidates else None
        if existing is not None:
            new_id = str(existing[0])
        else:
            new_id = str(uuid4())
            # Naive UTC, like every other timestamp in this schema: an aware ISO string carries a
            # `+00:00` suffix that sorts and parses differently from the rows around it.
            now = _utcnow_naive().isoformat(sep=" ")
            connection.execute(
                text(
                    "INSERT INTO live_deployments "
                    "(id, strategy_name, account_id, symbols, timeframe, status, "
                    " signal_source, signal_source_type, signal_source_id, symbol_filter, "
                    " signal_config, settings, created_at, updated_at) "
                    "VALUES (:new_id, :name, :account_id, :symbols, '1m', 'PAUSED', "
                    " 'smoke', 'internal', '', '[]', '{}', '{}', :now, :now)"
                ),
                {
                    "new_id": new_id,
                    "name": deployment_id,
                    "account_id": account_id,
                    "symbols": json.dumps(sorted(symbols)),
                    "now": now,
                },
            )
        # The signals still name the descriptive label, which is `strategy_name` rather than `id`.
        # Repoint them, or the parent exists and every signal is still orphaned - the state this
        # function exists to leave behind.
        connection.execute(
            text("UPDATE live_signals SET deployment_id = :new WHERE deployment_id = :old"),
            {"new": new_id, "old": deployment_id},
        )
        resolved += 1
    if resolved:
        logger.info("Backfilled %d smoke deployment row(s) for orphaned signals", resolved)
    return resolved


def _migrate_live_signal_deployment_fk(connection: Connection) -> bool:
    """Add the ``live_signals.deployment_id -> live_deployments.id`` foreign key.

    SQLite cannot add a foreign key to an existing table, so the table is rebuilt: capture index DDL
    *before* dropping, create the new table, copy, drop, rename, restore indexes.

    Three traps this step exists to avoid:

    * reading index DDL after ``DROP TABLE`` silently loses every index, because the drop removes
      them. ``PRAGMA foreign_key_check`` validates referential integrity only and never notices.
    * copying rows that violate the new constraint. That is not caught here either - the surrounding
      ``_schema_migration_connection`` runs ``foreign_key_check`` and raises, rolling the whole
      migration back. So this is safe to attempt while orphans remain: it either lands or changes
      nothing.
    * ``live_executions.signal_id`` already references ``live_signals(id)`` - a foreign key this
      migration does not own and must not drop. With enforcement on, ``DROP TABLE live_signals`` is
      refused *even when every dependent row has been removed*, because the surviving executions
      point at rows inside the table being dropped. Measured on a production clone: the migration
      failed at exactly that statement with no orphan rows left. So enforcement is off for the whole
      swap; ``_schema_migration_connection`` turns it back on after the commit, and this function
      restores both pragmas best-effort in a ``finally``. That restore is only real for
      ``legacy_alter_table``: SQLite ignores a ``foreign_keys`` change made inside a transaction,
      so for a direct caller inside one the outer context manager is what re-enables it.

    Called from ``_migrate_schema``, after ``_backfill_smoke_deployments`` has parented what it can.
    On a database that still carries a non-smoke orphan the rebuild lands, the surrounding
    ``foreign_key_check`` reports the violation and the whole migration rolls back - so this is
    fail-closed, not silent.

    Returns True when the rebuild ran.
    """
    if any(
        row[3] == "deployment_id"
        for row in connection.execute(text("PRAGMA foreign_key_list(live_signals)")).fetchall()
    ):
        return False

    # Capture index DDL before anything is dropped: DROP TABLE removes the indexes with it, and
    # foreign_key_check validates referential integrity only, so lost indexes go unnoticed.
    index_ddl = [
        row[0]
        for row in connection.execute(
            text(
                "SELECT sql FROM sqlite_master WHERE type = 'index' "
                "AND tbl_name = 'live_signals' AND sql IS NOT NULL"
            )
        ).fetchall()
    ]
    create_sql = connection.execute(
        text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'live_signals'")
    ).scalar_one_or_none()
    if not create_sql:
        return False

    # Reuse the real CREATE TABLE text and splice the constraint in just before the closing paren.
    # Rebuilding from a column-name list silently drops PRIMARY KEY, which makes live_signals.id no
    # longer unique - and live_executions has an FK to it, so every later pragma raises
    # "foreign key mismatch" and the database is left unusable. The column-list approach was tried
    # and failed exactly that way.
    closing = create_sql.rstrip().rfind(")")
    if closing == -1:
        return False
    body = create_sql.rstrip()[:closing].rstrip()
    if body.endswith(","):
        body = body[:-1]
    new_create_sql = (
        f"{body},\n\tFOREIGN KEY (deployment_id) REFERENCES live_deployments (id)\n)"
    )

    # The table name is rewritten through a pattern rather than `str.replace`, because SQLite may
    # store it quoted: a rebuild that succeeds leaves `CREATE TABLE "live_signals" (...)` behind,
    # and a plain replace of the unquoted spelling would then match nothing - so a second run (after
    # the FK was lost some other way) would recreate `live_signals` while it still existed.
    new_create_sql, replacements = re.subn(
        r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
        r"(?:\"live_signals\"|`live_signals`|\[live_signals\]|live_signals)",
        "CREATE TABLE live_signals__fk_new",
        new_create_sql,
        count=1,
        flags=re.IGNORECASE,
    )
    if replacements != 1:
        raise RuntimeError(
            "Cannot rebuild live_signals: could not address the table in its own CREATE statement"
        )

    columns = [
        str(row[1])
        for row in connection.execute(text("PRAGMA table_info('live_signals')")).fetchall()
    ]
    if not columns:
        return False
    column_list = ", ".join(
        connection.dialect.identifier_preparer.quote(column) for column in columns
    )

    # `foreign_keys` must be OFF for the whole swap, not just around the DROP. SQLite ignores the
    # pragma while a transaction is open, so setting it mid-transaction leaves enforcement ON and
    # the DROP is still refused. `_schema_migration_connection` already disables it before BEGIN and
    # re-enables it after the commit; the pair below is for callers that do not, and only the
    # `legacy_alter_table` half takes effect inside a transaction.
    #
    # legacy_alter_table keeps RENAME from rewriting the live_executions -> live_signals reference.
    foreign_keys_before = int(connection.execute(text("PRAGMA foreign_keys")).scalar_one())
    legacy_alter_table_before = int(
        connection.execute(text("PRAGMA legacy_alter_table")).scalar_one()
    )
    try:
        connection.execute(text("PRAGMA foreign_keys=OFF"))
        connection.execute(text("PRAGMA legacy_alter_table=ON"))
        connection.execute(text("DROP TABLE IF EXISTS live_signals__fk_new"))
        connection.execute(text(new_create_sql))
        connection.execute(
            text(
                f"INSERT INTO live_signals__fk_new ({column_list}) "
                f"SELECT {column_list} FROM live_signals"
            )
        )
        connection.execute(text("DROP TABLE live_signals"))
        connection.execute(text("ALTER TABLE live_signals__fk_new RENAME TO live_signals"))
    finally:
        connection.execute(text(f"PRAGMA legacy_alter_table={legacy_alter_table_before}"))
        connection.execute(text(f"PRAGMA foreign_keys={foreign_keys_before}"))
    for statement in index_ddl:
        connection.execute(text(statement))
    logger.info("Rebuilt live_signals with the deployment_id foreign key")
    return True


def _has_unique_index_on_column(connection: Connection, table: str, column: str) -> bool:
    """True when ``table`` already enforces UNIQUE on exactly ``column``.

    Covers both shapes SQLite can hold: a named index and the implicit
    ``sqlite_autoindex_*`` behind a table-level UNIQUE constraint, which is what
    ``SQLModel.metadata.create_all`` produces from the model declaration. A
    database created fresh therefore needs no migration, and one created before
    the constraint existed gets a named unique index instead.
    """
    quoted_table = connection.dialect.identifier_preparer.quote(table)
    for row in connection.execute(text(f"PRAGMA index_list({quoted_table})")).fetchall():
        if not bool(row[2]):  # row[2] is the "unique" flag
            continue
        index_name = str(row[1])
        quoted_index = connection.dialect.identifier_preparer.quote(index_name)
        indexed_columns = [
            str(info[2])
            for info in connection.execute(
                text(f"PRAGMA index_info({quoted_index})")
            ).fetchall()
        ]
        if indexed_columns == [column]:
            return True
    return False


def _prune_duplicate_submission_claims(connection: Connection) -> int:
    """Collapse concurrent claims for one deployment down to the live one.

    A plain unique index cannot be created while two rows share a deployment, and
    refusing the migration would take the whole database down for every caller,
    which is a worse outcome than collapsing the duplicates.

    The keeper is the **in-flight** lease, not merely the one with the latest
    ``expires_at``. A lease that has not expired is a submission that may still
    be at the broker, and deleting it would let a second dispatcher submit a
    duplicate; an expired lease is evidence that an outcome was never observed.
    So in-flight wins over expired unconditionally, and only among in-flight
    leases does the latest expiry (the most remaining runway) decide. When every
    lease has expired, the latest one is kept so the deployment stays claimable.
    """
    duplicated = connection.execute(
        text(
            "SELECT deployment_id FROM live_deployment_submission_claims "
            "GROUP BY deployment_id HAVING COUNT(*) > 1"
        )
    ).fetchall()
    now = _utcnow_naive()
    removed = 0
    for (deployment_id,) in duplicated:
        keeper = connection.execute(
            text(
                "SELECT token FROM live_deployment_submission_claims "
                "WHERE deployment_id = :deployment_id "
                "ORDER BY (expires_at > :now) DESC, "
                "expires_at DESC, claimed_at DESC, token DESC LIMIT 1"
            ),
            {"deployment_id": str(deployment_id), "now": now},
        ).first()
        if keeper is None:  # pragma: no cover - the group is non-empty by query
            continue
        result = connection.execute(
            text(
                "DELETE FROM live_deployment_submission_claims "
                "WHERE deployment_id = :deployment_id AND token != :token"
            ),
            {"deployment_id": str(deployment_id), "token": str(keeper[0])},
        )
        dropped = int(result.rowcount or 0)
        removed += dropped
        logger.warning(
            "Collapsed concurrent live deployment submission claims to satisfy the "
            "one-lease-per-deployment invariant; the extra leases were superseded",
            extra={"data": {"deployment_id": str(deployment_id), "dropped": dropped}},
        )
    return removed


def _migrate_live_submission_claim_uniqueness(connection: Connection) -> None:
    """Make the live submission claim mutually exclusive per deployment.

    ``deployment_id`` used to carry only a non-unique index, so two dispatchers
    could both claim the same ACTIVE deployment and both submit. The claim is
    the only thing standing between a stale "still ACTIVE" snapshot and a real
    broker order, so the uniqueness is enforced by the database itself.
    """
    if not _table_column_names(connection, "live_deployment_submission_claims"):
        return
    if _has_unique_index_on_column(
        connection, "live_deployment_submission_claims", "deployment_id"
    ):
        return
    _prune_duplicate_submission_claims(connection)
    connection.execute(
        text(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "uq_live_deployment_submission_claims_deployment "
            "ON live_deployment_submission_claims(deployment_id)"
        )
    )


def _migrate_schema(engine: Engine | None = None) -> None:
    with _schema_migration_connection(engine) as connection:
        # The column migrations must stay ahead of the backfill: `_backfill_smoke_deployments`
        # inserts a `live_deployments` row naming `signal_source`, `settings` and friends, which do
        # not exist on a legacy table until `_add_live_deployment_columns` has run.
        _add_live_deployment_columns(
            connection, _table_column_names(connection, "live_deployments")
        )
        _add_backtests_tags_column(connection)
        _add_backtests_stat_columns(connection)
        _add_live_account_columns(connection)
        _add_service_columns(connection)
        _add_background_task_columns(connection)
        _add_trade_columns(connection)
        _add_live_loss_breaker_state_columns(connection)

        # Parent the smoke-sourced orphans before the FK is added, so the rebuild never copies a
        # row that violates the constraint it is introducing. On a database whose only orphans are
        # smoke-shaped this makes the FK land; anything left over keeps the migration fail-closed
        # via `foreign_key_check` at the end of `_schema_migration_connection`.
        _backfill_smoke_deployments(connection)
        _migrate_live_signal_deployment_fk(connection)

        _migrate_live_signal_discord_identity(connection)
        _migrate_live_signal_idempotency_key(connection)
        _migrate_live_submission_claim_uniqueness(connection)
        _add_live_signal_quote_snapshot_columns(connection)

        _migrate_backtests_equity_curve(connection)
        _migrate_live_executions_dedupe_key(connection)
        _add_live_executions_broker_fill_id(connection)
        _add_live_executions_actual_price_observed(connection)
        _add_live_executions_order_context_columns(connection)
        _add_live_executions_broker_position_id(connection)
        # Last of the additive columns before the rebuild: the rebuild copies every column,
        # so the additive ones must already exist.
        _make_live_executions_commission_nullable(connection)
        # Independent of the rebuild (both run in one transaction); the rebuild copies whatever
        # sign the rows hold, so the order is not load-bearing.
        _migrate_ctrader_commission_to_cost(connection)


def _find_existing_live_signal(
    session: Session, deployment_id: str, discord_msg_id: str
) -> LiveSignalModel | None:
    """Find a persisted signal for one (deployment, discord_message_id) pair."""
    return session.exec(
        select(LiveSignalModel)
        .where(LiveSignalModel.deployment_id == deployment_id)
        .where(LiveSignalModel.discord_message_id == discord_msg_id)
        .limit(1)
    ).first()


def _find_existing_live_signal_by_idempotency_key(
    session: Session, deployment_id: str, idempotency_key: str
) -> LiveSignalModel | None:
    """Find a persisted signal for one (deployment, idempotency_key) pair."""
    return session.exec(
        select(LiveSignalModel)
        .where(LiveSignalModel.deployment_id == deployment_id)
        .where(LiveSignalModel.idempotency_key == idempotency_key)
        .limit(1)
    ).first()


# metadata_json key holding broker order ids that conflicted with a signal's tracked id.
# Reserved for the conflict ledger: producer-supplied values under this key are dropped.
BROKER_ORDER_CONFLICTS_KEY = "conflicting_broker_order_ids"


def _conflicting_broker_order_ids(metadata: Mapping[str, Any]) -> list[str]:
    """Return the recorded conflicting ids, tolerating any malformed stored shape."""
    raw = metadata.get(BROKER_ORDER_CONFLICTS_KEY)
    if raw is None:
        return []
    if not isinstance(raw, list):
        logger.warning(
            "Ignoring malformed %s on live signal metadata (type=%s)",
            BROKER_ORDER_CONFLICTS_KEY,
            type(raw).__name__,
        )
        return []
    return [str(item).strip() for item in raw if str(item).strip()]


def _log_duplicate_live_signal_skipped(record: LiveSignalModel) -> None:
    """Log the one duplicate shape that needs no ledger change (shared by both skip paths)."""
    logger.info(
        "Skipping duplicate live signal (discord_message_id=%s)", record.discord_message_id
    )


#: What :func:`_pause_live_deployment_for_conflict` reports about the halt.
#: "PAUSED": this call wrote the pause. "already-halted": the deployment was already
#: PAUSED or STOPPED, so no new halt was needed (a redelivered conflict).
CONFLICT_HALT_PAUSED = "PAUSED"
CONFLICT_HALT_ALREADY_HALTED = "already-halted"

#: The status a deployment may open a new position from (#126 decision: a pause or a stop
#: blocks entries in every wording of the rule).
LIVE_DISPATCH_ENTRY_STATUSES: tuple[str, ...] = ("ACTIVE",)

#: The statuses a deployment may close a position from. PAUSED is included on purpose
#: (#126 decision): "stop opening new positions" must not also stop a deployment closing
#: what it already holds, or a pause forced by a broker-order-id conflict would leave the
#: known position open until its stop. STOPPED keeps its own cancel-and-flatten
#: enforcement and is absent.
#:
#: One definition for every gate that has to answer it, here and not next to any one of
#: them, because the three callers live in three modules and widening the exit rule in one
#: of them only is how a close silently stops reaching the broker: the daemon's dispatch
#: statuses (:data:`live_runner.daemon.EXIT_DISPATCH_STATUSES`), the atomic submission
#: claim's SQL filter (:func:`claim_live_deployment_submission`) and the halt's
#: "already halted" set (:func:`pause_live_deployment_for_order_conflict`) all derive from
#: this tuple. The values are module constants written here, never caller text, so no
#: request payload can widen them.
LIVE_DISPATCH_EXIT_STATUSES: tuple[str, ...] = ("ACTIVE", "PAUSED")

#: The statuses a conflict halt never touches: they are a stronger operator intent (or a
#: row that is already halted), so a re-pause must leave them exactly as they are.
CONFLICT_HALT_EXEMPT_STATUSES: tuple[str, ...] = ("PAUSED", "STOPPED")


def _pause_live_deployment_for_conflict(session: Session, deployment_id: object) -> str:
    """Halt the deployment named by a conflicted signal, in the caller's transaction.

    The pause is *narrow* on purpose: only this deployment stops. Other deployments on
    the same broker account keep trading, and their positions are untouched.

    Writes through the caller's ``session`` rather than :func:`update_live_deployment_status`
    so the halt and the conflict record that justifies it commit together; a second
    session would take its own write lock inside the open transaction and deadlock. The
    row write itself is the shared one (:func:`_apply_live_deployment_status_row`), so
    the stamp and timestamp rules cannot drift between the two writers.

    Refuses (:data:`CONFLICT_HALT_ALREADY_HALTED`) when the row is already PAUSED - a
    redelivered conflict re-halts nothing - and when it is STOPPED, which is a stronger
    operator intent with its own cancel-and-flatten enforcement that this must never
    downgrade. A deleted deployment is left deleted: the conflict record on the signal is
    the evidence that survives.
    """
    normalized = str(deployment_id or "").strip()
    if not normalized:
        return CONFLICT_HALT_ALREADY_HALTED
    row = session.get(LiveDeploymentModel, normalized)
    if row is None:
        logger.warning(
            "Broker order id conflict on a signal whose deployment no longer exists "
            "(deployment_id=%s); the conflict stays recorded on the signal",
            normalized,
        )
        return CONFLICT_HALT_ALREADY_HALTED
    current_status = str(row.status or "").strip().upper()
    if current_status in {"PAUSED", "STOPPED"}:
        return CONFLICT_HALT_ALREADY_HALTED
    # The same row write `update_live_deployment_status` performs, in this transaction
    # rather than through a second session: a conflict halt that took its own write lock
    # inside this one would deadlock, and one that committed separately would leave a
    # crash between the two commits with a persisted conflict on a still-ACTIVE row.
    _apply_live_deployment_status_row(row, "PAUSED")
    session.add(row)
    return CONFLICT_HALT_PAUSED


def pause_live_deployment_for_order_conflict(deployment_id: str) -> str:
    """Pause one deployment for an unresolved broker order id conflict, atomically.

    The periodic half of the halt (the detection half is
    :func:`_reconcile_existing_live_signal`, which writes inside its own transaction).
    Same rule, one conditional statement: the ``WHERE`` re-tests the row status, so a
    deployment that became ``STOPPED`` between a caller's decision and this call cannot
    be turned into ``PAUSED`` - a weaker state, whose write clears
    ``stopped_enforced_at`` and would report a stop that never got proved.

    Returns:

    * :data:`CONFLICT_HALT_PAUSED` - this call wrote the pause;
    * :data:`CONFLICT_HALT_ALREADY_HALTED` - nothing to do (already PAUSED or STOPPED,
      already deleted, or no such deployment).
    """
    normalized = str(deployment_id or "").strip()
    if not normalized:
        return CONFLICT_HALT_ALREADY_HALTED
    now = _utcnow_naive()
    init_db()
    # The same shared tuple the daemon's halt set and the claim filter read, so the three
    # copies of "which statuses stop a conflict re-pause" cannot widen apart.
    halt_exempt_list = ", ".join(f"'{status}'" for status in CONFLICT_HALT_EXEMPT_STATUSES)
    with get_session() as session:
        result = session.execute(
            text(
                "UPDATE live_deployments "
                "SET status = 'PAUSED', stopped_enforced_at = NULL, updated_at = :now "
                "WHERE id = :deployment_id "
                f"AND UPPER(status) NOT IN ({halt_exempt_list})"
            ),
            {"now": now, "deployment_id": normalized},
        )
        session.commit()
    return CONFLICT_HALT_PAUSED if int(result.rowcount or 0) == 1 else CONFLICT_HALT_ALREADY_HALTED


def _reconcile_existing_live_signal(
    session: Session, existing: LiveSignalModel, record: LiveSignalModel
) -> None:
    """Reconcile a duplicate delivery onto the stored signal and commit.

    Backfills ``broker_order_id`` when the stored row lacks one, and records a different
    broker order id carried by the duplicate in the conflict list
    (``conflicting_broker_order_ids``) instead of replacing the tracked id.
    """
    new_broker_id = (record.broker_order_id or "").strip()
    existing_broker_id = (existing.broker_order_id or "").strip()
    if not new_broker_id or new_broker_id == existing_broker_id:
        _log_duplicate_live_signal_skipped(record)
        return
    # Either a backfill (the stored row has no id) or a conflict (it has a different one). Both
    # are read-modify-writes on state this session may have loaded before a concurrent duplicate
    # committed, so take the write lock and re-read before deciding. Without it two redeliveries
    # with different ids on an empty tracked id would both backfill from a stale empty copy and
    # the loser's id would land nowhere: a live broker order the ledger never tracks.
    session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
    session.refresh(existing)
    existing_broker_id = (existing.broker_order_id or "").strip()
    if not existing_broker_id:
        existing.broker_order_id = new_broker_id
        # Also update metadata_json for consistency
        metadata = dict(existing.metadata_json or {})
        metadata["broker_order_id"] = new_broker_id
        existing.metadata_json = metadata
        session.add(existing)
        session.commit()
        logger.info(
            "Updated existing live signal with broker_order_id (discord_message_id=%s)",
            record.discord_message_id,
        )
        return
    if new_broker_id == existing_broker_id:
        # A concurrent duplicate already stored this very id; ends the lock taken above.
        session.commit()
        _log_duplicate_live_signal_skipped(record)
        return
    # A second, different broker order id for one logical signal: either a second broker
    # order was placed or the ids were mapped wrongly. Either way a broker order may exist
    # that the ledger does not track. The stored id is kept (never overwritten), but the
    # conflicting id is persisted on the signal so operators and reconciliation can find
    # and resolve it instead of it living only in a log line (issue #126).
    metadata = dict(existing.metadata_json or {})
    conflicts = _conflicting_broker_order_ids(metadata)
    if new_broker_id not in conflicts:
        conflicts.append(new_broker_id)
        metadata[BROKER_ORDER_CONFLICTS_KEY] = conflicts
        existing.metadata_json = metadata
        session.add(existing)
    # Fail closed (#126): the halt and the conflict record share one transaction. A warning
    # alone leaves the deployment trading while a broker order it does not track may hold
    # a position, so the affected deployment is paused here and cannot place further
    # entries. Committing the pause separately would leave a crash between the two commits
    # with a persisted conflict on a still-ACTIVE deployment.
    halt_now = _pause_live_deployment_for_conflict(session, existing.deployment_id)
    # Ends the write transaction opened above; a no-op commit when nothing changed.
    session.commit()
    logger.error(
        "ALERT: conflicting broker_order_id for duplicate live signal: an untracked "
        "broker order may exist and the deployment was halted. Resolve the conflict "
        "with the broker before reactivating the deployment "
        "(signal_id=%s, deployment_id=%s, tracked=%s, conflicting=%s, halt=%s)",
        existing.id,
        existing.deployment_id,
        existing_broker_id,
        new_broker_id,
        halt_now,
        extra={
            "data": {
                "alert": "live_broker_order_id_conflict",
                "signal_id": str(existing.id),
                "deployment_id": str(existing.deployment_id),
                "tracked_broker_order_id": existing_broker_id,
                "conflicting_broker_order_id": new_broker_id,
                "conflicting_broker_order_ids": list(conflicts),
                # What this call did to the halt: "PAUSED" when it wrote the pause, and
                # "already-halted" when the deployment was already PAUSED/STOPPED, so a
                # redelivery is not reported as a fresh halt.
                "deployment_halt": halt_now,
            }
        },
    )


def save_live_signal(signal: LiveSignal) -> tuple[str, bool]:
    """Persist a signal and return ``(canonical_signal_id, created)``.

    Discord redeliveries can carry a new in-memory UUID. Returning the canonical
    persisted id lets callers fail closed before submitting another broker order.
    """
    init_db()
    with get_session() as session:
        record = LiveSignalModel.from_live_signal(signal)
        # Deduplicate redeliveries within one deployment while allowing an
        # intentional Discord fan-out to independent deployments.
        discord_msg_id = record.discord_message_id
        deployment_id = record.deployment_id
        if discord_msg_id:
            existing = _find_existing_live_signal(session, deployment_id, discord_msg_id)
            if existing is not None:
                _reconcile_existing_live_signal(session, existing, record)
                return str(existing.id), False
        # C1: non-Discord signals (internal/replay) dedup on the producer-
        # stable idempotency key instead of minting a second broker order.
        if record.idempotency_key:
            existing = _find_existing_live_signal_by_idempotency_key(
                session, deployment_id, record.idempotency_key
            )
            legacy_key = _normalize_optional_id(
                (record.metadata_json or {}).get("legacy_idempotency_key")
            )
            if existing is None and legacy_key and legacy_key != record.idempotency_key:
                # #127: rows written before the timestamp canonicalisation carry the key of the
                # verbatim spelling; a replay across the upgrade must still dedupe against them.
                existing = _find_existing_live_signal_by_idempotency_key(
                    session, deployment_id, legacy_key
                )
            if existing is not None:
                # An identical producer event (same key) is treated as a redelivery. A genuine
                # re-entry byte-identical to an earlier signal cannot be told apart, and
                # trading it again on a guess is the worse failure, so it is swallowed - but
                # never silently: an operator can see which key swallowed which signal.
                logger.warning(
                    "Skipping duplicate live signal: idempotency_key=%s already persisted as "
                    "signal %s (deployment_id=%s, symbol=%s, action=%s); a genuine re-entry "
                    "with identical producer fields is indistinguishable from a redelivery",
                    record.idempotency_key,
                    existing.id,
                    deployment_id,
                    record.symbol,
                    record.action,
                )
                _reconcile_existing_live_signal(session, existing, record)
                return str(existing.id), False
        record_id = str(record.id)
        session.add(record)
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            # Concurrent duplicate: re-query by whichever identity lost the
            # race (discord id or idempotency key) instead of surfacing the
            # constraint as a second broker order.
            existing = None
            if discord_msg_id:
                existing = _find_existing_live_signal(session, deployment_id, discord_msg_id)
            if existing is None and record.idempotency_key:
                existing = _find_existing_live_signal_by_idempotency_key(
                    session, deployment_id, record.idempotency_key
                )
            if existing is None:
                raise
            logger.info(
                "Skipping concurrent duplicate live signal (discord_message_id=%s)",
                discord_msg_id,
            )
            # The loser may carry a broker id the winner lacks or contradicts; record it the
            # same way as a sequential duplicate instead of dropping it.
            _reconcile_existing_live_signal(session, existing, record)
            return str(existing.id), False
    return record_id, True


def _live_signal_rejection_dedupe_key(
    signal: LiveSignal,
    *,
    stage: str,
    metadata: Mapping[str, Any],
) -> str | None:
    """Stable identity for one refused signal, or ``None`` when there is none.

    Same contract as the signal dedupe: a Discord redelivery or an internal
    replay of the same refused signal must not multiply rows. The category is
    the refusal *kind* (the gate's rule name, else the stage) - two refusals
    of the same signal for different reasons are different data points, while
    the quote snapshot inside each row is what actually differs per attempt.
    """
    identity = _normalize_optional_id(metadata.get("discord_message_id")) or (
        _normalize_optional_id(metadata.get("idempotency_key"))
    )
    if identity is None:
        producer_stamp = None
        for key in ("signal_timestamp", "received_at"):
            producer_stamp = canonical_utc_timestamp(metadata.get(key))
            if producer_stamp is not None:
                break
        if producer_stamp is None:
            # No stable identity: every refusal is recorded (NULL dedupe keys
            # never collide), which is the honest answer for a signal nothing
            # can tell apart from its redelivery.
            return None
        identity = producer_stamp
    category = _normalize_optional_id(metadata.get("entry_gate_rejection_rule")) or stage
    material = "|".join(
        [
            str(signal.deployment_id),
            identity,
            str(signal.symbol or "").upper(),
            str(signal.action or "").lower(),
            str(stage or ""),
            str(category or ""),
        ]
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def save_live_signal_rejection(
    signal: LiveSignal,
    *,
    stage: str,
    reason: str,
    extra_metadata: Mapping[str, Any] | None = None,
) -> bool:
    """Persist a live signal refused before its order reached the broker (#134).

    Rejections are part of the cost picture: the entry-deviation gate's refusal
    still carries the quote the signal was judged against (passed via
    ``extra_metadata`` - the gate attaches its record to the exception it
    raises), and earlier refusals still carry provenance and timing. The row
    lands in ``live_signal_rejections``, never ``live_signals``: a signal row
    asserts an order may exist, which dedupe, reconciliation and recovery all
    rely on, and a refusal has no order.

    Returns True when the row was written, False when the same refusal was
    already recorded. Never raises for a duplicate; any other failure
    propagates to the caller, which must treat persistence as best-effort and
    never let it reach the order path.
    """
    init_db()
    metadata = dict(signal.metadata or {})
    if extra_metadata:
        # The refusal-stage record wins over payload values under the same
        # keys, the same rule the accepted path applies to the gate's figures.
        metadata.update(dict(extra_metadata))
    timestamp = (
        signal.timestamp.replace(tzinfo=timezone.utc)
        if signal.timestamp.tzinfo is None
        else signal.timestamp.astimezone(timezone.utc)
    )
    record = LiveSignalRejectionModel(
        deployment_id=str(signal.deployment_id),
        signal_id=str(signal.id),
        symbol=str(signal.symbol or ""),
        action=str(signal.action or ""),
        theoretical_price=(
            _lift_optional_float(signal.theoretical_price) or 0.0
        ),
        timestamp=timestamp,
        stage=str(stage or ""),
        reason=str(reason or ""),
        gate_rejection_rule=_normalize_optional_id(
            metadata.get("entry_gate_rejection_rule")
        ),
        source=str(metadata.get("source", "internal")),
        discord_message_id=_normalize_optional_id(metadata.get("discord_message_id")),
        idempotency_key=_normalize_optional_id(metadata.get("idempotency_key")),
        dedupe_key=_live_signal_rejection_dedupe_key(
            signal, stage=str(stage or ""), metadata=metadata
        ),
        metadata_json=metadata,
        **_live_signal_quote_snapshot_fields(metadata),
    )
    with get_session() as session:
        session.add(record)
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            # The only unique constraint on this table is dedupe_key: a
            # conflict is a redelivery of an already-recorded refusal. Any
            # other integrity failure (e.g. a dangling deployment_id) is a
            # real error and must not masquerade as a skip.
            if record.dedupe_key is None:
                raise
            raced = session.exec(
                select(LiveSignalRejectionModel)
                .where(LiveSignalRejectionModel.dedupe_key == record.dedupe_key)
                .limit(1)
            ).first()
            if raced is None:
                raise
            logger.info(
                "Skipping duplicate live signal rejection (dedupe_key=%s)",
                record.dedupe_key,
            )
            return False
    return True


def _auto_execution_dedupe_key(execution: LiveExecution) -> str:
    """Deterministic dedupe key for a fill whose caller supplied none (C1, #127).

    In order of preference:

    1. **The broker's own fill id** (``broker_fill_id``), scoped by signal and order. It is
       unique per fill by construction, so two genuine partial fills with equal price, quantity
       and timestamp stay two fills, and a redelivery stays one whatever timestamp precision or
       zone it arrives with.
    2. **Fill content**: signal, price, quantity, canonical UTC timestamp and order. A redelivery
       carries identical content, so the key is stable. The timestamp goes through
       :func:`shared.fill_keys.canonical_utc_timestamp` - naive/aware/offset spellings of one
       instant collapse, but precision is never rounded, so fills a microsecond apart differ.

    The content form cannot tell two genuinely distinct fills that agree on every field from one
    fill delivered twice; only a broker id can. Adapters therefore pass a native key themselves
    (``ctrader:deal:...``, ``alpaca:exec:...``) and this is the net underneath them.
    """
    fill_id = execution.broker_fill_id
    if fill_id is not None and int(fill_id) > 0:
        return f"auto:{execution.signal_id}:fill:{execution.broker_order_id}:{int(fill_id)}"
    stamp = canonical_utc_timestamp(execution.timestamp)
    if stamp is None:
        stamp = str(execution.timestamp)
    return (
        f"auto:{execution.signal_id}:{float(execution.actual_price or 0.0):.8f}:"
        f"{float(execution.filled_qty or 0.0):.8f}:{stamp}:{execution.broker_order_id}"
    )


def _log_dedupe_key_owned_by_other_signal(
    existing: LiveExecutionModel, incoming_signal_id: str, dedupe_key: str | None
) -> None:
    """Shout when a dedupe key already belongs to a different signal (#127, C2).

    The key is unique across the whole table, so a repeat under another signal is not a
    redelivery of that fill: it is a fill that is about to be dropped (or, worse, merged into
    someone else's row). Nothing is stored either way; this makes the loss visible.
    """
    logger.error(
        "Dedupe key collision across signals: dedupe_key=%s is already stored for signal %s, "
        "refusing to treat the fill for signal %s as a redelivery of it; the fill is NOT stored",
        dedupe_key,
        existing.signal_id,
        incoming_signal_id,
    )


def _insert_live_execution_locked(session: Session, record: LiveExecutionModel) -> bool:
    """Insert-or-skip one execution under a write lock (C1: single path).

    Both plain and cumulative callers funnel through here so the
    select-check-insert sequence cannot interleave.
    """
    existing = session.exec(
        select(LiveExecutionModel)
        .where(LiveExecutionModel.dedupe_key == record.dedupe_key)
        .limit(1)
    ).first()
    if existing is not None:
        if str(existing.signal_id) != str(record.signal_id):
            _log_dedupe_key_owned_by_other_signal(
                existing, str(record.signal_id), record.dedupe_key
            )
            return False
        logger.info(
            "Skipping duplicate live execution (dedupe_key=%s)", record.dedupe_key
        )
        return False
    session.add(record)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        # CodeRabbit round: the conflict is only a duplicate when the
        # dedupe_key row actually exists — anything else (FK, NOT NULL,
        # CHECK) must propagate instead of masquerading as a skip.
        raced = session.exec(
            select(LiveExecutionModel)
            .where(LiveExecutionModel.dedupe_key == record.dedupe_key)
            .limit(1)
        ).first()
        if raced is None:
            raise
        if str(raced.signal_id) != str(record.signal_id):
            _log_dedupe_key_owned_by_other_signal(raced, str(record.signal_id), record.dedupe_key)
            return False
        logger.info(
            "Skipping duplicate live execution on unique constraint (dedupe_key=%s)",
            record.dedupe_key,
        )
        return False
    return True


def save_live_execution(execution: LiveExecution) -> bool:
    """Persist a fill. Returns False when a duplicate (same dedupe_key) was skipped."""
    init_db()
    with get_session() as session:
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        try:
            record = LiveExecutionModel.from_live_execution(execution)
            if not record.dedupe_key:
                # C1: a missing key must not bypass the partial unique index
                # via NULL — derive it deterministically from the fill.
                record.dedupe_key = _auto_execution_dedupe_key(execution)
            return _insert_live_execution_locked(session, record)
        except Exception:
            session.rollback()
            raise


def save_live_execution_up_to_cumulative(
    execution: LiveExecution,
    broker_cumulative_filled_qty: float,
    *,
    cumulative_avg_price: float | None = None,
) -> float:
    """Atomically persist only the quantity still missing up to a broker cumulative fill.

    ``cumulative_avg_price`` is for a caller that knows the broker's average over the WHOLE
    cumulative quantity but not the price of the missing part - Alpaca's ``filled_avg_price`` on a
    reconciled order (#124). The missing part's price is then derived here, inside the same
    transaction that reads the local quantity, so a stream fill landing between the caller's read
    and this write cannot skew it::

        remainder price = (avg * cumulative - sum(local price * qty)) / missing qty

    The derived price is stored as ``derived``. When it cannot be derived honestly - a local leg
    has no usable price (the formula would silently move that leg's cost onto the remainder), the
    result is not a finite positive price, or it lies outside ``REMAINDER_PRICE_MAX_REL_DEVIATION``
    of the average - the QUANTITY is still persisted, at price 0.0 with ``derived_unavailable``
    (logged): the ledger needs the quantity, and only PnL becomes incomplete. An amendment of an
    existing key is refused (its stored price would need re-deriving too). Without
    ``cumulative_avg_price`` the caller's ``actual_price`` and verdict are stored as-is.
    """
    normalized_signal_id = str(execution.signal_id or "").strip()
    cumulative_qty = float(broker_cumulative_filled_qty or 0.0)
    requested_qty = float(execution.filled_qty or 0.0)
    if not (math.isfinite(cumulative_qty) and math.isfinite(requested_qty)):
        # SQLite stores NaN as NULL, so a non-finite quantity can only fail or corrupt the sum.
        logger.warning(
            "Refusing to persist live execution for signal %s: non-finite quantity "
            "(filled_qty=%r, broker cumulative=%r)",
            normalized_signal_id,
            execution.filled_qty,
            broker_cumulative_filled_qty,
        )
        return 0.0
    if not normalized_signal_id or cumulative_qty <= 0.0 or requested_qty <= 0.0:
        return 0.0
    if cumulative_avg_price is not None:
        cumulative_avg_price = float(cumulative_avg_price)
        if not (math.isfinite(cumulative_avg_price) and cumulative_avg_price > 0.0):
            raise ValueError(
                f"cumulative_avg_price must be finite and positive, got {cumulative_avg_price!r}"
            )

    init_db()
    with get_session() as session:
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        try:
            record = LiveExecutionModel.from_live_execution(execution)
            if not record.dedupe_key:
                record.dedupe_key = _auto_execution_dedupe_key(execution)
            existing = session.exec(
                select(LiveExecutionModel)
                .where(LiveExecutionModel.dedupe_key == record.dedupe_key)
                .limit(1)
            ).first()
            local_filled_qty = float(
                session.exec(
                    select(func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0)).where(
                        LiveExecutionModel.signal_id == normalized_signal_id
                    )
                ).one()
                or 0.0
            )
            if existing is not None and str(existing.signal_id) != normalized_signal_id:
                # The key belongs to ANOTHER signal. The amendment below would grow that signal's
                # row using this signal's cumulative, so it must not run (#127, C2).
                session.rollback()
                _log_dedupe_key_owned_by_other_signal(
                    existing, normalized_signal_id, record.dedupe_key
                )
                return 0.0
            if existing is not None and cumulative_avg_price is not None:
                session.rollback()
                logger.warning(
                    "Refusing to amend live execution %s (dedupe key %s) from a cumulative "
                    "average price: the stored row's own price would need re-deriving",
                    existing.id,
                    existing.dedupe_key,
                )
                return 0.0
            if existing is not None:
                # Same dedupe key. Two very different situations share this branch, and conflating
                # them loses fills:
                #
                #   redelivery   the broker sent the same deal again, unchanged. Dropping it is
                #                right - this is the duplicate the key exists to catch.
                #   amendment    the broker sent the same dealId with a LARGER quantity, because
                #                `ProtoOADeal` carries `filledVolume` and the deal grew. Dropping it
                #                freezes the stored quantity at its first-seen value and the rest of
                #                the fill is never recorded.
                #
                # cTrader exposes no fill-level identifier - a deal entry has dealId, orderId,
                # positionId and symbolId and nothing finer - so an order split into several fills
                # arrives as several deals with distinct dealIds, each stored. That case is already
                # correct. The remaining risk is amendment, and it is handled here: only an increase
                # amends, and a decrease is treated as redelivery rather than shrinking a fill that
                # already happened.
                #
                # The increase is capped by what the broker still says is missing for the whole
                # signal, exactly as the insert path below is. Without the cap a redelivery of a
                # deal whose first insert was itself capped - because the broker's cumulative was
                # lower than the deal claimed - would grow the stored total past the broker's own
                # number, which is the same over-count the dedupe key exists to prevent.
                prior_qty = float(existing.filled_qty or 0.0)
                delta = min(requested_qty - prior_qty, cumulative_qty - local_filled_qty)
                if delta <= 0.0:
                    session.rollback()
                    return 0.0
                existing.filled_qty = prior_qty + delta
                if existing.commission is None or record.commission is None:
                    # A known fee plus an unknown one is unknown (#124): keeping the known part
                    # would read as the whole fee and overstate net PnL.
                    existing.commission = None
                elif record.commission:
                    # Commission was recorded against the first-seen quantity, so only the
                    # incremental slice needs adding. A deal that reports commission per unit is
                    # handled by the caller scaling it, same as the partial-persist path below.
                    existing.commission = float(existing.commission) + float(
                        record.commission
                    ) * (delta / requested_qty)
                if record.actual_price and not existing.actual_price:
                    existing.actual_price = float(record.actual_price)
                    # The verdict describes the stored price, so it travels with it.
                    existing.actual_price_observed = record.actual_price_observed
                if existing.broker_position_id is None and record.broker_position_id is not None:
                    # Only a GROWING amendment reaches this line (delta > 0 above): a fill
                    # first stored before the column existed (or by a build that did not
                    # record it) gains the id its amendment carries; an unchanged
                    # redelivery returns early and backfills nothing (#422).
                    existing.broker_position_id = record.broker_position_id
                session.add(existing)
                session.commit()
                logger.info(
                    "Amended live execution %s: dedupe key %s repeated with a larger quantity, "
                    "filled_qty %s -> %s",
                    existing.id,
                    existing.dedupe_key,
                    prior_qty,
                    existing.filled_qty,
                )
                return delta

            missing_qty = cumulative_qty - local_filled_qty
            persisted_qty = min(requested_qty, missing_qty)
            if persisted_qty <= 0.0:
                session.rollback()
                return 0.0

            if cumulative_avg_price is not None:
                remainder_price = _derive_remainder_price(
                    session,
                    normalized_signal_id,
                    cumulative_avg_price=cumulative_avg_price,
                    cumulative_qty=cumulative_qty,
                    missing_qty=missing_qty,
                )
                # The QUANTITY is recorded either way: exit sizing and duplicate-order protection
                # read filled quantity, and a fill dropped here would be dropped on every pass,
                # because the legs that block the price do not change (review of #143).
                if remainder_price is None:
                    record.actual_price = 0.0
                    record.actual_price_observed = PRICE_DERIVED_UNAVAILABLE
                else:
                    record.actual_price = remainder_price
                    record.actual_price_observed = PRICE_DERIVED

            record.filled_qty = persisted_qty
            if requested_qty != persisted_qty and record.commission:
                record.commission *= persisted_qty / requested_qty
            if not _insert_live_execution_locked(session, record):
                session.rollback()
                return 0.0
            return persisted_qty
        except Exception:
            session.rollback()
            raise


#: A derived remainder price must lie within this fraction of the order's own ``filled_avg_price``
#: (review of #143). The average is a quantity-weighted mean of every fill of the ONE order, and
#: the orders this platform submits (market and bracket entries) fill within seconds, so a real
#: fill more than 10% away from its own order's average is implausible. The remainder price is
#: also an amplifier: any error in a local leg's price or quantity is divided by the (often small)
#: missing quantity. A result outside the band therefore says a local leg is inconsistent, not that
#: the market moved - and the cost of a false rejection is bounded: the quantity is still recorded
#: (`derived_unavailable`), only PnL is reported incomplete.
REMAINDER_PRICE_MAX_REL_DEVIATION = 0.10


def _derive_remainder_price(
    session: Session,
    signal_id: str,
    *,
    cumulative_avg_price: float,
    cumulative_qty: float,
    missing_qty: float,
    broker_order_id: str | None = None,
) -> float | None:
    """The price of the quantity a signal is still missing, from the broker's cumulative average.

    ``broker_order_id`` scopes the local legs to one broker order's fills: a broker-close
    signal carries one leg's fills next to its siblings', and only the same leg's earlier
    slices belong in this leg's notional. ``None`` (logged) when it cannot be derived
    honestly: a local leg has no usable price (an unusable verdict, or a non-positive or
    non-finite price - `derived` legs are usable), or the result is not finite and positive,
    or it lies outside ``REMAINDER_PRICE_MAX_REL_DEVIATION`` of the average. See
    `save_live_execution_up_to_cumulative`.
    """
    legs_query = select(
        LiveExecutionModel.id,
        LiveExecutionModel.actual_price,
        LiveExecutionModel.filled_qty,
        LiveExecutionModel.actual_price_observed,
    ).where(LiveExecutionModel.signal_id == signal_id)
    if broker_order_id is not None:
        legs_query = legs_query.where(
            LiveExecutionModel.broker_order_id == broker_order_id
        )
    legs = session.exec(legs_query).all()
    local_notional = 0.0
    for leg_id, price, qty, observed in legs:
        if not execution_price_is_usable(price, observed):
            logger.warning(
                "Reconciled remainder for signal %s gets no price: local execution %s has no "
                "usable price (actual_price=%r, actual_price_observed=%r), so the remainder price "
                "cannot be derived from the broker's cumulative average; its quantity is still "
                "recorded",
                signal_id,
                leg_id,
                price,
                observed,
            )
            return None
        local_notional += float(price) * float(qty or 0.0)
    remainder_price = (cumulative_avg_price * cumulative_qty - local_notional) / missing_qty
    if not (math.isfinite(remainder_price) and remainder_price > 0.0):
        problem = "is not a finite positive price"
    elif (
        abs(remainder_price - cumulative_avg_price)
        > REMAINDER_PRICE_MAX_REL_DEVIATION * cumulative_avg_price
    ):
        problem = (
            f"is more than {REMAINDER_PRICE_MAX_REL_DEVIATION:.0%} away from the order's own "
            "average, which says a local leg is inconsistent"
        )
    else:
        return remainder_price
    logger.warning(
        "Reconciled remainder for signal %s gets no price: derived remainder price %r %s "
        "(broker average %r over %r, local notional %r, missing %r); its quantity is still "
        "recorded",
        signal_id,
        remainder_price,
        problem,
        cumulative_avg_price,
        cumulative_qty,
        local_notional,
        missing_qty,
    )
    return None


def _naive_utc(value: datetime) -> datetime:
    """``value`` as the naive UTC wall time SQLite stores, so bounds compare like with like."""
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _account_execution_rows_query(account_id: str) -> SelectOfScalar:
    return (
        select(LiveExecutionModel, LiveSignalModel)
        .join(LiveSignalModel, LiveSignalModel.id == LiveExecutionModel.signal_id)
        .join(LiveDeploymentModel, LiveDeploymentModel.id == LiveSignalModel.deployment_id)
        .where(LiveDeploymentModel.account_id == account_id)
    )


def _commission_backfill_row(execution: LiveExecutionModel, signal: LiveSignalModel) -> dict:
    timestamp = execution.timestamp
    if timestamp is not None and timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return {
        "execution_id": str(execution.id),
        "signal_id": str(execution.signal_id),
        "deployment_id": str(signal.deployment_id),
        "symbol": str(signal.symbol or ""),
        "action": str(signal.action or "").strip().lower(),
        "actual_price": float(execution.actual_price or 0.0),
        "filled_qty": float(execution.filled_qty or 0.0),
        "commission": _optional_commission(execution),
        "timestamp": timestamp,
        "broker_order_id": str(execution.broker_order_id or ""),
    }


def list_live_executions_missing_commission(
    account_id: str, *, since: datetime, until: datetime
) -> list[dict[str, Any]]:
    """The account's executions whose commission is still unknown (NULL), in ``[since, until)``.

    Scoped through the signal's deployment to ``account_id``, so it spans every deployment of the
    account - a broker fee is charged per account, not per deployment (#124).
    """
    normalized_account_id = str(account_id or "").strip()
    if not normalized_account_id:
        return []
    init_db()
    with get_session() as session:
        rows = session.exec(
            _account_execution_rows_query(normalized_account_id)
            .where(LiveExecutionModel.commission.is_(None))
            .where(LiveExecutionModel.timestamp >= _naive_utc(since))
            .where(LiveExecutionModel.timestamp < _naive_utc(until))
            .order_by(LiveExecutionModel.timestamp.asc(), LiveExecutionModel.id.asc())
        ).all()
    return [_commission_backfill_row(execution, signal) for execution, signal in rows]


def list_live_executions_for_broker_orders(
    account_id: str, broker_order_ids: list[str]
) -> list[dict[str, Any]]:
    """Every execution of ``account_id`` recorded against one of ``broker_order_ids``.

    Includes rows whose commission is already known, so a caller can tell a group it may price
    from one that is partly priced already, and an order this account never recorded from one it
    did.
    """
    normalized_account_id = str(account_id or "").strip()
    order_ids = sorted({str(item).strip() for item in broker_order_ids if str(item).strip()})
    if not normalized_account_id or not order_ids:
        return []
    init_db()
    with get_session() as session:
        rows = session.exec(
            _account_execution_rows_query(normalized_account_id)
            .where(LiveExecutionModel.broker_order_id.in_(order_ids))
            .order_by(LiveExecutionModel.timestamp.asc(), LiveExecutionModel.id.asc())
        ).all()
    return [_commission_backfill_row(execution, signal) for execution, signal in rows]


def apply_live_execution_commissions(account_id: str, commissions: Mapping[str, float]) -> int:
    """Set the commission of still-unknown executions of one account, all or nothing.

    Every id must belong to ``account_id`` and still have a NULL commission; otherwise nothing is
    written and 0 is returned (logged). That makes the backfill safe against a concurrent writer and
    against a stale read: a fee allocated across a group is either applied to the whole group or
    not at all, and a fee that is already known is never overwritten. Returns the rows updated.

    Raises ValueError on a non-finite or negative commission - a caller bug, not broker data.
    """
    normalized_account_id = str(account_id or "").strip()
    updates: dict[str, float] = {}
    for execution_id, value in commissions.items():
        number = float(value)
        if not (math.isfinite(number) and number >= 0.0):
            raise ValueError(
                f"commission for execution {execution_id!r} must be finite and non-negative, "
                f"got {value!r}"
            )
        updates[str(execution_id)] = number
    if not normalized_account_id or not updates:
        return 0
    init_db()
    with get_session() as session:
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        try:
            rows = session.exec(
                _account_execution_rows_query(normalized_account_id)
                .where(LiveExecutionModel.id.in_(sorted(updates)))
                .where(LiveExecutionModel.commission.is_(None))
            ).all()
            if len(rows) != len(updates):
                session.rollback()
                logger.warning(
                    "Not applying backfilled commissions for account %s: %s of %s execution(s) "
                    "are no longer unknown or do not belong to the account",
                    normalized_account_id,
                    len(updates) - len(rows),
                    len(updates),
                )
                return 0
            for execution, _signal in rows:
                execution.commission = updates[str(execution.id)]
                session.add(execution)
            session.commit()
        except Exception:
            session.rollback()
            raise
    return len(updates)


def get_live_signal_filled_qty(signal_id: str) -> float:
    """Return the cumulative quantity persisted across execution events for a signal."""
    normalized_signal_id = str(signal_id or "").strip()
    if not normalized_signal_id:
        return 0.0
    init_db()
    with get_session() as session:
        filled_qty = session.exec(
            select(func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0)).where(
                LiveExecutionModel.signal_id == normalized_signal_id
            )
        ).one()
    return float(filled_qty or 0.0)


# ─── broker-side closes (#144) ────────────────────────────────────────────────────────────────────

#: Metadata key marking a signal this platform created to carry a broker-side close (#144): a
#: bracket's stop/target leg fill, or a broker-side SL/TP close. It belongs to the same
#: deployment as the signal whose position it closed, so the deployment's ledger nets it, but it
#: is neither an entry nor an exit order of ours - nothing dispatches it to a broker.
BROKER_SIDE_CLOSE_KEY = "broker_side_close"
#: Metadata key: which kind of broker-side close the signal carries (see the callers).
BROKER_CLOSE_REASON_KEY = "broker_close_reason"
#: Metadata key: the signal whose position the close reduced.
BROKER_CLOSE_PARENT_SIGNAL_KEY = "parent_signal_id"

#: `source` of a broker-close signal. Deliberately neither `internal` nor `discord*`: the replay
#: path only replays those two, and a close that already happened at the broker must never be
#: re-submitted as a new order.
BROKER_CLOSE_SIGNAL_SOURCE = "broker_close"

#: Namespace for the deterministic ids of broker-close signals.
_BROKER_CLOSE_NAMESPACE = uuid5(NAMESPACE_URL, "trading-platform/live/broker-side-close")

#: Close reasons an adapter passes to :func:`record_live_broker_side_close_fill`.
BROKER_CLOSE_REASON_ALPACA_STOP_LEG = "alpaca_bracket_stop"
BROKER_CLOSE_REASON_ALPACA_TARGET_LEG = "alpaca_bracket_target"
BROKER_CLOSE_REASON_ALPACA_LEG = "alpaca_bracket_leg"
#: The protective-stop heal's market close (#435): a ``-reprotect`` order that
#: is not a bracket leg at all, so it must not book as ``alpaca_bracket_leg``.
BROKER_CLOSE_REASON_ALPACA_REPROTECT_CLOSE = "alpaca_reprotect_close"
#: A cTrader position close the platform did not submit (SL/TP, flatten, manual).
#: cTrader does not say WHICH of those fired, so one reason covers them all; the
#: deal -> position -> opening-order -> clientOrderId chain is what makes the
#: attribution exact rather than guessed.
BROKER_CLOSE_REASON_CTRADER_POSITION_CLOSE = "ctrader_position_close"


def broker_close_signal_id(parent_signal_id: str) -> str:
    """The stable id of the close signal carrying one parent signal's broker-side closes (#144).

    Keyed on the parent signal alone, never on the close reason: every close of one entry - a
    stop leg, a target leg, a broker-side SL/TP deal - reduces the same quantity, so they must
    share one close signal or the same fill would be counted once per reason. The reason stays
    an audit field in the signal's metadata.
    """
    return str(uuid5(_BROKER_CLOSE_NAMESPACE, str(parent_signal_id or "")))


def get_live_signal_account_id(signal_id: str) -> str | None:
    """The account id of the deployment a live signal belongs to, or ``None``.

    A broker-side close resolved through a position's opening order must prove
    the signal it names lives on THIS account before its ledger may be reduced:
    a ``clientOrderId`` is only a UUID, and a UUID persisted under another
    account's deployment would otherwise receive the close (#144).
    """
    normalized_signal_id = str(signal_id or "").strip()
    if not normalized_signal_id:
        return None
    init_db()
    with get_session() as session:
        account_id = session.exec(
            select(LiveDeploymentModel.account_id)
            .join(
                LiveSignalModel,
                LiveSignalModel.deployment_id == LiveDeploymentModel.id,
            )
            .where(LiveSignalModel.id == normalized_signal_id)
        ).first()
    return str(account_id) if account_id is not None else None


def live_execution_dedupe_key_exists(dedupe_key: str) -> bool:
    """Whether an execution row already carries this dedupe key (#144).

    ``record_live_broker_side_close_fill`` returns ``0.0`` both for a duplicate
    and for a refusal, and the caller must tell them apart: a duplicate is a
    handled fill, a refusal is a ledger gap that has to be flagged. The key is
    the broker-native identity both the stream and the reconcile pass derive,
    so its presence is the honest answer.
    """
    normalized_key = str(dedupe_key or "").strip()
    if not normalized_key:
        return False
    init_db()
    with get_session() as session:
        row = session.exec(
            select(LiveExecutionModel.id)
            .where(LiveExecutionModel.dedupe_key == normalized_key)
            .limit(1)
        ).first()
    return row is not None


def list_live_execution_broker_position_ids(signal_id: str) -> list[int]:
    """The distinct broker position ids recorded on one signal's fills (#422).

    The cTrader exit resolver prefers this persisted ``deal.positionId`` over
    re-deriving the entry->position mapping with an order-list read. Returns
    only positive ids; an empty list means the signal predates the column (or
    its broker never stated one) and the caller falls back to the resolver.
    """
    normalized_signal_id = str(signal_id or "").strip()
    if not normalized_signal_id:
        return []
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(LiveExecutionModel.broker_position_id)
            .where(LiveExecutionModel.signal_id == normalized_signal_id)
            .where(LiveExecutionModel.broker_position_id.is_not(None))
            .distinct()
        ).all()
    return sorted(
        {int(value) for value in rows if value is not None and int(value) > 0}
    )


def live_execution_dedupe_keys_present(dedupe_keys: Iterable[str]) -> set[str]:
    """The subset of ``dedupe_keys`` an execution row already carries.

    Bulk form of :func:`live_execution_dedupe_key_exists` for callers that
    must classify many flagged deals in one pass (the broker-close reconcile
    skips re-queueing windows for deals the ledger already booked).
    """
    normalized_keys = {
        str(key).strip() for key in dedupe_keys if str(key or "").strip()
    }
    if not normalized_keys:
        return set()
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(LiveExecutionModel.dedupe_key).where(
                LiveExecutionModel.dedupe_key.in_(normalized_keys)
            )
        ).all()
    return {str(row) for row in rows}


def get_live_signal_filled_qty_for_broker_order(signal_id: str, broker_order_id: str) -> float:
    """The quantity already recorded for one signal and one broker order (a leg's own id).

    A reconciliation pass reads the leg's broker-side cumulative, which covers every partial fill
    of that leg, so only the slice still missing may be persisted. Summing per (signal, broker
    order) keeps a sibling leg's fills out of that arithmetic (#144).
    """
    normalized_signal_id = str(signal_id or "").strip()
    normalized_order_id = str(broker_order_id or "").strip()
    if not normalized_signal_id or not normalized_order_id:
        return 0.0
    init_db()
    with get_session() as session:
        filled_qty = session.exec(
            select(func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0)).where(
                LiveExecutionModel.signal_id == normalized_signal_id
            )
            .where(LiveExecutionModel.broker_order_id == normalized_order_id)
        ).one()
    return float(filled_qty or 0.0)


def record_live_broker_side_close_fill(
    *,
    parent_signal_id: str,
    close_reason: str,
    filled_qty: float,
    actual_price: float,
    actual_price_observed: str | None,
    commission: float | None,
    timestamp: datetime,
    broker_order_id: str,
    dedupe_key: str,
    broker_fill_id: int | None = None,
    close_side: str | None = None,
    cumulative_filled_qty: float | None = None,
    cumulative_avg_price: float | None = None,
    order_type: str | None = None,
    requested_qty: float | None = None,
) -> float:
    """Record a broker-side close against the parent signal's deployment ledger (#144).

    A broker-side close - an Alpaca bracket's stop/target leg, and (once that path lands) a
    cTrader position's SL/TP close - is an order the platform never submitted, so its fill arrives
    with no signal of ours to attribute it to. Left unrecorded it shrinks the broker position
    while every ledger still counts the shares, and #142's guard then reports a mismatch on every
    later exit for that account and symbol: the exit is capped at the broker position, which on a
    netted account can be another deployment's share.

    The close is carried by a signal of the parent's own deployment whose action is the
    *reducing* side (a sell for a buy entry), so the deployment's signed net filled quantity
    falls by exactly what the broker closed - the same ledger every exit is sized against, whose
    signs come from the parent signal's action. The signal id is derived from the parent signal
    alone, so a redelivered fill, a reconnect and a second partial fill of the same leg all reuse
    one close signal; only the fills differ, and they go through the same single locked insert
    path as every other fill (:func:`save_live_execution`) with the caller's broker-native
    dedupe key, so a redelivery is a skip rather than a second row. The row is written here
    rather than through :func:`save_live_signal` because a broker close is no producer event:
    neither that function's discord nor its idempotency dedupe describes it, and a second call
    for the same parent would collide on the primary key rather than reuse the row.

    Returns the quantity newly persisted, ``0.0`` when nothing was written (a duplicate, a
    non-positive quantity, or a refusal below). Refusals never write and are logged: they are
    broker facts this function cannot honestly attribute, and an invented attribution is the
    failure mode it exists to prevent.

    Refuses - returning ``0.0`` - when the parent signal is unknown, its action is neither
    ``buy`` nor ``sell``, ``close_side`` contradicts the reducing side the parent's action
    implies (a fill that would *extend* the position must never be recorded as a close), the
    quantity is not finite and positive, or the caller supplied no timestamp.

    Two caps keep the ledger honest inside the same ``BEGIN IMMEDIATE``: a fill is never
    booked past the broker order's own cumulative filled quantity (``cumulative_filled_qty``,
    scoped to this ``broker_order_id`` so a sibling leg's fills do not count), and never past
    the parent signal's filled quantity minus what its close signal already carries - so a
    double-booked fill (two dedupe keys for one broker fill) cannot drive the ledger below
    zero. When ``cumulative_avg_price`` is supplied and the caller's price is unusable, the
    missing slice's price is derived from the broker's cumulative average exactly the way
    :func:`save_live_execution_up_to_cumulative` does (``derived``, or
    ``derived_unavailable`` with the quantity still recorded).

    ``order_type`` and ``requested_qty`` carry the closing order's own context onto the fill
    row (#134) when the caller's broker payload states them; both stay ``None`` otherwise.
    """
    normalized_parent = str(parent_signal_id or "").strip()
    normalized_reason = str(close_reason or "").strip()
    if not normalized_parent or not normalized_reason:
        logger.warning(
            "Broker-side close fill carries no parent signal or no close reason; "
            "refusing to attribute it",
            extra={
                "data": {
                    "parent_signal_id": str(parent_signal_id or ""),
                    "close_reason": str(close_reason or ""),
                    "broker_order_id": str(broker_order_id or ""),
                }
            },
        )
        return 0.0
    quantity = float(filled_qty or 0.0)
    if not math.isfinite(quantity) or quantity <= 0.0:
        # SQLite stores NaN as NULL, so a non-finite quantity can only fail or corrupt the sum.
        logger.warning(
            "Refusing to record a broker-side close fill with a non-positive or non-finite "
            "quantity (parent_signal_id=%s, close_reason=%s, filled_qty=%r)",
            normalized_parent,
            normalized_reason,
            filled_qty,
        )
        return 0.0
    stamp = timestamp if isinstance(timestamp, datetime) else None
    if stamp is None:
        logger.warning(
            "Refusing to record a broker-side close fill without a timestamp: the execution "
            "ledger is ordered by it and a fabricated time could not be corrected later "
            "(parent_signal_id=%s, close_reason=%s)",
            normalized_parent,
            normalized_reason,
        )
        return 0.0
    if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    if cumulative_filled_qty is not None:
        cumulative_filled_qty = float(cumulative_filled_qty)
        if not (math.isfinite(cumulative_filled_qty) and cumulative_filled_qty > 0.0):
            raise ValueError(
                "cumulative_filled_qty must be finite and positive, got "
                f"{cumulative_filled_qty!r}"
            )

    init_db()
    with get_session() as session:
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        try:
            parent = session.get(LiveSignalModel, normalized_parent)
            if parent is None:
                session.rollback()
                logger.warning(
                    "Broker-side close fill names no persisted parent signal; refusing to "
                    "attribute it (parent_signal_id=%s, close_reason=%s, broker_order_id=%s)",
                    normalized_parent,
                    normalized_reason,
                    str(broker_order_id or ""),
                )
                return 0.0
            parent_action = str(parent.action or "").strip().lower()
            if parent_action not in {"buy", "sell"}:
                session.rollback()
                logger.warning(
                    "Refusing to record a broker-side close for a parent signal whose action "
                    "has no position sign (parent_signal_id=%s, action=%r, close_reason=%s)",
                    normalized_parent,
                    parent.action,
                    normalized_reason,
                )
                return 0.0
            reducing_side = "sell" if parent_action == "buy" else "buy"
            requested_side = str(close_side or "").strip().lower()
            if requested_side and requested_side != reducing_side:
                session.rollback()
                logger.warning(
                    "Refusing to record a broker-side close on the extending side: the parent "
                    "signal is a %s, so only a %s reduces it (parent_signal_id=%s, "
                    "close_reason=%s, side=%r)",
                    parent_action,
                    reducing_side,
                    normalized_parent,
                    normalized_reason,
                    close_side,
                )
                return 0.0

            close_signal_id = broker_close_signal_id(normalized_parent)
            close_signal = session.get(LiveSignalModel, close_signal_id)
            if close_signal is None:
                close_signal = LiveSignalModel(
                    id=close_signal_id,
                    deployment_id=str(parent.deployment_id),
                    # The parent's symbol, upper-cased the way the ledger and the exit sizing
                    # compare it (`func.upper(...) == symbol.upper()`).
                    symbol=str(parent.symbol or "").upper(),
                    action=reducing_side,
                    # No price of ours belongs to a close the broker made: the fill's own price
                    # is recorded on the execution, which is what PnL reads.
                    theoretical_price=0.0,
                    timestamp=stamp,
                    source=BROKER_CLOSE_SIGNAL_SOURCE,
                    broker_order_id="",
                    discord_message_id=None,
                    idempotency_key=None,
                    metadata_json={
                        BROKER_SIDE_CLOSE_KEY: True,
                        BROKER_CLOSE_REASON_KEY: normalized_reason,
                        BROKER_CLOSE_PARENT_SIGNAL_KEY: normalized_parent,
                    },
                )
                session.add(close_signal)
                try:
                    # ``flush`` and not ``commit``: the whole function runs inside one
                    # ``BEGIN IMMEDIATE``, and committing here would end it - the execution
                    # insert below would then run without the write lock this function holds
                    # (the PR body's "one transaction" claim depends on this). A flush is
                    # enough to make the close signal's primary key real for the insert below.
                    session.flush()
                except IntegrityError:
                    # A concurrent close of the same parent: the row is there, which is all this
                    # path needs (no broker order is ever dispatched for it).
                    session.rollback()
                    close_signal = session.get(LiveSignalModel, close_signal_id)
                    if close_signal is None:
                        raise

            # #144: two caps, both read inside this BEGIN IMMEDIATE so a concurrent fill
            # cannot slip between the check and the insert. First the broker order's own
            # cumulative, scoped to THIS leg's broker_order_id so a sibling leg's fills on
            # the same close signal do not count against it; then the parent's filled
            # quantity minus what the close signal already carries, so no double-booked
            # fill (two dedupe keys for one broker fill) can drive the ledger below zero.
            broker_key = str(broker_order_id or "")
            recorded_for_order = 0.0
            if broker_key:
                recorded_for_order = float(
                    session.exec(
                        select(
                            func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0)
                        ).where(
                            LiveExecutionModel.signal_id == close_signal_id,
                            LiveExecutionModel.broker_order_id == broker_key,
                        )
                    ).one()
                    or 0.0
                )
            if cumulative_filled_qty is not None:
                order_remaining = float(cumulative_filled_qty) - recorded_for_order
                if order_remaining <= 0.0:
                    # The leg's broker cumulative is already fully booked: a delayed
                    # stream event after a reconcile pass, or a redelivery under a new key.
                    session.rollback()
                    return 0.0
                quantity = min(quantity, order_remaining)
            parent_filled_qty = float(
                session.exec(
                    select(func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0)).where(
                        LiveExecutionModel.signal_id == normalized_parent
                    )
                ).one()
                or 0.0
            )
            already_closed_qty = float(
                session.exec(
                    select(func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0)).where(
                        LiveExecutionModel.signal_id == close_signal_id
                    )
                ).one()
                or 0.0
            )
            unclosed_qty = parent_filled_qty - already_closed_qty
            if unclosed_qty <= 0.0:
                session.rollback()
                logger.warning(
                    "Refusing to record a broker-side close beyond the parent signal's "
                    "filled quantity: %s of %s is already closed (parent_signal_id=%s, "
                    "close_reason=%s, broker_order_id=%s)",
                    already_closed_qty,
                    parent_filled_qty,
                    normalized_parent,
                    normalized_reason,
                    broker_key,
                )
                return 0.0
            quantity = min(quantity, unclosed_qty)

            actual_price = float(actual_price or 0.0)
            price_observed = actual_price_observed
            if (
                cumulative_avg_price is not None
                and cumulative_filled_qty is not None
                and not execution_price_is_usable(actual_price, price_observed)
            ):
                # The caller knows the broker's average over this leg's WHOLE cumulative
                # but not the missing slice's price (a partial backfill): derive it the
                # way `save_live_execution_up_to_cumulative` does, scoped to this leg's
                # own earlier fills so a sibling leg's notional stays out.
                cumulative_avg_price = float(cumulative_avg_price)
                if not (math.isfinite(cumulative_avg_price) and cumulative_avg_price > 0.0):
                    raise ValueError(
                        "cumulative_avg_price must be finite and positive, got "
                        f"{cumulative_avg_price!r}"
                    )
                remainder_price = _derive_remainder_price(
                    session,
                    close_signal_id,
                    cumulative_avg_price=cumulative_avg_price,
                    cumulative_qty=float(cumulative_filled_qty),
                    missing_qty=float(cumulative_filled_qty) - recorded_for_order,
                    broker_order_id=broker_key or None,
                )
                if remainder_price is None:
                    actual_price = 0.0
                    price_observed = PRICE_DERIVED_UNAVAILABLE
                else:
                    actual_price = remainder_price
                    price_observed = PRICE_DERIVED

            execution = LiveExecution(
                signal_id=UUID(close_signal_id),
                actual_price=actual_price,
                actual_price_observed=price_observed,
                filled_qty=quantity,
                commission=commission,
                timestamp=stamp,
                broker_order_id=str(broker_order_id or ""),
                broker_fill_id=broker_fill_id,
                dedupe_key=dedupe_key,
                order_type=order_type,
                requested_qty=requested_qty,
            )
            record = LiveExecutionModel.from_live_execution(execution)
            if not record.dedupe_key:
                # A caller that supplied no key still gets the auto-derived one (C1/#127)
                # rather than a NULL that bypasses the unique index.
                record.dedupe_key = _auto_execution_dedupe_key(execution)
            if not _insert_live_execution_locked(session, record):
                session.rollback()
                return 0.0
            session.commit()
        except Exception:
            session.rollback()
            raise
    return quantity


#: ``live_control_audit.action`` written when a close the ledgers never saw could
#: not be attributed to one deployment (#144 maintainer decision). The audit row
#: is the durable flag; periodic broker reconciliation (#330) acts on the
#: ledger-vs-broker mismatch it computes itself, and this record is what tells an
#: operator the gap was already detected rather than discovered at the next exit.
LEDGER_RECONCILIATION_AUDIT_ACTION = "ledger_reconciliation_required"


def flag_live_ledger_reconciliation(
    *,
    account_id: str,
    symbol: str,
    cause: str,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Flag that an account+symbol ledger no longer explains the broker position.

    Written when a broker-side close cannot be attributed to exactly one
    deployment's parent signal - a flatten, a manual close, or a position whose
    opening orders name several signals (a netted book). The fill is NOT
    guessed into a ledger: the flag plus the caller's ERROR alert is the surface
    (#144 decision), and the next exit's ``LedgerMismatchError`` or the periodic
    broker reconciliation is what acts on it. Never raises - an audit write that
    could abort fill handling would be a worse failure than the missing flag.
    """
    return record_live_control_audit(
        action=LEDGER_RECONCILIATION_AUDIT_ACTION,
        target_type="account_symbol",
        target_id=f"{str(account_id or '').strip()}:{str(symbol or '').strip().upper()}",
        actor="live-runner",
        detail={
            "account_id": str(account_id or ""),
            "symbol": str(symbol or "").strip().upper(),
            "cause": str(cause or ""),
            **dict(detail or {}),
        },
    )


def list_live_ledger_reconciliation_deal_ids(account_id: str) -> set[int]:
    """Deal ids already carrying a ``ledger_reconciliation_required`` flag.

    The flag rows are the durable "already surfaced" set: a restart must not
    write a second flag (and re-break an operator resolution) for the same
    unattributable broker close. The set suppresses RE-FLAGGING only - it is
    NOT a reason to skip the booking attempt. A deal flagged for a transient
    cause is retried by later reconcile passes and, once booked, supersedes
    the flag with a ``ledger_reconciliation_resolved`` row. Resolved flags
    still count here: resolution means the operator handled that deal, not
    that the scan may flag it again.
    """
    normalized_account = str(account_id or "").strip()
    if not normalized_account:
        return set()
    like_pattern = _ledger_flag_account_like(normalized_account)
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(LiveControlAuditModel.detail_json)
            .where(LiveControlAuditModel.action == LEDGER_RECONCILIATION_AUDIT_ACTION)
            .where(LiveControlAuditModel.target_id.like(like_pattern, escape="\\"))
        ).all()
    deal_ids: set[int] = set()
    for detail in rows:
        if not isinstance(detail, dict):
            continue
        try:
            deal_id = int(detail.get("deal_id") or 0)
        except (TypeError, ValueError):
            continue
        if deal_id > 0:
            deal_ids.add(deal_id)
    return deal_ids


def list_live_ledger_reconciliation_flag_entries(
    account_id: str,
) -> list[dict[str, Any]]:
    """``{"target_id", "detail", "created_at"}`` per flag row on an account.

    Same rows :func:`list_live_ledger_reconciliation_flag_details` returns,
    plus the audit timestamp: flags written before ``deal_timestamp_ms``
    existed have no deal time of their own, so the reconcile pass derives
    their retry window from when the flag itself was raised.
    """
    normalized_account = str(account_id or "").strip()
    if not normalized_account:
        return []
    like_pattern = _ledger_flag_account_like(normalized_account)
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(
                LiveControlAuditModel.target_id,
                LiveControlAuditModel.detail_json,
                LiveControlAuditModel.created_at,
            )
            .where(LiveControlAuditModel.action == LEDGER_RECONCILIATION_AUDIT_ACTION)
            .where(LiveControlAuditModel.target_id.like(like_pattern, escape="\\"))
        ).all()
    return [
        {
            "target_id": str(target_id),
            "detail": dict(detail),
            "created_at": created_at,
        }
        for target_id, detail, created_at in rows
        if isinstance(detail, dict)
    ]


def list_live_ledger_reconciliation_flag_details(account_id: str) -> list[dict[str, Any]]:
    """The ``detail`` payloads of every ledger-reconciliation flag on an account.

    The reconcile pass uses these to re-queue the deal windows of flags whose
    cause was transient (an unreadable order list, a refused record): the
    durable flag set suppresses re-flagging, but the booking attempt itself
    must be retried. Resolved flags are included - flag resolution never
    books the fill, so a still-transient deal stays worth retrying.
    """
    return [
        entry["detail"]
        for entry in list_live_ledger_reconciliation_flag_entries(account_id)
    ]


def get_live_deployment_net_filled_qty(deployment_id: str, symbol: str) -> float:
    """The deployment's own signed net filled quantity for ``symbol`` (#121).

    This is the ledger an exit signal closes against: buy fills count positive,
    sell fills negative, summed over every signal *this* deployment persisted for
    the symbol. Another deployment's fills on the same (netted) broker position
    are not included, so an exit closes only this deployment's share.

    Only fills attributed to one of the deployment's own signals are counted. A
    broker-side close that was never persisted (a bracket leg fill no adapter
    path has booked yet, for example) is not in the ledger; callers cap the
    result at the broker position for that reason.

    Fails closed on a stored action other than buy/sell rather than guessing its
    sign.
    """
    normalized_deployment_id = str(deployment_id or "").strip()
    normalized_symbol = str(symbol or "").strip().upper()
    if not normalized_deployment_id or not normalized_symbol:
        raise ValueError("A deployment id and a symbol are required for the ledger quantity")
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(
                LiveSignalModel.action,
                func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0),
            )
            .join(LiveExecutionModel, LiveExecutionModel.signal_id == LiveSignalModel.id)
            .where(LiveSignalModel.deployment_id == normalized_deployment_id)
            .where(func.upper(LiveSignalModel.symbol) == normalized_symbol)
            .group_by(LiveSignalModel.action)
        ).all()
    net = 0.0
    for action, filled in rows:
        normalized_action = str(action or "").strip().lower()
        quantity = float(filled or 0.0)
        if normalized_action == "buy":
            net += quantity
        elif normalized_action == "sell":
            net -= quantity
        else:
            raise ValueError(
                f"Live signal action {action!r} for deployment {normalized_deployment_id} "
                f"({normalized_symbol}) has no known position sign; refusing to size an exit."
            )
    return net


def _unfilled_entry_signal_rows(
    normalized_deployment_id: str, normalized_symbol: str
) -> tuple[list[Any], dict[str, float]]:
    """Entry-signal rows and their filled quantities for one deployment.

    Shared by :func:`list_live_deployment_unfilled_entry_order_refs` and
    :func:`list_live_deployment_pending_entry_orders` (#360/#527): the same
    "unfilled entry" query — entry signals for one deployment/symbol with
    their persisted fill quantities — feeding each caller's own row filter.
    """
    init_db()
    with get_session() as session:
        statement = select(
            LiveSignalModel.id,
            LiveSignalModel.symbol,
            LiveSignalModel.broker_order_id,
            LiveSignalModel.action,
            LiveSignalModel.source,
            LiveSignalModel.metadata_json,
        ).where(LiveSignalModel.deployment_id == normalized_deployment_id)
        if normalized_symbol:
            statement = statement.where(
                func.upper(LiveSignalModel.symbol) == normalized_symbol
            )
        signal_rows = session.exec(statement).all()
        fill_rows = session.exec(
            select(
                LiveExecutionModel.signal_id,
                func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0),
            )
            .join(LiveSignalModel, LiveExecutionModel.signal_id == LiveSignalModel.id)
            .where(LiveSignalModel.deployment_id == normalized_deployment_id)
            .group_by(LiveExecutionModel.signal_id)
        ).all()
    filled_by_signal = {
        str(signal_id): float(filled or 0.0) for signal_id, filled in fill_rows
    }
    return signal_rows, filled_by_signal


def _requested_signal_qty(metadata: Mapping[str, Any]) -> float | None:
    """The quantity an entry signal asked for, or ``None`` when unreadable.

    Same source as the unfilled-exit listing: ``explicit_qty`` wins over the
    sizing stamp's ``qty``. Non-finite and unparseable values are ``None`` —
    callers decide whether that fails open or closed.
    """
    try:
        requested = abs(float(metadata.get("explicit_qty", metadata.get("qty"))))
    except (TypeError, ValueError):
        return None
    return requested if math.isfinite(requested) else None


def _unfilled_entry_row_metadata(
    signal_id: Any,
    symbol: Any,
    source: Any,
    metadata: Any,
    filled_by_signal: Mapping[str, float],
) -> dict[str, Any] | None:
    """Normalized metadata for an unfilled, non-close entry row, else ``None``.

    The shared row filter behind
    :func:`list_live_deployment_unfilled_entry_order_refs` and
    :func:`list_live_deployment_pending_entry_orders`: the symbol must be
    present, the row must not be exit-only or a broker-side close, and its
    outstanding quantity must remain.

    A plain entry counts while its persisted fill quantity is at most
    ``_EXIT_FILL_TOLERANCE`` — a partially filled market/IOC order's
    remainder is dead at the broker and must not look working. A *pending*
    entry (``pending_entry_order_type`` set, #527) is different: a LIMIT can
    partially fill and the unfilled remainder keeps resting at the broker
    (GTC), so it stays listed until the persisted fills reach the requested
    quantity. An unreadable requested quantity fails closed — the row is
    still listed, because it cannot be shown to be done.
    """
    from live_runner.pending_entries import PENDING_ENTRY_ORDER_TYPE_KEY

    if not str(symbol or "").strip():
        return None
    metadata_dict = metadata if isinstance(metadata, dict) else {}
    is_close = (
        is_exit_only_signal_metadata(metadata_dict)
        or str(source or "") == BROKER_CLOSE_SIGNAL_SOURCE
    )
    if is_close:
        return None
    filled_qty = filled_by_signal.get(str(signal_id), 0.0)
    if metadata_dict.get(PENDING_ENTRY_ORDER_TYPE_KEY) is not None:
        requested_qty = _requested_signal_qty(metadata_dict)
        if requested_qty is None or filled_qty < requested_qty - _EXIT_FILL_TOLERANCE:
            return metadata_dict
        return None
    if filled_qty > _EXIT_FILL_TOLERANCE:
        return None
    return metadata_dict


@dataclass(frozen=True)
class LiveUnfilledEntryOrder:
    """One unfilled entry row with the order refs that name it (#562).

    A resting pending entry is one order the ledger can name twice: its signal
    id (the broker's canonical client order id) and the broker order id the
    placement persisted - and the broker lists a working order under both.
    Callers that COUNT orders need the grouping kept; the flat ref set
    :func:`list_live_deployment_unfilled_entry_order_refs` returns is for
    callers that MATCH refs, where a second name for the same order is free.
    """

    signal_id: str
    symbol: str
    refs: tuple[str, ...]


def list_live_deployment_unfilled_entry_orders(
    deployment_id: str, symbol: str | None = None
) -> list[LiveUnfilledEntryOrder]:
    """One :class:`LiveUnfilledEntryOrder` per unfilled entry of a deployment (#562).

    Same row filter as :func:`list_live_deployment_unfilled_entry_order_refs`
    (entry signals whose persisted fill quantity leaves quantity outstanding:
    at most ``_EXIT_FILL_TOLERANCE`` for a plain entry, below the requested
    quantity for a pending entry whose unfilled remainder still rests at the
    broker, #527), kept grouped per entry so a caller counting committed
    exposure charges one order once.
    """
    normalized_deployment_id = str(deployment_id or "").strip()
    if not normalized_deployment_id:
        raise ValueError("A deployment id is required for the unfilled entry refs")
    normalized_symbol = str(symbol or "").strip().upper()
    signal_rows, filled_by_signal = _unfilled_entry_signal_rows(
        normalized_deployment_id, normalized_symbol
    )

    orders: list[LiveUnfilledEntryOrder] = []
    for signal_id, row_symbol, broker_order_id, _action, source, metadata in signal_rows:
        if (
            _unfilled_entry_row_metadata(
                signal_id, row_symbol, source, metadata, filled_by_signal
            )
            is None
        ):
            continue
        normalized_signal_id = str(signal_id)
        refs = [normalized_signal_id]
        if broker_order_id:
            refs.append(str(broker_order_id))
        orders.append(
            LiveUnfilledEntryOrder(
                signal_id=normalized_signal_id,
                symbol=str(row_symbol or "").strip().upper(),
                refs=tuple(refs),
            )
        )
    return orders


def list_live_deployment_unfilled_entry_order_refs(
    deployment_id: str, symbol: str | None = None
) -> set[str]:
    """Order references of this deployment's entries that still have quantity outstanding (#360).

    The flat ref set of :func:`list_live_deployment_unfilled_entry_orders`:
    every broker order id *and* signal id (the broker's client order
    id is the canonical signal id) carried by entry signals whose persisted
    fill quantity leaves quantity outstanding. ``symbol`` narrows
    the refs to one symbol's entries (#382: a strategy exit retires only that
    symbol's still-working entries).

    One order can appear under two refs, so ``len()`` of this set is NOT an
    order count - #562's cap count uses the grouped form for that reason.
    """
    refs: set[str] = set()
    for order in list_live_deployment_unfilled_entry_orders(deployment_id, symbol):
        refs.update(order.refs)
    return refs


@dataclass(frozen=True)
class LivePendingEntryOrder:
    """One persisted, still-unfilled pending (resting) entry order (#527).

    ``metadata`` is the stored signal metadata verbatim — the caller parses
    the ``pending_entry_*`` contract keys itself so a malformed row surfaces
    as data, not a hidden default. ``filled_qty`` is the persisted fill
    quantity: a partially filled pending's filled part is a real position,
    so cap accounting must not treat it as a bare resting order.
    """

    signal_id: str
    broker_order_id: str
    action: str
    symbol: str
    metadata: dict[str, Any]
    filled_qty: float

    @property
    def has_booked_fills(self) -> bool:
        """Whether persisted fills exceed ``_EXIT_FILL_TOLERANCE``.

        A partially filled pending's filled part is a real open position;
        only a fill-less row is a bare resting order the cap can exclude
        when a signal supersedes it.
        """
        return self.filled_qty > _EXIT_FILL_TOLERANCE


def list_live_deployment_pending_entry_orders(
    deployment_id: str, symbol: str | None = None
) -> list[LivePendingEntryOrder]:
    """This deployment's persisted pending entries with quantity outstanding (#527).

    Same "unfilled entry" definition as
    :func:`list_live_deployment_unfilled_entry_order_refs` — entry signals
    (not exit-only, not broker-side closes) whose persisted fills leave the
    requested quantity outstanding (a partially filled LIMIT's remainder
    still rests at the broker) — narrowed to rows whose metadata carries
    ``pending_entry_order_type``. The broker's working-order list, not this
    query, decides whether such an order still rests.
    """
    normalized_deployment_id = str(deployment_id or "").strip()
    if not normalized_deployment_id:
        raise ValueError("A deployment id is required for the pending entry orders")
    from live_runner.pending_entries import PENDING_ENTRY_ORDER_TYPE_KEY

    normalized_symbol = str(symbol or "").strip().upper()
    signal_rows, filled_by_signal = _unfilled_entry_signal_rows(
        normalized_deployment_id, normalized_symbol
    )

    orders: list[LivePendingEntryOrder] = []
    for signal_id, row_symbol, broker_order_id, action, source, metadata in signal_rows:
        metadata_dict = _unfilled_entry_row_metadata(
            signal_id, row_symbol, source, metadata, filled_by_signal
        )
        if metadata_dict is None:
            continue
        if metadata_dict.get(PENDING_ENTRY_ORDER_TYPE_KEY) is None:
            continue
        orders.append(
            LivePendingEntryOrder(
                signal_id=str(signal_id),
                broker_order_id=str(broker_order_id or ""),
                action=str(action or ""),
                symbol=str(row_symbol),
                metadata=metadata_dict,
                filled_qty=filled_by_signal.get(str(signal_id), 0.0),
            )
        )
    return orders


def list_live_deployment_order_refs_by_symbol(
    deployment_id: str,
) -> tuple[dict[str, set[str]], set[str]]:
    """Every cancel ref the deployment ever persisted, grouped by symbol (#422).

    One query for the whole scoped STOPPED sweep: each persisted signal
    contributes its id and its ``broker_order_id`` under its upper-cased
    symbol, exactly the union the per-symbol entry/exit ref queries produced -
    partially and fully filled entries are kept (only the broker's
    working-order list decides what can still be cancelled, so a resting
    remainder must still be named), and exit signals' refs are kept for the
    same reason. ``broker_close`` rows that are not exit signals contribute
    nothing: they are synthetic ledger records of closes that already
    happened, so their ``broker_order_id`` names an already-filled closing
    order, never a working one - and after an account repoint a stale
    numeric id could otherwise collide with a sibling's live order.

    Returns ``(refs_by_symbol, unattributed_refs)``: a row whose symbol is
    blank cannot be grouped, so its refs come back separately. The caller
    MUST surface them (e.g. as ``unknown`` in the cancel outcome) rather
    than drop them - a ref that vanishes here is a still-working order the
    stamp gate never sees.
    """
    normalized_deployment_id = str(deployment_id or "").strip()
    if not normalized_deployment_id:
        raise ValueError("A deployment id is required for the order refs")
    init_db()
    with get_session() as session:
        signal_rows = session.exec(
            select(
                LiveSignalModel.id,
                LiveSignalModel.symbol,
                LiveSignalModel.broker_order_id,
                LiveSignalModel.source,
                LiveSignalModel.metadata_json,
            ).where(LiveSignalModel.deployment_id == normalized_deployment_id)
        ).all()
    refs_by_symbol: dict[str, set[str]] = {}
    unattributed_refs: set[str] = set()
    for signal_id, symbol, broker_order_id, source, metadata in signal_rows:
        normalized_symbol = str(symbol or "").strip().upper()
        metadata_dict = metadata if isinstance(metadata, dict) else {}
        if not is_exit_only_signal_metadata(
            metadata_dict
        ) and str(source or "") == BROKER_CLOSE_SIGNAL_SOURCE:
            continue
        refs = {str(signal_id)}
        if broker_order_id:
            refs.add(str(broker_order_id))
        if not normalized_symbol:
            unattributed_refs.update(refs)
            continue
        refs_by_symbol.setdefault(normalized_symbol, set()).update(refs)
    return refs_by_symbol, unattributed_refs


def list_live_deployment_entry_signal_ids(deployment_id: str) -> set[str]:
    """Every entry signal id the deployment ever persisted (#422).

    The set a hedged position's opening orders can resolve into: exits
    (``exit_only`` metadata) and broker-side closes are excluded with the
    same predicate :func:`list_live_deployment_unfilled_entry_order_refs`
    uses. Filled-and-closed entries are included on purpose - a position the
    ledger thinks is flat can still be open at the broker, and its opener is
    still this deployment's.
    """
    normalized_deployment_id = str(deployment_id or "").strip()
    if not normalized_deployment_id:
        raise ValueError("A deployment id is required for the entry signal ids")
    init_db()
    with get_session() as session:
        signal_rows = session.exec(
            select(
                LiveSignalModel.id,
                LiveSignalModel.source,
                LiveSignalModel.metadata_json,
            ).where(LiveSignalModel.deployment_id == normalized_deployment_id)
        ).all()
    ids: set[str] = set()
    for signal_id, source, metadata in signal_rows:
        metadata_dict = metadata if isinstance(metadata, dict) else {}
        if (
            is_exit_only_signal_metadata(metadata_dict)
            or str(source or "") == BROKER_CLOSE_SIGNAL_SOURCE
        ):
            continue
        ids.add(str(signal_id))
    return ids


def list_live_deployment_open_entry_counts_by_symbol(
    deployment_id: str,
    working_order_ids: Collection[str] | None = None,
    broker_held_symbols: Collection[str] | None = None,
) -> dict[str, int]:
    """Open entry count per symbol for one deployment (#360 maintainer decision).

    An *open entry* is a persisted entry signal — not exit-only and not a
    broker-side close — that still holds quantity: its filled quantity minus
    the reducing fills credited to it, is above ``_EXIT_FILL_TOLERANCE``. A
    reducing fill is credited to the entry it names first —
    ``exit_target_signal_id`` on a targeted exit, ``parent_signal_id`` on a
    broker-side close — and only unattributed reductions (deployment-level
    exits, closes with no recorded parent) are allocated oldest-first. This
    is the same attribution :func:`list_live_deployment_open_position_lots`
    uses, so the lots always sum to this count; FIFO remains the fallback
    for reductions no entry was named for, conservative in the direction
    that matters: a partially closed oldest entry keeps counting until its
    own residual reaches zero.

    An entry with no fills yet counts as one open position **only while the
    broker still lists its order as working** — a DAY entry that expired
    unfilled or an order cancelled after acceptance must not lock the symbol
    forever (#360 review). ``working_order_ids`` is the adapter's
    ``working_order_ids()`` result: broker order ids and client order ids
    (the canonical signal id). An entry matches on either its persisted
    ``broker_order_id`` or its signal id. When ``working_order_ids`` is
    ``None`` the working status cannot be proven, so every unfilled entry
    that carries a broker order id still counts — the fail-closed direction.

    A *filled* order is not working either, so the working list alone cannot
    tell "dead unfilled" from "filled but its fill is not yet booked" (the
    trade-update stream is down, the post-restart reconcile has not run, or
    persistence lags a bar). ``broker_held_symbols`` is the adapter's
    non-zero-position symbol set for the account: a not-working unfilled
    entry that carries a broker order id counts as open while its symbol is
    held — over-counting when another deployment holds the symbol only
    blocks entries, the fail-closed direction. ``broker_held_symbols=None``
    means the position state could not be proven, so such an entry still
    counts — again fail-closed. Entries with neither fills nor any order
    reference never reached the broker and do not count.

    A *resting pending entry* (``pending_entry_order_type`` metadata, #527)
    counts like any other unfilled entry: while it works it is committed
    intent, and the runner subtracts only the working pendings the incoming
    signal's supersede will retire. A filled-but-unbooked pending keeps the
    #360 held-symbol protection — it is no longer working, so no supersede
    can reach it and it must keep counting.

    Returns ``{SYMBOL: open entry count}`` for symbols with at least one
    open entry; flat symbols are absent.
    """
    normalized_deployment_id = str(deployment_id or "").strip()
    if not normalized_deployment_id:
        raise ValueError("A deployment id is required for the open entry counts")
    working = (
        {str(order_id) for order_id in working_order_ids}
        if working_order_ids is not None
        else None
    )
    # Broker position symbols and stored signal symbols spell the same pair
    # differently (Alpaca reports crypto as ``BTCUSD`` while a signal may say
    # ``BTC/USD``): compare on ``crypto_pair_key``, which collapses every
    # crypto spelling and leaves equities (``BRK.B``, ``BF-B``) untouched.
    held_symbols = (
        {crypto_pair_key(symbol) for symbol in broker_held_symbols}
        if broker_held_symbols is not None
        else None
    )
    init_db()
    with get_session() as session:
        signal_rows = session.exec(
            select(
                LiveSignalModel.id,
                LiveSignalModel.symbol,
                LiveSignalModel.timestamp,
                LiveSignalModel.action,
                LiveSignalModel.broker_order_id,
                LiveSignalModel.source,
                LiveSignalModel.metadata_json,
            ).where(LiveSignalModel.deployment_id == normalized_deployment_id)
        ).all()
        fill_rows = session.exec(
            select(
                LiveExecutionModel.signal_id,
                func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0),
            )
            .join(LiveSignalModel, LiveExecutionModel.signal_id == LiveSignalModel.id)
            .where(LiveSignalModel.deployment_id == normalized_deployment_id)
            .group_by(LiveExecutionModel.signal_id)
        ).all()
    filled_by_signal = {str(signal_id): float(filled or 0.0) for signal_id, filled in fill_rows}

    by_symbol: dict[str, list[tuple[Any, ...]]] = {}
    for row in signal_rows:
        normalized_symbol = str(row[1] or "").strip().upper()
        if not normalized_symbol:
            continue
        by_symbol.setdefault(normalized_symbol, []).append(row)

    counts: dict[str, int] = {}
    for symbol, rows in by_symbol.items():
        open_count = 0
        for entry in _position_lot_entries(rows, filled_by_signal):
            entry_qty = max(0.0, entry["filled_qty"])
            if entry_qty <= _EXIT_FILL_TOLERANCE:
                if working is None:
                    still_open = bool(entry["broker_order_id"])
                else:
                    still_open = (
                        entry["broker_order_id"] in working
                        or entry["signal_id"] in working
                    )
                    if not still_open and entry["broker_order_id"]:
                        # Not working: a filled-but-unbooked entry looks the
                        # same as a dead unfilled one. The broker's non-zero
                        # position is the proof it is still open; an
                        # unreadable position set fails closed.
                        still_open = (
                            held_symbols is None
                            or crypto_pair_key(symbol) in held_symbols
                        )
                if still_open:
                    open_count += 1
                continue
            if entry["residual_qty"] > _EXIT_FILL_TOLERANCE:
                open_count += 1
        if open_count:
            counts[symbol] = open_count
    return counts


def _reduction_target_signal_id(metadata: Mapping[str, Any]) -> str:
    """The entry signal a reducing fill names, or ``""`` when it names none.

    A targeted per-lot exit carries ``exit_target_signal_id`` (#382); a
    broker-side close carries ``parent_signal_id`` — the entry whose position
    the broker closed (#144). Both are exact attributions: on a hedging book
    each lot is its own position and broker-side closes happen in any order,
    so FIFO would mis-size every later per-lot exit.
    """
    for key in ("exit_target_signal_id", BROKER_CLOSE_PARENT_SIGNAL_KEY):
        target = str(metadata.get(key) or "").strip()
        if target:
            return target
    return ""


def _position_lot_entries(
    signal_rows: Iterable[tuple[Any, ...]],
    filled_by_signal: dict[str, float],
) -> list[dict[str, Any]]:
    """FIFO-ordered entry lots with per-lot residual quantities.

    Every row is either an entry or a reducing fill. A reducing fill is
    credited to the entry it names (``exit_target_signal_id`` for a targeted
    exit, ``parent_signal_id`` for a broker-side close) before anything else;
    only unattributed reductions — deployment-level exits and closes no
    parent was recorded for — are consumed oldest-first across the entries'
    residuals. Each returned entry carries ``residual_qty``: its filled
    quantity minus its attributed reductions minus its share of the
    unattributed pool, floored at zero. Entries are sorted oldest-first.
    """
    unattributed_reducing_qty = 0.0
    attributed_reducing_qty: dict[str, float] = {}
    entries: list[dict[str, Any]] = []
    for signal_id, sig_symbol, timestamp, action, broker_order_id, source, metadata in signal_rows:
        metadata_dict = metadata if isinstance(metadata, dict) else {}
        is_close = (
            is_exit_only_signal_metadata(metadata_dict)
            or str(source or "") == BROKER_CLOSE_SIGNAL_SOURCE
        )
        if is_close:
            qty = max(0.0, filled_by_signal.get(str(signal_id), 0.0))
            target = _reduction_target_signal_id(metadata_dict)
            if target:
                attributed_reducing_qty[target] = (
                    attributed_reducing_qty.get(target, 0.0) + qty
                )
            else:
                unattributed_reducing_qty += qty
        else:
            entries.append(
                {
                    "signal_id": str(signal_id),
                    "symbol": str(sig_symbol or "").strip().upper(),
                    "timestamp": timestamp,
                    "action": str(action or "").strip().lower(),
                    "broker_order_id": str(broker_order_id or ""),
                    "filled_qty": max(0.0, filled_by_signal.get(str(signal_id), 0.0)),
                }
            )
    entries.sort(
        key=lambda item: (
            item["timestamp"] is None,
            item["timestamp"] or datetime.min.replace(tzinfo=timezone.utc),
            item["signal_id"],
        )
    )
    remaining_reduction = unattributed_reducing_qty
    for entry in entries:
        entry_qty = entry["filled_qty"]
        # The named lot's own closes come off first; an attribution that
        # overshoots its entry (a ledger inconsistency) floors at zero rather
        # than lending its excess to a sibling lot.
        residual = max(
            0.0,
            entry_qty - attributed_reducing_qty.get(entry["signal_id"], 0.0),
        )
        closed = min(residual, remaining_reduction)
        remaining_reduction -= closed
        entry["residual_qty"] = residual - closed
    return entries


def list_live_deployment_open_position_lots(
    deployment_id: str,
    symbol: str,
) -> list[dict[str, Any]]:
    """The deployment's open position lots for ``symbol`` (#382).

    One lot is one persisted *entry* signal whose residual filled quantity —
    its fills minus the reducing fills credited to it — is still above
    ``_EXIT_FILL_TOLERANCE``. A reducing fill is credited to the entry it
    names first (``exit_target_signal_id`` on a targeted exit,
    ``parent_signal_id`` on a broker-side close); only unattributed
    reductions are allocated oldest-first. That is the same attribution
    :func:`list_live_deployment_open_entry_counts_by_symbol` uses, so the
    lots returned here always sum to the count that function reports for
    the symbol.

    Only *filled* residuals are returned: an unfilled entry is a working
    order, not a position, and there is nothing for an exit to close. Each
    row carries ``signal_id`` (the entry's stable identity — also the broker
    client order id), ``symbol``, ``action`` (``buy``/``sell``, the side the
    lot opens), ``qty`` (the residual quantity, always positive) and
    ``timestamp``. Flat symbols return an empty list.
    """
    normalized_deployment_id = str(deployment_id or "").strip()
    normalized_symbol = str(symbol or "").strip().upper()
    if not normalized_deployment_id or not normalized_symbol:
        raise ValueError("A deployment id and a symbol are required for position lots")
    init_db()
    with get_session() as session:
        signal_rows = session.exec(
            select(
                LiveSignalModel.id,
                LiveSignalModel.symbol,
                LiveSignalModel.timestamp,
                LiveSignalModel.action,
                LiveSignalModel.broker_order_id,
                LiveSignalModel.source,
                LiveSignalModel.metadata_json,
            ).where(LiveSignalModel.deployment_id == normalized_deployment_id)
            .where(func.upper(LiveSignalModel.symbol) == normalized_symbol)
        ).all()
        fill_rows = session.exec(
            select(
                LiveExecutionModel.signal_id,
                func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0),
            )
            .join(LiveSignalModel, LiveExecutionModel.signal_id == LiveSignalModel.id)
            .where(LiveSignalModel.deployment_id == normalized_deployment_id)
            .where(func.upper(LiveSignalModel.symbol) == normalized_symbol)
            .group_by(LiveExecutionModel.signal_id)
        ).all()
    filled_by_signal = {str(signal_id): float(filled or 0.0) for signal_id, filled in fill_rows}

    entries = _position_lot_entries(signal_rows, filled_by_signal)
    lots: list[dict[str, Any]] = []
    for entry in entries:
        residual = entry["residual_qty"]
        if residual > _EXIT_FILL_TOLERANCE:
            lots.append(
                {
                    "signal_id": entry["signal_id"],
                    "symbol": entry["symbol"],
                    "action": entry["action"],
                    "qty": residual,
                    "timestamp": entry["timestamp"],
                    "broker_order_id": entry["broker_order_id"],
                }
            )
    return lots


def list_live_account_open_position_lots(account_id: str) -> list[dict[str, Any]]:
    """Open position lots across every deployment on one account.

    Same residual attribution as :func:`list_live_deployment_open_position_lots`,
    grouped per ``(deployment_id, symbol)`` because each deployment keeps its own
    ledger even when deployments share a netted broker symbol. The cTrader
    broker-close scan uses the oldest lot timestamp as its floor: a close can
    only belong to a position the ledger still holds, so flat history must not
    widen the scan.
    """
    normalized_account_id = str(account_id or "").strip()
    if not normalized_account_id:
        raise ValueError("An account id is required for open position lots")
    init_db()
    with get_session() as session:
        signal_rows = session.exec(
            select(
                LiveSignalModel.deployment_id,
                LiveSignalModel.id,
                LiveSignalModel.symbol,
                LiveSignalModel.timestamp,
                LiveSignalModel.action,
                LiveSignalModel.broker_order_id,
                LiveSignalModel.source,
                LiveSignalModel.metadata_json,
            )
            .join(
                LiveDeploymentModel,
                LiveSignalModel.deployment_id == LiveDeploymentModel.id,
            )
            .where(LiveDeploymentModel.account_id == normalized_account_id)
        ).all()
        fill_rows = session.exec(
            select(
                LiveExecutionModel.signal_id,
                func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0),
            )
            .join(LiveSignalModel, LiveExecutionModel.signal_id == LiveSignalModel.id)
            .join(
                LiveDeploymentModel,
                LiveSignalModel.deployment_id == LiveDeploymentModel.id,
            )
            .where(LiveDeploymentModel.account_id == normalized_account_id)
            .group_by(LiveExecutionModel.signal_id)
        ).all()
    filled_by_signal = {str(signal_id): float(filled or 0.0) for signal_id, filled in fill_rows}

    rows_by_lot_key: dict[tuple[str, str], list[tuple[Any, ...]]] = {}
    for (
        deployment_id,
        signal_id,
        symbol,
        timestamp,
        action,
        broker_order_id,
        source,
        metadata,
    ) in signal_rows:
        normalized_symbol = str(symbol or "").strip().upper()
        if not normalized_symbol:
            continue
        rows_by_lot_key.setdefault((str(deployment_id), normalized_symbol), []).append(
            (signal_id, normalized_symbol, timestamp, action, broker_order_id, source, metadata)
        )

    lots: list[dict[str, Any]] = []
    for (deployment_id, symbol), rows in rows_by_lot_key.items():
        for entry in _position_lot_entries(rows, filled_by_signal):
            residual = entry["residual_qty"]
            if residual > _EXIT_FILL_TOLERANCE:
                lots.append(
                    {
                        "deployment_id": deployment_id,
                        "symbol": symbol,
                        "signal_id": entry["signal_id"],
                        "action": entry["action"],
                        "qty": residual,
                        "timestamp": entry["timestamp"],
                        "broker_order_id": entry["broker_order_id"],
                    }
                )
    lots.sort(
        key=lambda item: (
            item["timestamp"] is None,
            item["timestamp"] or datetime.min.replace(tzinfo=timezone.utc),
            item["signal_id"],
        )
    )
    return lots


def get_account_net_filled_qty_by_deployment(account_id: str, symbol: str) -> dict[str, float]:
    """Every deployment's signed net filled quantity for ``symbol`` on one account.

    The ledger of each deployment whose ``account_id`` is ``account_id``, whatever
    its status (a stopped deployment's holdings are still at the broker), as in
    :func:`get_live_deployment_net_filled_qty`. Deployments without fills for the
    symbol are absent. An exit compares the sum with the broker position before
    trusting any one deployment's share of it (#121).

    Fails closed on a stored action other than buy/sell.
    """
    normalized_account_id = str(account_id or "").strip()
    normalized_symbol = str(symbol or "").strip().upper()
    if not normalized_account_id or not normalized_symbol:
        raise ValueError("An account id and a symbol are required for the account ledger")
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(
                LiveSignalModel.deployment_id,
                LiveSignalModel.action,
                func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0),
            )
            .join(LiveExecutionModel, LiveExecutionModel.signal_id == LiveSignalModel.id)
            .join(LiveDeploymentModel, LiveDeploymentModel.id == LiveSignalModel.deployment_id)
            .where(LiveDeploymentModel.account_id == normalized_account_id)
            .where(func.upper(LiveSignalModel.symbol) == normalized_symbol)
            .group_by(LiveSignalModel.deployment_id, LiveSignalModel.action)
        ).all()
    ledgers: dict[str, float] = {}
    for deployment_id, action, filled in rows:
        normalized_action = str(action or "").strip().lower()
        quantity = float(filled or 0.0)
        if normalized_action == "buy":
            signed = quantity
        elif normalized_action == "sell":
            signed = -quantity
        else:
            raise ValueError(
                f"Live signal action {action!r} for deployment {deployment_id} "
                f"({normalized_symbol}) has no known position sign; refusing to size an exit."
            )
        key = str(deployment_id)
        ledgers[key] = ledgers.get(key, 0.0) + signed
    return ledgers


def list_live_account_filled_symbols(account_id: str) -> list[str]:
    """Symbols with at least one persisted fill on one account.

    Reconciliation compares every symbol the ledger can hold a position in, not
    only symbols that still have an unfilled order (#303).
    """
    normalized_account_id = str(account_id or "").strip()
    if not normalized_account_id:
        raise ValueError("An account id is required for the filled-symbol ledger")
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(func.distinct(func.upper(LiveSignalModel.symbol)))
            .join(LiveExecutionModel, LiveExecutionModel.signal_id == LiveSignalModel.id)
            .join(LiveDeploymentModel, LiveDeploymentModel.id == LiveSignalModel.deployment_id)
            .where(LiveDeploymentModel.account_id == normalized_account_id)
        ).all()
    return sorted({str(symbol).strip().upper() for symbol in rows if str(symbol or "").strip()})


def list_live_account_order_expectations(account_id: str) -> list[dict[str, Any]]:
    """Persisted signals on one account with their broker id and fill total.

    Reconciliation uses these rows to know which broker orders the ledger still
    expects to be working and which client order ids name a signal (#303). The
    requested quantity is read from signal metadata by the caller; this function
    only returns the persisted facts.
    """
    normalized_account_id = str(account_id or "").strip()
    if not normalized_account_id:
        raise ValueError("An account id is required for order expectations")
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(
                LiveSignalModel.id,
                LiveSignalModel.deployment_id,
                LiveSignalModel.symbol,
                LiveSignalModel.action,
                LiveSignalModel.broker_order_id,
                LiveSignalModel.metadata_json,
                LiveSignalModel.timestamp,
                func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0),
            )
            .join(LiveDeploymentModel, LiveDeploymentModel.id == LiveSignalModel.deployment_id)
            .outerjoin(LiveExecutionModel, LiveExecutionModel.signal_id == LiveSignalModel.id)
            .where(LiveDeploymentModel.account_id == normalized_account_id)
            .group_by(
                LiveSignalModel.id,
                LiveSignalModel.deployment_id,
                LiveSignalModel.symbol,
                LiveSignalModel.action,
                LiveSignalModel.broker_order_id,
                LiveSignalModel.metadata_json,
                LiveSignalModel.timestamp,
            )
        ).all()
    return [
        {
            "signal_id": str(signal_id),
            "deployment_id": str(deployment_id),
            "symbol": str(symbol or "").strip().upper(),
            "action": str(action or "").strip().lower(),
            "broker_order_id": str(broker_order_id or "").strip(),
            # A stored non-object metadata value must not raise here: the
            # reconciliation loop treats a comparison failure as an
            # unreadable pass, and an unreadable *requested qty* already
            # fails closed (the order stays expected). Normalise instead.
            "metadata": dict(metadata_json) if isinstance(metadata_json, dict) else {},
            "timestamp": timestamp,
            "filled_qty": float(filled_qty or 0.0),
        }
        for (
            signal_id,
            deployment_id,
            symbol,
            action,
            broker_order_id,
            metadata_json,
            timestamp,
            filled_qty,
        ) in rows
    ]


#: A filled quantity this close to the requested one counts as fully filled.
_EXIT_FILL_TOLERANCE = 1e-9


def list_live_deployment_unfilled_exit_orders(
    deployment_id: str, symbol: str
) -> list[dict[str, Any]]:
    """This deployment's exit orders for ``symbol`` not known to be fully filled.

    An exit order is a persisted signal whose metadata carries
    ``risk_sizing_mode == "exit_only"``. It is listed unless its persisted fills
    reach the quantity it asked for; one without a readable requested quantity
    is listed too, because it cannot be shown to be done. Whether a listed order
    is still *working* is the broker's to say - a cancelled or rejected one is
    listed here as well (#121).

    Each row: ``signal_id``, ``deployment_id``, ``broker_order_id`` (may be
    empty), ``requested_qty`` (``None`` when unreadable), ``filled_qty`` and
    ``action`` (``buy``/``sell``, the side the order closes).
    """
    normalized_deployment_id = str(deployment_id or "").strip()
    normalized_symbol = str(symbol or "").strip().upper()
    if not normalized_deployment_id or not normalized_symbol:
        raise ValueError("A deployment id and a symbol are required for pending exits")
    return _list_unfilled_exit_orders(
        normalized_symbol, deployment_id=normalized_deployment_id
    )


def list_account_unfilled_exit_orders(
    account_id: str, symbol: str, *, exclude_deployment_id: str | None = None
) -> list[dict[str, Any]]:
    """Exit orders for ``symbol`` of every deployment on one account not known to be filled.

    Same rows and meaning as :func:`list_live_deployment_unfilled_exit_orders`,
    across all deployments whose ``account_id`` is ``account_id`` (whatever their
    status), optionally leaving out one deployment. Deployments on one account
    share a netted broker position, so an exit of one is in flight for all of
    them (#121).
    """
    normalized_account_id = str(account_id or "").strip()
    normalized_symbol = str(symbol or "").strip().upper()
    if not normalized_account_id or not normalized_symbol:
        raise ValueError("An account id and a symbol are required for pending exits")
    return _list_unfilled_exit_orders(
        normalized_symbol,
        account_id=normalized_account_id,
        exclude_deployment_id=str(exclude_deployment_id or "").strip() or None,
    )


def _list_unfilled_exit_orders(
    normalized_symbol: str,
    *,
    deployment_id: str | None = None,
    account_id: str | None = None,
    exclude_deployment_id: str | None = None,
) -> list[dict[str, Any]]:
    # Lazy: keeps shared/ free of an import-time dependency on live_runner.
    from live_runner.base_adapter import EXIT_ONLY_RISK_SIZING_MODE

    init_db()
    with get_session() as session:
        # Two queries rather than one grouped join: grouping by a JSON column is
        # not portable across database dialects.
        signal_query = (
            select(
                LiveSignalModel.id,
                LiveSignalModel.deployment_id,
                LiveSignalModel.broker_order_id,
                LiveSignalModel.metadata_json,
                LiveSignalModel.action,
            )
            .where(func.upper(LiveSignalModel.symbol) == normalized_symbol)
        )
        fill_query = (
            select(
                LiveExecutionModel.signal_id,
                func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0),
            )
            .join(LiveSignalModel, LiveExecutionModel.signal_id == LiveSignalModel.id)
            .where(func.upper(LiveSignalModel.symbol) == normalized_symbol)
            .group_by(LiveExecutionModel.signal_id)
        )
        if deployment_id is not None:
            signal_query = signal_query.where(LiveSignalModel.deployment_id == deployment_id)
            fill_query = fill_query.where(LiveSignalModel.deployment_id == deployment_id)
        if account_id is not None:
            signal_query = signal_query.join(
                LiveDeploymentModel, LiveDeploymentModel.id == LiveSignalModel.deployment_id
            ).where(LiveDeploymentModel.account_id == account_id)
            fill_query = fill_query.join(
                LiveDeploymentModel, LiveDeploymentModel.id == LiveSignalModel.deployment_id
            ).where(LiveDeploymentModel.account_id == account_id)
        if exclude_deployment_id is not None:
            signal_query = signal_query.where(
                LiveSignalModel.deployment_id != exclude_deployment_id
            )
            fill_query = fill_query.where(LiveSignalModel.deployment_id != exclude_deployment_id)
        signals = session.exec(signal_query).all()
        fills = dict(session.exec(fill_query).all())
    pending: list[dict[str, Any]] = []
    for signal_id, signal_deployment_id, broker_order_id, metadata, action in signals:
        metadata = metadata if isinstance(metadata, dict) else {}
        if str(metadata.get("risk_sizing_mode") or "") != EXIT_ONLY_RISK_SIZING_MODE:
            continue
        filled_qty = float(fills.get(signal_id) or 0.0)
        requested_qty: float | None
        try:
            requested_qty = abs(float(metadata.get("explicit_qty", metadata.get("qty"))))
        except (TypeError, ValueError):
            requested_qty = None
        if requested_qty is not None and not math.isfinite(requested_qty):
            requested_qty = None
        if requested_qty is not None and filled_qty >= requested_qty - _EXIT_FILL_TOLERANCE:
            continue
        pending.append(
            {
                "signal_id": str(signal_id),
                "deployment_id": str(signal_deployment_id),
                "broker_order_id": str(broker_order_id or ""),
                "requested_qty": requested_qty,
                "filled_qty": filled_qty,
                "action": str(action or "").strip().lower(),
                # ``exit_target_signal_id`` (#382) lets the in-flight guard
                # tell a per-lot exit of one position from a close of another.
                "metadata": metadata,
            }
        )
    return pending


def _exit_reprotection_qualifying_statement(
    account_id: str,
    *,
    symbol: str | None = None,
    exclude_signal_id: str | None = None,
):
    """SELECT of qualifying ``exit_reprotection`` marker rows (shared filters).

    A row qualifies when it is an exit-only, exit-intent signal of the account
    whose metadata carries an ``exit_reprotection`` object - the same rules the
    Python post-filter applies, expressed in SQL so per-symbol newest-row
    selection and superseded-marker clearing cannot be starved by a page of
    newer markers on one symbol (#350 review).
    """
    # Lazy: keeps shared/ free of an import-time dependency on live_runner.
    from live_runner.base_adapter import (
        EXIT_ONLY_RISK_SIZING_MODE,
        EXIT_REPROTECTION_METADATA_KEY,
    )
    from live_runner.exit_signals import SIGNAL_INTENT_EXIT, SIGNAL_INTENT_KEY

    marker_path = f"$.{EXIT_REPROTECTION_METADATA_KEY}"
    statement = (
        select(LiveSignalModel)
        .join(
            LiveDeploymentModel,
            LiveDeploymentModel.id == LiveSignalModel.deployment_id,
        )
        .where(LiveDeploymentModel.account_id == account_id)
        .where(
            func.json_extract(
                LiveSignalModel.metadata_json, marker_path
            ).is_not(None)
        )
        .where(
            func.json_type(LiveSignalModel.metadata_json, marker_path) == "object"
        )
        .where(
            func.json_extract(
                LiveSignalModel.metadata_json, "$.risk_sizing_mode"
            )
            == EXIT_ONLY_RISK_SIZING_MODE
        )
        .where(
            func.json_extract(
                LiveSignalModel.metadata_json, f"$.{SIGNAL_INTENT_KEY}"
            )
            == SIGNAL_INTENT_EXIT
        )
    )
    if symbol is not None:
        statement = statement.where(
            func.upper(func.trim(LiveSignalModel.symbol)) == symbol.strip().upper()
        )
    if exclude_signal_id is not None:
        statement = statement.where(LiveSignalModel.id != exclude_signal_id)
    return statement


def list_pending_exit_reprotections(
    account_id: str, *, limit: int | None = None
) -> list[dict[str, Any]]:
    """Newest ``exit_reprotection`` marker per symbol for an account.

    The marker is written by the Alpaca adapter when an exit had to release
    bracket protection before submitting (#145): if the process died between
    the release and the re-place, the remainder may be unprotected and the
    marker records the levels to restore. Only signals that are themselves
    exit-only qualify - a forged marker on an entry signal is inert.

    Selection is newest-per-symbol in SQL (``ROW_NUMBER`` over
    ``timestamp DESC, id DESC``), not a global page: a symbol with many
    partial exits can no longer push every other symbol's crash-recovery
    marker off the result (#350 review). Each row carries ``signal_id``,
    ``symbol``, ``deployment_id``, ``timestamp``, ``broker_order_id`` and
    ``marker`` (the recorded dict), newest first.
    """
    normalized_account_id = str(account_id or "").strip()
    if not normalized_account_id:
        return []
    # Lazy: keeps shared/ free of an import-time dependency on live_runner.
    from live_runner.base_adapter import EXIT_REPROTECTION_METADATA_KEY

    init_db()
    qualifying = _exit_reprotection_qualifying_statement(normalized_account_id).subquery()
    ranked = (
        select(
            qualifying.c.id.label("row_id"),
            func.row_number()
            .over(
                partition_by=func.upper(func.trim(qualifying.c.symbol)),
                order_by=[
                    qualifying.c.timestamp.desc(),
                    qualifying.c.id.desc(),
                ],
            )
            .label("symbol_rank"),
        )
        .select_from(qualifying)
        .subquery()
    )
    statement = (
        select(LiveSignalModel)
        .where(
            LiveSignalModel.id.in_(
                select(ranked.c.row_id).where(ranked.c.symbol_rank == 1)
            )
        )
        .order_by(LiveSignalModel.timestamp.desc(), LiveSignalModel.id.desc())
    )
    with get_session() as session:
        rows = session.exec(statement).all()
    pending: list[dict[str, Any]] = []
    for row in rows:
        metadata = dict(row.metadata_json or {})
        recorded = metadata.get(EXIT_REPROTECTION_METADATA_KEY)
        if not isinstance(recorded, dict):
            continue
        pending.append(
            {
                "signal_id": str(row.id),
                "symbol": str(row.symbol or "").strip().upper(),
                "deployment_id": str(row.deployment_id),
                "timestamp": row.timestamp,
                "broker_order_id": str(row.broker_order_id or ""),
                "marker": dict(recorded),
            }
        )
    if limit is not None:
        pending = pending[: max(int(limit), 1)]
    return pending


def clear_superseded_exit_reprotection_markers(
    account_id: str, symbol: str, *, keep_signal_id: str
) -> int:
    """Clear ``exit_reprotection`` markers on a symbol's older exit rows.

    ``list_pending_exit_reprotections`` replays only the newest marker per
    symbol, so markers an older exit left behind are never replayed; once the
    newest marker for the symbol is resolved they are spent weight that would
    otherwise linger forever (#350 review). Returns the number cleared.
    """
    normalized_account_id = str(account_id or "").strip()
    normalized_symbol = str(symbol or "").strip().upper()
    normalized_keep = str(keep_signal_id or "").strip()
    if not normalized_account_id or not normalized_symbol or not normalized_keep:
        return 0
    init_db()
    # Lazy: keeps shared/ free of an import-time dependency on live_runner.
    from live_runner.base_adapter import EXIT_REPROTECTION_METADATA_KEY

    statement = _exit_reprotection_qualifying_statement(
        normalized_account_id,
        symbol=normalized_symbol,
        exclude_signal_id=normalized_keep,
    )
    with get_session() as session:
        rows = session.exec(statement).all()
        signal_ids = [str(row.id) for row in rows]
    cleared = 0
    for signal_id in signal_ids:
        if clear_live_signal_metadata_key(signal_id, EXIT_REPROTECTION_METADATA_KEY):
            cleared += 1
    return cleared


def earliest_live_signal_timestamp(
    account_id: str, symbols: set[str] | list[str] | tuple[str, ...]
) -> datetime | None:
    """Earliest signal timestamp for ``symbols`` on ``account_id``.

    Used as the ``after`` lower bound for ``status=all`` order scans: every
    order the scan could still need was submitted at or after the first
    signal that could have produced it, so history older than that cannot
    hold a relevant order (#350 review). ``None`` when the account has no
    signals for those symbols (the caller then scans unbounded, still under
    the page cap).
    """
    normalized_account_id = str(account_id or "").strip()
    normalized_symbols = {
        str(symbol or "").strip().upper() for symbol in (symbols or ())
    }
    normalized_symbols.discard("")
    if not normalized_account_id or not normalized_symbols:
        return None
    init_db()
    statement = (
        select(func.min(LiveSignalModel.timestamp))
        .join(
            LiveDeploymentModel,
            LiveDeploymentModel.id == LiveSignalModel.deployment_id,
        )
        .where(LiveDeploymentModel.account_id == normalized_account_id)
        .where(
            func.upper(func.trim(LiveSignalModel.symbol)).in_(normalized_symbols)
        )
    )
    with get_session() as session:
        earliest = session.exec(statement).one()
    if earliest is not None and earliest.tzinfo is None:
        earliest = earliest.replace(tzinfo=timezone.utc)
    return earliest


def _open_lot_earliest_entry_for_deployment(
    session: Any,
    deployment_id: str,
    normalized_symbols: set[str],
) -> datetime | None:
    """Earliest open-lot entry timestamp for one deployment's ``symbols``.

    Same lot attribution as :func:`list_live_deployment_open_position_lots`;
    see :func:`earliest_live_open_lot_entry_timestamp` for the contract.
    """
    signal_rows = session.exec(
        select(
            LiveSignalModel.id,
            LiveSignalModel.symbol,
            LiveSignalModel.timestamp,
            LiveSignalModel.action,
            LiveSignalModel.broker_order_id,
            LiveSignalModel.source,
            LiveSignalModel.metadata_json,
        )
        .where(LiveSignalModel.deployment_id == deployment_id)
        .where(
            func.upper(func.trim(LiveSignalModel.symbol)).in_(normalized_symbols)
        )
    ).all()
    if not signal_rows:
        return None
    fill_rows = session.exec(
        select(
            LiveExecutionModel.signal_id,
            func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0),
        )
        .join(
            LiveSignalModel,
            LiveExecutionModel.signal_id == LiveSignalModel.id,
        )
        .where(LiveSignalModel.deployment_id == deployment_id)
        .where(
            func.upper(func.trim(LiveSignalModel.symbol)).in_(normalized_symbols)
        )
        .group_by(LiveExecutionModel.signal_id)
    ).all()
    filled_by_signal = {
        str(signal_id): float(filled or 0.0)
        for signal_id, filled in fill_rows
    }
    by_symbol: dict[str, list[tuple[Any, ...]]] = {}
    for row in signal_rows:
        symbol_key = str(row[1] or "").strip().upper()
        if symbol_key in normalized_symbols:
            by_symbol.setdefault(symbol_key, []).append(row)
    earliest: datetime | None = None
    for symbol_rows in by_symbol.values():
        for entry in _position_lot_entries(symbol_rows, filled_by_signal):
            if entry["residual_qty"] <= _EXIT_FILL_TOLERANCE:
                continue
            timestamp = entry["timestamp"]
            if timestamp is None:
                continue
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
            if earliest is None or timestamp < earliest:
                earliest = timestamp
    return earliest


def earliest_live_open_lot_entry_timestamp(
    account_id: str, symbols: set[str] | list[str] | tuple[str, ...]
) -> datetime | None:
    """Earliest entry timestamp among the account's still-open position lots.

    The ``after`` bound for ``status=all`` held-leg scans (#350 review): a
    held bracket leg can only belong to an entry whose residual filled
    quantity is still open, so history older than the oldest such entry
    cannot hold a relevant order - and unlike
    :func:`earliest_live_signal_timestamp` the bound ADVANCES as rounds
    close. Uses the same lot attribution as
    :func:`list_live_deployment_open_position_lots`, so the bound can never
    exclude a lot that function would still report open. ``None`` when no
    deployment on the account holds an open lot for ``symbols`` (the caller
    falls back to the all-signals bound, the fail-closed direction).
    """
    normalized_account_id = str(account_id or "").strip()
    normalized_symbols = {
        str(symbol or "").strip().upper() for symbol in (symbols or ())
    }
    normalized_symbols.discard("")
    if not normalized_account_id or not normalized_symbols:
        return None
    init_db()
    earliest: datetime | None = None
    with get_session() as session:
        deployment_ids = [
            str(row)
            for row in session.exec(
                select(LiveDeploymentModel.id).where(
                    LiveDeploymentModel.account_id == normalized_account_id
                )
            ).all()
        ]
        for deployment_id in deployment_ids:
            candidate = _open_lot_earliest_entry_for_deployment(
                session, deployment_id, normalized_symbols
            )
            if candidate is not None and (earliest is None or candidate < earliest):
                earliest = candidate
    return earliest


def clear_live_signal_metadata_key(signal_id: str, key: str) -> bool:
    """Remove one key from a signal's persisted metadata (best-effort cleanup)."""
    normalized_signal_id = str(signal_id or "").strip()
    normalized_key = str(key or "").strip()
    if not normalized_signal_id or not normalized_key:
        return False
    init_db()
    with get_session() as session:
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        record = session.get(LiveSignalModel, normalized_signal_id)
        if record is None:
            return False
        metadata = dict(record.metadata_json or {})
        if normalized_key not in metadata:
            return True
        del metadata[normalized_key]
        record.metadata_json = metadata
        session.add(record)
        session.commit()
    return True


def set_live_signal_broker_order_id(
    signal_id: str,
    broker_order_id: str,
    *,
    submitted_at: datetime | None = None,
    acknowledged_at: datetime | None = None,
) -> bool:
    """Persist the broker order id on a signal right after submission (crash recovery).

    ``submitted_at``/``acknowledged_at`` are the #134 order-timing stamps: the
    adapters capture them around the broker submit call and pass them here so
    the signal row records when the request left and when the broker answered,
    in the same write that records the order id. ``None`` leaves the stored
    value alone, so a recovery re-persist never erases a known time.
    """
    normalized_signal_id = str(signal_id or "").strip()
    normalized_order_id = str(broker_order_id or "").strip()
    if not normalized_signal_id or not normalized_order_id:
        return False
    submitted_utc = _lift_optional_datetime(submitted_at) if submitted_at is not None else None
    ack_utc = _lift_optional_datetime(acknowledged_at) if acknowledged_at is not None else None
    init_db()
    with get_session() as session:
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        record = session.get(LiveSignalModel, normalized_signal_id)
        if record is None:
            return False
        existing_order_id = str(record.broker_order_id or "").strip()
        if existing_order_id and existing_order_id != normalized_order_id:
            return False
        if existing_order_id == normalized_order_id and submitted_utc is None and ack_utc is None:
            return True
        record.broker_order_id = normalized_order_id
        metadata = dict(record.metadata_json or {})
        metadata["broker_order_id"] = normalized_order_id
        if submitted_utc is not None:
            record.order_submitted_at = submitted_utc
            metadata["order_submitted_at"] = submitted_utc.isoformat()
        if ack_utc is not None:
            record.broker_ack_at = ack_utc
            metadata["broker_ack_at"] = ack_utc.isoformat()
        record.metadata_json = metadata
        session.add(record)
        session.commit()
    return True


def get_live_signal_broker_order_id(signal_id: str) -> str | None:
    """Return the persisted broker order id for a signal, if any (crash recovery)."""
    normalized_signal_id = str(signal_id or "").strip()
    if not normalized_signal_id:
        return None
    init_db()
    with get_session() as session:
        record = session.get(LiveSignalModel, normalized_signal_id)
        if record is None:
            return None
        broker_order_id = str(record.broker_order_id or "").strip()
    return broker_order_id or None


def get_live_signal_metadata(signal_id: str) -> dict[str, Any] | None:
    normalized_signal_id = str(signal_id or "").strip()
    if not normalized_signal_id:
        return None
    init_db()
    with get_session() as session:
        record = session.get(LiveSignalModel, normalized_signal_id)
        if record is None:
            return None
        metadata = dict(record.metadata_json or {})
    return metadata


#: Page size for the newest-first scan in
#: :func:`find_latest_filled_live_entry_signals`. The entry signal of an open
#: position is normally the newest or second-newest filled signal of its symbol.
_ENTRY_SIGNAL_SCAN_PAGE_SIZE = 25


def is_exit_only_signal_metadata(metadata: Mapping[str, Any]) -> bool:
    """Whether signal metadata marks a ledger-reducing (exit-only) signal.

    This is THE exit predicate: ``_position_lot_entries`` and the open-entry
    counts treat exactly these signals as closes, so any other consumer that
    needs "would the ledger count this fill as reducing" - the cTrader
    close-fill attribution and the close-attribution repair script - must use
    this same test or the two sides can disagree about which side of the
    ledger a fill lands on.
    """
    # Lazy: keeps shared/ free of an import-time dependency on live_runner.
    from live_runner.base_adapter import EXIT_ONLY_RISK_SIZING_MODE

    exit_only = metadata.get("exit_only")
    if isinstance(exit_only, str):
        # JSON metadata can carry "false" as a string, which bool() would
        # count as an exit; normalise against the same truthy tokens the
        # rest of the codebase accepts for boolean config.
        exit_only = exit_only.strip().lower() in {"1", "true", "yes", "y", "on"}
    return bool(exit_only) or (
        # EXIT_ONLY_RISK_SIZING_MODE is the single source of this literal:
        # every caller shares this predicate, so the constant's value is the
        # contract - renaming it is a deliberate, repo-wide change.
        str(metadata.get("risk_sizing_mode") or "").strip().lower()
        == EXIT_ONLY_RISK_SIZING_MODE
    )


def find_latest_filled_live_entry_signals(
    deployment_ids: list[str],
    symbols: list[str],
) -> dict[str, dict[str, Any]]:
    """Newest filled *entry* signal per symbol among the given deployments.

    This is the persisted half of live trailing-stop state (issue #167): the
    signal that opened a broker position carries the trailing config
    (``metadata["trailing_sl_config"]``) the position must be trailed with, so
    a restarted daemon recovers it from here instead of from process memory.

    - Only signals with at least one persisted fill count: a later signal that
      was refused or never filled must not displace the one whose position is
      actually open.
    - Exit-only signals are skipped: a partial close must not end the trail of
      the remaining position. Whether a position is still open is the broker's
      truth and is checked by the caller.

    Returns ``{SYMBOL: {signal_id, deployment_id, symbol, action, timestamp,
    metadata}}`` (symbol upper-cased, timestamp tz-aware UTC). Symbols without
    a filled entry signal are absent.
    """
    normalized_ids = sorted({str(item).strip() for item in deployment_ids if str(item).strip()})
    normalized_symbols = sorted(
        {str(item).strip().upper() for item in symbols if str(item).strip()}
    )
    if not normalized_ids or not normalized_symbols:
        return {}

    init_db()
    found: dict[str, dict[str, Any]] = {}
    with get_session() as session:
        for symbol in normalized_symbols:
            entry = _newest_filled_entry_signal(session, normalized_ids, symbol)
            if entry is not None:
                found[symbol] = entry
    return found


def _newest_filled_entry_signal(
    session: Any, deployment_ids: list[str], symbol: str
) -> dict[str, Any] | None:
    has_fill = (
        select(LiveExecutionModel.id)
        .where(LiveExecutionModel.signal_id == LiveSignalModel.id)
        .where(LiveExecutionModel.filled_qty > 0)
        .exists()
    )
    statement = (
        select(LiveSignalModel)
        .where(LiveSignalModel.deployment_id.in_(deployment_ids))
        .where(func.upper(LiveSignalModel.symbol) == symbol)
        .where(has_fill)
        # #144: a broker-side close is a bookkeeping row for the parent entry, not an entry.
        # It carries the newest fill on the symbol, so without this a trailing stop would read
        # it as the entry and see a sell against a long, dropping the trail for the symbol.
        .where(
            or_(
                LiveSignalModel.source.is_(None),
                LiveSignalModel.source != BROKER_CLOSE_SIGNAL_SOURCE,
            )
        )
        .order_by(LiveSignalModel.timestamp.desc(), LiveSignalModel.id.desc())
    )
    offset = 0
    while True:
        rows = session.exec(statement.offset(offset).limit(_ENTRY_SIGNAL_SCAN_PAGE_SIZE)).all()
        for row in rows:
            metadata = dict(row.metadata_json or {})
            if is_exit_only_signal_metadata(metadata):
                continue
            timestamp = row.timestamp
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
            return {
                "signal_id": str(row.id),
                "deployment_id": str(row.deployment_id),
                "symbol": symbol,
                "action": str(row.action or "").strip().lower(),
                "timestamp": timestamp.astimezone(timezone.utc),
                "metadata": metadata,
            }
        if not rows:
            return None
        offset += len(rows)


def list_live_signal_broker_order_conflicts(limit: int | None = 200) -> list[dict[str, Any]]:
    """Signals whose duplicate delivery carried a different broker order id.

    Each row is a potentially untracked broker order: ``conflicting_broker_order_ids``
    should be checked against the broker's open orders and positions.

    ``limit=None`` reads every conflicted signal. It is for the reads that must not
    silently truncate the truth - the halt enforcement and the health read - and it
    costs no extra work: the scan behind this is a full table scan either way, so the
    cap only bounds the rows that come back, not the query.
    """
    init_db()
    # Filter and cap in SQL so only conflicted rows are returned (the scan itself is still a
    # full table scan; there is no index on the JSON key). The two-argument form of
    # json_array_length reads the key inside the stored document: it is 0 for any non-array
    # value (a string, number or object under the key) and NULL when the key is absent, so
    # only signals holding a non-empty list pass. Unwrapping the value first with
    # json_extract would hand a stored string to json_array_length as JSON text and raise
    # "malformed JSON" for the whole query.
    conflict_count = func.json_array_length(
        LiveSignalModel.metadata_json, f"$.{BROKER_ORDER_CONFLICTS_KEY}"
    )
    statement = (
        select(LiveSignalModel).where(conflict_count > 0).order_by(LiveSignalModel.timestamp.desc())
    )
    if limit is not None:
        statement = statement.limit(max(1, int(limit)))
    with get_session() as session:
        rows = session.exec(statement).all()
    conflicts: list[dict[str, Any]] = []
    for row in rows:
        ids = _conflicting_broker_order_ids(row.metadata_json or {})
        if not ids:
            continue
        conflicts.append(
            {
                "signal_id": str(row.id),
                "deployment_id": str(row.deployment_id),
                "symbol": row.symbol,
                "broker_order_id": row.broker_order_id,
                "conflicting_broker_order_ids": ids,
            }
        )
    return conflicts


def resolve_live_signal_broker_order_conflicts(signal_id: str) -> list[str]:
    """Clear the recorded conflicting broker order ids for one signal.

    The way out of a conflict halt (#126): while a conflict stays recorded the daemon
    keeps the deployment paused, so a resolution cannot be a status write and nothing
    else. This removes the key from the signal's metadata and returns the ids it
    removed. A malformed value stored under the key (not a list) is removed too: it
    keeps the signal in every conflict listing, and nothing can be reconciled against
    a spelling the ledger refuses to read.

    The caller is an explicit operator action - the viewer's resolve endpoint, which
    requires a confirmation naming the deployment and audits the call. It is not
    reachable from a signal payload: :meth:`LiveSignalModel.from_live_signal` drops a
    producer-supplied conflict list, and nothing else writes this key.

    Returns ``[]`` for an unknown signal or one with no recorded conflict, so a caller
    can tell "nothing to resolve" from "resolved" without reading the row.

    A duplicate that lands *after* this commit still re-records the conflict, and the
    daemon re-pauses the deployment at the next tick. That is the fail-closed direction
    and the operator sees it in the same health read; a duplicate that commits *before*
    this read is the one the write lock covers, because it has to be seen rather than
    clobbered.
    """
    normalized = str(signal_id or "").strip()
    if not normalized:
        return []
    init_db()
    with get_session() as session:
        # Take the write lock before reading, exactly like the conflict ledger's own
        # read-modify-write does. Without it a duplicate committing between this read
        # and this write would be clobbered by a stale copy of the metadata: the operator
        # would be told the conflict was resolved and the recording that replaced it
        # would have vanished with no record anywhere.
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        record = session.get(LiveSignalModel, normalized)
        if record is None:
            return []
        metadata = dict(record.metadata_json or {})
        removed = _conflicting_broker_order_ids(metadata)
        if not removed and BROKER_ORDER_CONFLICTS_KEY not in metadata:
            return []
        metadata.pop(BROKER_ORDER_CONFLICTS_KEY, None)
        record.metadata_json = metadata
        session.add(record)
        session.commit()
    return removed


def deployments_with_broker_order_conflicts(
    limit: int | None = 200,
) -> dict[str, list[dict[str, Any]]]:
    """Unresolved broker order id conflicts, grouped by deployment id.

    The read behind the halt: the daemon's conflict enforcement re-pauses every
    deployment that still carries an unresolved conflict, and the viewer reports them
    to operators. One query for the whole fleet, so neither side scans signals per
    deployment. Both callers are periodic (a 60 s service-sync tick and an HTTP
    request), so the cost to remember is the one already documented on
    ``list_live_signal_broker_order_conflicts``: the scan behind this has no index for
    the JSON key.

    ``limit=None`` reads the whole ledger. The enforcement uses it on purpose: a cap
    that silently dropped an older conflict would leave a deployment the resolution
    cannot clear and the halt never re-asserts, and that truncation would be invisible
    in the response. Bounded callers (an HTTP payload) keep an explicit limit and say
    so, rather than inheriting a default nobody asked for.
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    for conflict in list_live_signal_broker_order_conflicts(limit=limit):
        grouped.setdefault(str(conflict["deployment_id"]), []).append(conflict)
    return grouped


def get_live_signal_timestamp(signal_id: str) -> datetime | None:
    """Return the persisted signal timestamp used for bounded broker recovery."""
    normalized_signal_id = str(signal_id or "").strip()
    if not normalized_signal_id:
        return None
    init_db()
    with get_session() as session:
        record = session.get(LiveSignalModel, normalized_signal_id)
        if record is None:
            return None
        timestamp = record.timestamp
    if timestamp is None:
        return None
    if timestamp.tzinfo is None:
        return timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(timezone.utc)


def find_live_signal_ids_by_broker_order_id(
    account_id: str, broker_order_id: str
) -> list[str]:
    """All signal ids owning this broker order id on the account, newest first.

    ``broker_order_id`` is indexed but not unique, so several rows on one
    account can share an id (a recovered duplicate, a broker-side id reuse).
    Callers that must distinguish "one owner" from "ambiguous" need the raw
    matches - the list is deliberately uncapped so a three-way share cannot
    truncate into a false single-owner answer;
    :func:`find_live_signal_id_by_broker_order_id` is the fail-closed
    single-owner projection of this list.
    """
    normalized_account_id = str(account_id or "").strip()
    normalized_order_id = str(broker_order_id or "").strip()
    if not normalized_account_id or not normalized_order_id:
        return []
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(LiveSignalModel)
            .join(
                LiveDeploymentModel,
                LiveSignalModel.deployment_id == LiveDeploymentModel.id,
            )
            .where(LiveDeploymentModel.account_id == normalized_account_id)
            .where(LiveSignalModel.broker_order_id == normalized_order_id)
            .order_by(LiveSignalModel.timestamp.desc())
        ).all()
    return [str(row.id) for row in rows]


def find_live_signal_id_by_broker_order_id(
    account_id: str, broker_order_id: str
) -> str | None:
    """The signal owning this broker order id, or ``None`` when unknown.

    Picking the newest of several matches would attribute a fill to a
    possibly-wrong signal, so an ambiguous match fails closed to ``None`` -
    callers then take their unresolved/flagged path instead of mis-booking
    the fill.
    """
    owner_ids = find_live_signal_ids_by_broker_order_id(account_id, broker_order_id)
    return owner_ids[0] if len(owner_ids) == 1 else None


def get_live_signal_reconciliation_cursor(signal_id: str) -> tuple[datetime, str] | None:
    normalized_signal_id = str(signal_id or "").strip()
    if not normalized_signal_id:
        return None
    init_db()
    with get_session() as session:
        row = session.get(LiveSignalModel, normalized_signal_id)
    if row is None:
        return None
    return row.timestamp, str(row.id)


def list_live_signal_ids_for_reconciliation(
    account_id: str,
    limit: int = 200,
    *,
    before: tuple[datetime, str] | None = None,
) -> list[str]:
    """Persisted account signals in stable pages for fill reconciliation.

    Includes partially executed signals so broker deals missed during a disconnect
    can be backfilled. ``save_live_execution`` provides deal-level idempotency.
    """
    normalized_account_id = str(account_id or "").strip()
    if not normalized_account_id:
        return []
    try:
        bounded_limit = max(1, min(int(limit), 2000))
    except (TypeError, ValueError):
        bounded_limit = 200
    init_db()
    with get_session() as session:
        statement = (
            select(LiveSignalModel)
            .join(
                LiveDeploymentModel,
                LiveSignalModel.deployment_id == LiveDeploymentModel.id,
            )
            .where(LiveDeploymentModel.account_id == normalized_account_id)
            # #144: a broker-close signal is a ledger row, not a live order: it has no broker
            # order of ours, so reconciling it is a wasted fetch of a nonexistent order.
            .where(
                or_(
                    LiveSignalModel.source.is_(None),
                    LiveSignalModel.source != BROKER_CLOSE_SIGNAL_SOURCE,
                )
            )
        )
        if before is not None:
            cursor_timestamp, cursor_id = before
            statement = statement.where(
                or_(
                    LiveSignalModel.timestamp < cursor_timestamp,
                    (
                        (LiveSignalModel.timestamp == cursor_timestamp)
                        & (LiveSignalModel.id < str(cursor_id))
                    ),
                )
            )
        rows = session.exec(
            statement.order_by(
                LiveSignalModel.timestamp.desc(), LiveSignalModel.id.desc()
            ).limit(bounded_limit)
        ).all()
    return [str(row.id) for row in rows]


def list_live_signal_ids_missing_executions(limit: int = 200) -> list[str]:
    """Signals persisted before broker submit that never received a fill record.

    Used by adapter reconciliation after a crash/restart to backfill lost fills.
    """
    try:
        bounded_limit = max(1, min(int(limit), 2000))
    except (TypeError, ValueError):
        bounded_limit = 200
    init_db()
    with get_session() as session:
        executed_ids = select(LiveExecutionModel.signal_id)
        rows = session.exec(
            select(LiveSignalModel)
            .where(LiveSignalModel.id.notin_(executed_ids))
            .order_by(LiveSignalModel.timestamp.desc(), LiveSignalModel.id.desc())
            .limit(bounded_limit)
        ).all()
    return [str(row.id) for row in rows]


def save_live_balance(record: LiveBalanceRecord) -> None:
    init_db()
    with get_session() as session:
        session.add(LiveBalanceModel.from_live_balance(record))
        session.commit()


def list_live_accounts() -> list[LiveAccountConfig]:
    init_db()
    with get_session() as session:
        rows = session.exec(select(LiveAccountModel).order_by(LiveAccountModel.id.asc())).all()
    return [row.to_live_account() for row in rows]


def get_live_account(account_id: str) -> LiveAccountConfig | None:
    init_db()
    with get_session() as session:
        row = session.get(LiveAccountModel, account_id)
        if row is None:
            return None
    return row.to_live_account()


def _optional_trimmed(value: str | None) -> str | None:
    """Return a stripped non-empty string, else ``None``."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _create_live_account_record(
    session: Session,
    account_id: str,
    broker: str,
    *,
    name: str,
    ctid: str | None,
    broker_login: str | None,
    is_demo: bool | None = None,
) -> LiveAccountConfig:
    """Insert a brand-new live account row."""
    _assert_not_reserved_kill_switch_scope(account_id)
    account = LiveAccountModel(
        id=account_id,
        broker=broker,
        name=name or account_id,
        ctid=_optional_trimmed(ctid),
        broker_login=_optional_trimmed(broker_login),
        is_demo=bool(is_demo),
    )
    session.add(account)
    session.commit()
    session.refresh(account)
    return account.to_live_account()


def _apply_live_account_updates(
    session: Session,
    current: LiveAccountModel,
    *,
    broker: str,
    name: str,
    ctid: str | None,
    broker_login: str | None,
    is_demo: bool | None = None,
) -> bool:
    """Overwrite non-empty fields on an existing live account row."""
    changed = False
    if broker and current.broker != broker:
        current.broker = broker
        changed = True
    if name and current.name != name:
        current.name = name
        changed = True
    normalized_ctid = _optional_trimmed(ctid)
    if ctid is not None and current.ctid != normalized_ctid:
        current.ctid = normalized_ctid
        changed = True
    normalized_broker_login = _optional_trimmed(broker_login)
    if broker_login is not None and current.broker_login != normalized_broker_login:
        current.broker_login = normalized_broker_login
        changed = True
    if is_demo is not None and bool(current.is_demo) != bool(is_demo):
        current.is_demo = bool(is_demo)
        changed = True
    if changed:
        session.add(current)
        session.commit()
        session.refresh(current)
    return changed


def ensure_live_account(
    account_id: str,
    broker: str,
    *,
    name: str = "",
    ctid: str | None = None,
    broker_login: str | None = None,
    is_demo: bool | None = None,
) -> LiveAccountConfig:
    init_db()
    with get_session() as session:
        current = session.get(LiveAccountModel, account_id)
        if current is None:
            return _create_live_account_record(
                session,
                account_id,
                broker,
                name=name,
                ctid=ctid,
                broker_login=broker_login,
                is_demo=is_demo,
            )

        _apply_live_account_updates(
            session,
            current,
            broker=broker,
            name=name,
            ctid=ctid,
            broker_login=broker_login,
            is_demo=is_demo,
        )
        return current.to_live_account()


def register_live_account_if_absent(
    account_id: str,
    broker: str,
    *,
    name: str = "",
    ctid: str | None = None,
    broker_login: str | None = None,
    is_demo: bool | None = None,
) -> bool:
    """Insert the account row only when it does not exist, and never modify an existing one.

    The existence check and the insert share one session, so there is no gap in which another
    writer can be overwritten: if a row appears before the insert, the insert fails on the primary
    key and the error propagates, leaving that row exactly as it was. Returns ``True`` when this
    call created the row.
    """
    init_db()
    with get_session() as session:
        if session.get(LiveAccountModel, account_id) is not None:
            return False
        _create_live_account_record(
            session,
            account_id,
            broker,
            name=name,
            ctid=ctid,
            broker_login=broker_login,
            is_demo=is_demo,
        )
    return True


def upsert_live_accounts(accounts: list[LiveAccountConfig]) -> None:
    """Persist what discovery reported, without erasing what it did not.

    Discovery only sees what the broker answered. A missing ``broker_login`` or
    ``ctid`` therefore means "not observed this time", not "forget it": those two
    fields are the identity a deployment is armed against, so writing ``None``
    over them would silently unarm an account that is still trading.
    """
    init_db()
    with get_session() as session:
        for account in accounts:
            try:
                _assert_not_reserved_kill_switch_scope(account.id)
            except ValueError as exc:
                # Discovery data, not an operator request: refusing the whole
                # batch would stop every other account from being persisted, and
                # one unusable row is not worth that.
                logger.error(
                    "Refusing to store a live account whose id collides with the "
                    "reserved kill switch scope: %r",
                    account.id,
                    extra={"data": {"account_id": str(account.id), "error": str(exc)}},
                )
                continue
            current = session.get(LiveAccountModel, account.id)
            if current is None:
                session.add(LiveAccountModel.from_live_account(account))
                continue
            current.broker = account.broker
            current.name = account.name
            if account.ctid is not None:
                current.ctid = account.ctid
            if account.broker_login is not None:
                current.broker_login = account.broker_login
            session.add(current)
        session.commit()


def _normalize_service_type(value: ServiceType | str) -> str:
    normalized = (
        str(value.value if isinstance(value, ServiceType) else value or "").strip().lower()
    )
    if normalized not in {ServiceType.DISCORD_BOT.value, ServiceType.SCHEDULED_JOB.value}:
        raise ValueError(f"Invalid service type '{value}'")
    return normalized


def _normalize_service_status(value: ServiceStatus | str) -> str:
    normalized = (
        str(value.value if isinstance(value, ServiceStatus) else value or "").strip().lower()
    )
    if normalized not in {
        ServiceStatus.RUNNING.value,
        ServiceStatus.PAUSED.value,
        ServiceStatus.FAILED.value,
        ServiceStatus.STOPPED.value,
    }:
        raise ValueError(f"Invalid service status '{value}'")
    return normalized


def create_service(service: Service) -> Service:
    init_db()
    normalized_name = str(service.name or "").strip()
    if not normalized_name:
        raise ValueError("Service name is required")
    normalized_type = _normalize_service_type(service.type)
    normalized_status = _normalize_service_status(service.status)
    with get_session() as session:
        duplicate = session.exec(
            select(ServiceModel)
            .where(ServiceModel.name == normalized_name)
            .where(ServiceModel.type == normalized_type)
            .limit(1)
        ).first()
        if duplicate is not None:
            raise ValueError(
                f"Service '{normalized_name}' with type '{normalized_type}' already exists"
            )
        record = ServiceModel.from_service(service)
        record.name = normalized_name
        record.type = normalized_type
        record.status = normalized_status
        record.config_json = dict(service.config or {})
        if service.last_activity is not None:
            record.last_activity = service.last_activity
        session.add(record)
        session.commit()
        session.refresh(record)
    return record.to_service()


def get_service(service_id: str) -> Service | None:
    normalized_id = str(service_id or "").strip()
    if not normalized_id:
        return None
    init_db()
    with get_session() as session:
        row = session.get(ServiceModel, normalized_id)
        if row is None:
            return None
    return row.to_service()


def list_services(*, service_type: ServiceType | str | None = None) -> list[Service]:
    init_db()
    with get_session() as session:
        statement = select(ServiceModel)
        if service_type is not None:
            statement = statement.where(ServiceModel.type == _normalize_service_type(service_type))
        rows = session.exec(
            statement.order_by(ServiceModel.created_at.desc(), ServiceModel.id.desc())
        ).all()
    return [row.to_service() for row in rows]


#: Statuses only an operator sets. Automated writers (`respect_operator_intent=True`) never
#: move a service out of one of them.
_OPERATOR_INTENT_SERVICE_STATUSES = (
    ServiceStatus.PAUSED.value,
    ServiceStatus.STOPPED.value,
)


def update_service_status(
    service_id: str,
    status: ServiceStatus | str,
    *,
    last_activity: datetime | None = None,
    respect_operator_intent: bool = True,
) -> Service | None:
    """Write a service's status, with PAUSED and STOPPED as an atomic floor.

    By default (`respect_operator_intent=True`) PAUSED and STOPPED are a floor: a
    service in either state is never moved to a *different* status by this
    function, whatever the target - including an automated STOPPED landing on
    PAUSED and vice versa. Writing the status the row already has is a harmless
    no-op. The pause or stop was set by a person, and nothing the process
    observes afterwards (a message arriving, a connector failing, a reconnect
    completing, a scheduler tick) outranks that.

    The default is fail-safe: a caller that forgets the flag cannot overwrite
    operator intent. Pass `False` only when *establishing* operator intent - the
    viewer status API that sets and clears a pause or stop. Making the floor
    apply there would swallow the very request that resumes a paused service:
    the endpoint would answer 200 while the row stayed PAUSED.

    The check is a conditional ``UPDATE`` rather than read-check-write. The
    previous shape read the row, compared in Python, and wrote it back, so a
    FAILED write that committed between the read and the write silently
    overwrote PAUSED; `_recover_failed_services` then read FAILED and restarted
    the bot the operator had paused. SQLite serialises writers, so a single
    statement whose ``WHERE`` re-tests the status cannot lose that race.
    """
    normalized_id = str(service_id or "").strip()
    if not normalized_id:
        return None
    normalized_status = _normalize_service_status(status)
    init_db()
    values: dict[str, Any] = {
        "status": normalized_status,
        "updated_at": _utcnow_naive(),
        # Any status write is an attempt, successful or not. Without this the
        # only record that anything tried is `updated_at`, which is a
        # row-modification timestamp rather than a statement about the service.
        "last_attempt_at": _utcnow_naive(),
    }
    if last_activity is not None:
        values["last_activity"] = last_activity
    with get_session() as session:
        statement = (
            update(ServiceModel)
            .where(ServiceModel.id == normalized_id)
            .values(**values)
        )
        if respect_operator_intent:
            # Re-tested in the same statement as the write, so a concurrent
            # PAUSE/STOP cannot be overwritten by a FAILED/RUNNING (or the other
            # operator state) landing after it. Same-status writes still apply.
            statement = statement.where(
                or_(
                    ServiceModel.status.not_in(_OPERATOR_INTENT_SERVICE_STATUSES),
                    ServiceModel.status == normalized_status,
                )
            )
        applied = session.execute(statement)
        if not applied.rowcount:
            # A refusal by the PAUSED floor matches no rows, so the
            # `last_attempt_at` carried by that statement is rolled back with it -
            # and the refused attempt is exactly the one worth seeing ("something
            # kept trying to un-pause a service an operator paused"). Record it on
            # its own, in the same transaction. The status stays untouched: this is
            # observation, not enforcement.
            session.execute(
                update(ServiceModel)
                .where(ServiceModel.id == normalized_id)
                .values(last_attempt_at=_utcnow_naive())
            )
        session.commit()
        record = session.get(ServiceModel, normalized_id)
        if record is None:
            return None
        session.refresh(record)
        return record.to_service()


def delete_service(service_id: str) -> bool:
    normalized_id = str(service_id or "").strip()
    if not normalized_id:
        return False
    init_db()
    with get_session() as session:
        record = session.get(ServiceModel, normalized_id)
        if record is None:
            return False
        session.delete(record)
        session.commit()
    return True


def list_live_deployments() -> list[LiveDeploymentConfig]:
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(LiveDeploymentModel).order_by(
                LiveDeploymentModel.created_at.desc(),
                LiveDeploymentModel.id.desc(),
            )
        ).all()
    return [row.to_live_deployment() for row in rows]


def get_live_deployment(deployment_id: str) -> LiveDeploymentConfig | None:
    init_db()
    with get_session() as session:
        row = session.get(LiveDeploymentModel, deployment_id)
        if row is None:
            return None
    return row.to_live_deployment()


def _resolve_deployment_signal_source(deployment: LiveDeploymentConfig) -> tuple[str, str]:
    """Validate and normalize the deployment signal source type and source.

    The reconciliation itself is ``shared.deployment_source``'s one normaliser
    (G05); this wrapper only names the deployment for the error path.
    """
    return resolve_signal_source_columns(
        deployment.signal_source, deployment.signal_source_type
    )


def _stockkit_route_env() -> dict[str, str]:
    """Accounts-env values for StockKit route validation, best effort.

    Routing validation still runs (and fails closed for a route it can no
    longer resolve), but an unreadable accounts env must not be silent: it
    changes which account number a route resolves to.
    """
    try:
        from live_runner.accounts_env import DEFAULT_ACCOUNTS_ENV
        from live_runner.accounts_env import load as load_accounts_env_values

        return load_accounts_env_values(DEFAULT_ACCOUNTS_ENV)
    except Exception as exc:
        logger.warning(
            "Could not load the accounts env for StockKit route validation; "
            "falling back to the static route table: %s",
            exc,
        )
        return {}


def _validate_deployment_settings_rules(
    deployment: LiveDeploymentConfig,
    *,
    account_id: str | None = None,
    env_values: Mapping[str, str] | None = None,
) -> None:
    """The deployment-validity rules that need no account row.

    G05: create and account re-point run these before the account lookup,
    exactly where create has always run them - a malformed settings value is
    refused before an unknown account is even looked up.

    ``account_id`` overrides which account's env-scoped limits apply: on a
    re-point the deployment still carries its source ``account_id`` until the
    write lands, but the breaker limits that will govern it are the target's.
    ``env_values`` is the caller's accounts-env view so the loss-breaker
    lookup does not re-read the file the route check already loaded.
    """
    from live_runner.broker_reconciliation import validate_broker_reconciliation_settings
    from live_runner.loss_breaker import deployment_loss_breaker_limits
    from live_runner.pre_submit_caps import validate_pre_submit_cap_settings
    from risk.live import (
        deployment_position_limits,
        entry_gate_settings,
        warn_when_deployment_cap_resolves_to_the_account_cap,
    )

    # Entry-gate settings (#125) are refused at creation, not first at
    # dispatch: a value such as max_entry_deviation_sl_fraction=25 would
    # otherwise sit in the database until the first signal is rejected.
    entry_gate_settings(deployment.settings)
    # Same for the position caps (#422): a malformed max_positions or
    # max_deployment_positions must not sit in the database until the first
    # entry is refused by it.
    deployment_position_limits(deployment.settings)
    warn_when_deployment_cap_resolves_to_the_account_cap(deployment.settings)
    # Same for the broker-reconciliation settings (#303): a typo'd boolean
    # or out-of-range interval is refused here, not silently defaulted later.
    validate_broker_reconciliation_settings(deployment.settings)
    # Same for the pre-submit hard caps (#302): a malformed cap must not sit
    # in the database until the first order is refused by it.
    validate_pre_submit_cap_settings(deployment.settings)
    # Loss breaker settings (#301) get the same treatment: a malformed
    # threshold would otherwise refuse every entry at dispatch.
    deployment_loss_breaker_limits(
        deployment, env_values=env_values, account_id=account_id
    )


def _validate_deployment_write_rules(
    deployment: LiveDeploymentConfig,
    account: LiveAccountModel,
    route_env: Mapping[str, str],
) -> None:
    """The deployment-validity rules that need the account row.

    G05: create and account re-point run this after
    :func:`_validate_deployment_settings_rules`, in the same order, so a
    deployment that one write path accepts the other cannot refuse for.
    ``live_runner.deployment_validation.validate_deployment`` composes the
    same rule functions for the non-DB entry points (YAML load, daemon load,
    the viewer endpoints); this layer cannot import it (``shared`` must not
    depend on ``live_runner``), so the rule *functions* are the shared
    vocabulary and these two helpers are their DB-write composition.
    """
    from live_runner.stockkit_routing import validate_stockkit_deployment_route

    # Validate routing against the account's broker-reported identity, not
    # the local account id, which is a different identifier space. The
    # accounts-env is supplied so route resolution follows the configured
    # account labels rather than a hardcoded table.
    validate_stockkit_deployment_route(
        deployment,
        account_broker_login=account.broker_login or account.ctid or "",
        accounts_env_values=route_env,
    )
    # #150/#167 fail closed: live trailing support is per broker, and this
    # is where the deployment's broker is first known. Both the mode the
    # deployment sets explicitly and the one its signal processor emits by
    # default are checked (the bot's own config is where #150's defect came
    # from), so a deployment that could never run its trail is refused here
    # instead of signal by signal.
    validate_live_deployment_trailing_mode(
        deployment,
        context=f"live deployment '{deployment.strategy_name}'",
        broker=account.broker,
        timeframe=_deployment_trailing_timeframe(deployment),
    )
    # Defensive only: ``LiveDeploymentConfig.status`` is a ``Literal`` the
    # model already enforces, so this cannot fire for a model-validated row.
    # It stays as the single copy at the write boundary - the last check
    # before a status is persisted (G05 review N1).
    deployment_status = str(deployment.status or "ACTIVE").upper()
    if deployment_status not in {"ACTIVE", "PAUSED", "STOPPED"}:
        raise ValueError(f"Invalid deployment status '{deployment.status}'")
    if not normalize_symbols(deployment.symbols):
        raise ValueError(
            f"Live deployment '{deployment.strategy_name}' has no symbols configured"
        )
    if not str(deployment.timeframe or "").strip():
        raise ValueError(
            f"Live deployment '{deployment.strategy_name}' has no timeframe configured"
        )


def create_live_deployment(deployment: LiveDeploymentConfig) -> LiveDeploymentConfig:
    # One accounts-env read feeds both rule layers: the loss-breaker env
    # lookup and the StockKit route resolution see the same values.
    route_env = _stockkit_route_env()
    _validate_deployment_settings_rules(deployment, env_values=route_env)
    init_db()
    with get_session() as session:
        account = session.get(LiveAccountModel, deployment.account_id)
        if account is None:
            raise ValueError(f"Unknown live account '{deployment.account_id}'")
        _validate_deployment_write_rules(deployment, account, route_env)
        deployment_status = str(deployment.status or "ACTIVE").upper()
        signal_source_type, signal_source = _resolve_deployment_signal_source(deployment)
        signal_source_id = str(deployment.signal_source_id or "").strip()
        symbol_filter = normalize_symbols(deployment.symbol_filter)
        record = LiveDeploymentModel.from_live_deployment(deployment)
        record.status = deployment_status
        record.signal_source = signal_source
        record.signal_source_type = signal_source_type
        record.signal_source_id = signal_source_id
        record.symbol_filter_json = symbol_filter
        session.add(record)
        session.commit()
        session.refresh(record)
    return record.to_live_deployment()


#: ``settings`` key the broker reconciler uses for its entry-only halt (#303).
#: The value is a small marker dict; only a marker written by the reconciler
#: itself is cleared automatically (see :func:`resume_live_deployment_entries_halt`).
ENTRIES_HALT_SETTINGS_KEY = "broker_reconciliation_entries_halted"
ENTRIES_HALT_ACTOR = "broker_reconciliation"


def entries_halt_marker_is_halted(value: object) -> bool:
    """Whether a settings value counts as an entries halt.

    This mirrors the atomic claim predicate in
    :func:`claim_live_deployment_submission`: missing/null/false/0/"" are not
    halted, while every other JSON value - including an empty object or array -
    fails closed as halted.
    """
    if value is None or value is False:
        return False
    if isinstance(value, str):
        return value != ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # Truthiness, not a float compare: 0/0.0 clear, NaN and every other
        # number halt (fail closed), matching SQLite's ``IN (0, '')``.
        return bool(value)
    return True


def set_live_deployment_entries_halt(
    deployment_id: str, detail: Mapping[str, Any] | None
) -> bool:
    """Set (``detail``) or clear (``None``) the entry-only halt flag.

    Persisted in ``settings`` so the halt survives a daemon restart without a
    schema change. Returns ``False`` when the deployment does not exist.
    """
    normalized = str(deployment_id or "").strip()
    if not normalized:
        return False
    init_db()
    with get_session() as session:
        record = session.get(LiveDeploymentModel, normalized)
        if record is None:
            return False
        settings = dict(record.settings_json or {})
        if detail is None:
            settings.pop(ENTRIES_HALT_SETTINGS_KEY, None)
        else:
            settings[ENTRIES_HALT_SETTINGS_KEY] = dict(detail)
        record.settings_json = settings
        record.updated_at = _utcnow_naive()
        session.add(record)
        session.commit()
    return True


def live_deployment_entries_halted(deployment_id: str) -> bool:
    """Fresh read of the entry-halt flag; a read failure counts as halted.

    Entries are the dangerous direction, so an unreadable deployment row must
    fail closed here - the caller blocks the entry rather than trading on a
    stale answer. A missing row reads as *not* halted: the ACTIVE-status gate
    upstream already refuses dispatch for a deployment that is gone, and this
    flag can only exist on a row that does.
    """
    try:
        deployment = get_live_deployment(str(deployment_id or "").strip())
    except Exception:
        return True
    if deployment is None:
        return False
    return entries_halt_marker_is_halted(
        (deployment.settings or {}).get(ENTRIES_HALT_SETTINGS_KEY)
    )


def live_deployment_entries_halt_marker(deployment_id: str) -> Mapping[str, Any] | None:
    """The persisted entries-halt marker dict, or ``None`` when absent/unreadable.

    Unlike :func:`live_deployment_entries_halted` this distinguishes *who* set
    the halt, which the reconciler needs to write and audit only on the
    transition into a halt it owns.
    """
    try:
        deployment = get_live_deployment(str(deployment_id or "").strip())
    except Exception:
        return None
    if deployment is None:
        return None
    marker = (deployment.settings or {}).get(ENTRIES_HALT_SETTINGS_KEY)
    return dict(marker) if isinstance(marker, dict) else None


def resume_live_deployment_entries_halt(deployment_id: str) -> bool:
    """Clear the halt only when the broker reconciler set it.

    Returns ``True`` when a reconciler-owned halt was actually removed, so the
    caller can audit the resume. An operator-set or unmarked value is left
    alone.
    """
    normalized = str(deployment_id or "").strip()
    if not normalized:
        return False
    init_db()
    with get_session() as session:
        record = session.get(LiveDeploymentModel, normalized)
        if record is None:
            return False
        settings = dict(record.settings_json or {})
        halt = settings.get(ENTRIES_HALT_SETTINGS_KEY)
        if not isinstance(halt, dict) or halt.get("by") != ENTRIES_HALT_ACTOR:
            return False
        settings.pop(ENTRIES_HALT_SETTINGS_KEY, None)
        record.settings_json = settings
        record.updated_at = _utcnow_naive()
        session.add(record)
        session.commit()
    return True


def _apply_live_deployment_status_row(row: LiveDeploymentModel, status: str) -> None:
    """Write a deployment's status (and the fields that go with it) on a loaded row.

    One definition for every writer of `live_deployments.status`, in-session and
    session-of-its-own alike, so the two rules that travel with a status change cannot
    drift apart between them. Those rules are what makes a status readable afterwards:
    an unchanged `updated_at` hides the write, and a `stopped_enforced_at` left on a
    non-STOPPED row makes the next skip of the stop enforcement look proven (see the
    STOPPED -> PAUSED -> STOPPED cycle below).
    """
    row.status = status
    if status != "STOPPED":
        # Clear the enforcement stamp in the *same* transaction as the status change.
        # Without this a STOPPED -> PAUSED -> STOPPED cycle keeps the old stamp, and the
        # second stop is skipped as "already enforced" while its positions are still
        # open. Doing it in one commit matters: a crash between the two writes must not
        # leave a non-STOPPED deployment carrying a stamp that disables the next
        # enforcement.
        row.stopped_enforced_at = None
    row.updated_at = _utcnow_naive()


def update_live_deployment_status(
    deployment_id: str, status: str, *, release_entries_halt: bool = True
) -> LiveDeploymentConfig | None:
    next_status = str(status or "").upper()
    if next_status not in {"ACTIVE", "PAUSED", "STOPPED"}:
        raise ValueError(f"Invalid live deployment status '{status}'")
    init_db()
    with get_session() as session:
        record = session.get(LiveDeploymentModel, deployment_id)
        if record is None:
            return None
        if next_status == "ACTIVE" and release_entries_halt:
            # Resuming is the operator's explicit "trade again": it also
            # releases a broker-reconciliation entry halt. A still-mismatched
            # account is re-halted on the next pass, so this cannot hide a
            # live divergence - it only ends the halt early by decision.
            # ``release_entries_halt=False`` is for internal status writes
            # that merely restore a previous state (the delete endpoint's
            # rollback): they are not an operator resume and must not clear
            # a halt the operator never lifted.
            settings = dict(record.settings_json or {})
            if ENTRIES_HALT_SETTINGS_KEY in settings:
                settings.pop(ENTRIES_HALT_SETTINGS_KEY, None)
                record.settings_json = settings
        _apply_live_deployment_status_row(record, next_status)
        session.add(record)
        session.commit()
        session.refresh(record)
    return record.to_live_deployment()


#: How long one submission lease is valid. Short enough that a crashed
#: dispatcher does not wedge a deployment for long, long enough that a normal
#: broker call finishes well inside it. A slow call renews its lease (see
#: :func:`renew_live_deployment_submission`), so this is not a hard cap on
#: submission duration.
LIVE_SUBMISSION_CLAIM_TTL_SECONDS = 30.0

#: How long an operator's PAUSE/DELETE may wait for in-flight submissions to
#: drain. Derived from the claim TTL rather than written independently: a drain
#: budget shorter than one lease would report a merely slow submission as "still
#: in flight". Two TTLs cover a full remaining lease plus one more lease window.
LIVE_SUBMISSION_DRAIN_BUDGET_SECONDS = LIVE_SUBMISSION_CLAIM_TTL_SECONDS * 2.0


def mark_live_deployment_stopped_enforced(deployment_id: str) -> bool:
    """Record that STOPPED enforcement completed for this deployment.

    Only called when the adapter's cancel/flatten sweeps were *complete*; a
    partial sweep must stay unmarked so the next tick retries it.

    The stamp is written by a single conditional ``UPDATE`` and refused (returns
    ``False``, nothing written) unless, at that instant,

    * the deployment is still ``STOPPED`` - a resume between the sweep and the
      write must not leave a stamp on a live deployment, because the stamp is
      what disables the next enforcement; and
    * no submission lease exists for it, live *or* expired-but-unreleased. A
      lease means a submit may still be in flight at the broker and can fill
      after the flatten, and an expired lease means an outcome was never
      observed. Persisting the stamp then would stop the daemon retrying the
      flatten for exactly the fill it has not seen yet. New leases cannot be
      taken once the deployment is ``STOPPED`` (the claim is status-gated), so
      checking here, atomically with the write, is sufficient.
    """
    normalized = str(deployment_id or "").strip()
    if not normalized:
        return False
    init_db()
    now = _utcnow_naive()
    with get_session() as session:
        result = session.execute(
            text(
                "UPDATE live_deployments "
                "SET stopped_enforced_at = :now, updated_at = :now "
                "WHERE id = :deployment_id AND UPPER(status) = 'STOPPED' "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM live_deployment_submission_claims "
                "  WHERE deployment_id = :deployment_id)"
            ),
            {"now": now, "deployment_id": normalized},
        )
        session.commit()
        return int(result.rowcount or 0) == 1


def clear_live_deployment_stopped_enforced(deployment_id: str) -> bool:
    """Forget the enforcement stamp so a later STOPPED transition re-enforces.

    The status transition clears it transactionally; this helper exists for the
    daemon's cleanup path, which may observe a deployment that left STOPPED
    without a status write it performed itself.
    """
    normalized = str(deployment_id or "").strip()
    if not normalized:
        return False
    init_db()
    with get_session() as session:
        record = session.get(LiveDeploymentModel, normalized)
        if record is None:
            return False
        record.stopped_enforced_at = None
        record.updated_at = _utcnow_naive()
        session.add(record)
        session.commit()
    return True


def _normalize_kill_switch_scope(scope: object) -> str:
    """Normalize and validate one halt scope, or refuse it.

    The reserved global scope is only accepted in its exact spelling: a padded
    or differently-cased ``Global`` would be read back as an *account* scope, so
    the halt would silently cover one account named "Global" instead of every
    account.
    """
    normalized = str(scope or "").strip()
    if not normalized:
        raise ValueError("kill switch scope must not be empty")
    if normalized.upper() == KILL_SWITCH_GLOBAL_SCOPE.upper():
        if normalized != KILL_SWITCH_GLOBAL_SCOPE:
            raise ValueError(
                f"'{normalized}' looks like the reserved global halt scope; "
                f"write it exactly as '{KILL_SWITCH_GLOBAL_SCOPE}'"
            )
        return KILL_SWITCH_GLOBAL_SCOPE
    return normalized


def _assert_not_reserved_kill_switch_scope(account_id: object) -> None:
    """Refuse an account id that would collide with the reserved halt scope.

    The kill switch's global scope and an account scope are one column, so an
    account literally named ``global`` could not be halted as an account: writing
    a halt for it would halt every account instead of that one. Refused at
    creation rather than at halt time, so the ambiguity never exists to be
    resolved under pressure.
    """
    normalized = str(account_id or "").strip()
    if normalized.upper() == KILL_SWITCH_GLOBAL_SCOPE.upper():
        raise ValueError(
            f"'{account_id}' is the reserved kill switch scope and cannot be a "
            f"live account id; halting that account would halt every account"
        )


def _kill_switch_scope_is_unknown_account(scope: str) -> bool:
    """Whether ``live_accounts`` *proves* this scope names no account.

    ``True`` only for a lookup that answered. A lookup that failed cannot prove
    the scope is a typo, and refusing the halt on that basis would make a broken
    read the reason trading kept running - the opposite of what a kill switch is
    for.
    """
    try:
        known = {str(account.id) for account in list_live_accounts()}
    except Exception as exc:
        logger.warning(
            "Could not verify the kill switch account scope %s; writing the halt anyway",
            scope,
            extra={"data": {"scope": scope, "error": repr(exc)}},
        )
        return False
    return scope not in known


def set_live_kill_switch(
    scope: object,
    mode: object,
    *,
    actor: str = "unknown",
    reason: str = "",
) -> LiveKillSwitchState:
    """Halt ``scope`` in ``mode``, and return the stored state.

    ``mode`` must be one of the modes ``live_runner.kill_switch`` defines. It is
    normalized (case, padding) here so every reader sees the same spelling, and
    an unrecognized mode is refused rather than stored for a later reader to
    interpret - a misspelling that reached the table would either halt nothing
    while reporting a halt, or be read as the strictest mode.

    Re-setting an already halted scope escalates in place: the mode is replaced
    but ``halted_at``, ``halted_by`` and ``reason`` are not, because the account
    has been halted continuously since the first write and that instant - and
    whoever set it - is what an incident review asks for. The escalation itself is
    attributed in ``live_control_audit``, which records the actor of every write.
    Escalating never needs a restart to take effect either - the daemon keys its
    re-sweep on the mode, so a change re-sweeps immediately.

    A *weaker* mode on a standing halt is refused. The halt is an operator
    emergency control, and a step-down from ``flatten`` to ``entries`` would stop
    the sweeps while the row still reads as halted - silently weakening the one
    control that must not weaken by accident (a stale tab, a mistyped mode, a
    half-finished script). Lifting is ``clear_live_kill_switch``, which states
    what it did and attributes it; weakening is not a quiet edit.

    Re-arming a *cleared* scope is a new episode, not an escalation: one row per
    scope has nowhere else to keep the earlier episode's instant, and reporting
    that one would claim the account had been halted continuously since then -
    which is precisely what the clear denied.

    An account scope that matches no live account is refused: a typo'd id writes
    a halt that covers nothing while the operator reads it as armed. The check
    is skipped only when the accounts cannot be read at all (see
    :func:`_kill_switch_scope_is_unknown_account`).
    """
    normalized_scope = _normalize_kill_switch_scope(scope)
    normalized_mode = str(mode or "").strip().lower()
    if normalized_mode not in KILL_SWITCH_MODES:
        raise ValueError(
            f"Unknown kill switch mode {mode!r}; expected one of "
            f"{', '.join(sorted(KILL_SWITCH_MODES))}"
        )
    if (
        normalized_scope != KILL_SWITCH_GLOBAL_SCOPE
        and _kill_switch_scope_is_unknown_account(normalized_scope)
    ):
        raise ValueError(
            f"Refusing to write a kill switch halt for unknown live account "
            f"'{normalized_scope}'; a typo'd scope would halt nothing while "
            f"reporting a halt"
        )
    actor_name = str(actor or "unknown").strip() or "unknown"
    init_db()
    with get_session() as session:
        # Take the write lock before the weaken check, not after it: the check
        # and the write must be one atomic fact, or two concurrent halts (a CLI
        # 'flatten' and a viewer 'orders', say) both pass on the same snapshot
        # and the last commit silently steps the halt down. BEGIN IMMEDIATE
        # serialises the check against every other writer, the same way the
        # submission-claim and re-point paths do.
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        try:
            record = session.get(LiveKillSwitchModel, normalized_scope)
            now = _utcnow_naive()
            if (
                record is not None
                and record.cleared_at is None
                and str(record.mode) in KILL_SWITCH_MODES
                and KILL_SWITCH_MODES.index(normalized_mode)
                < KILL_SWITCH_MODES.index(str(record.mode))
            ):
                raise ValueError(
                    f"Refusing to weaken a standing kill switch halt on "
                    f"'{normalized_scope}' from '{record.mode}' to '{normalized_mode}'; "
                    "lift the halt instead (clear_live_kill_switch)"
                )
            if record is None:
                record = LiveKillSwitchModel(
                    scope=normalized_scope,
                    mode=normalized_mode,
                    halted_at=now,
                    halted_by=actor_name,
                    reason=str(reason or ""),
                )
                session.add(record)
            else:
                record.mode = normalized_mode
                if record.cleared_at is not None or record.halted_at is None:
                    # A new episode (the row was cleared) or a row that never carried
                    # an instant gets one now, and it is attributed to whoever armed
                    # it. An escalation of a standing halt keeps the original actor,
                    # reason and instant, because the account has been halted since
                    # then and by them.
                    record.halted_at = now
                    record.halted_by = actor_name
                    record.reason = str(reason or "")
                # A row that was cleared is un-cleared by this write: the halt is
                # live again, and a stale cleared_at would read it back as lifted.
                record.cleared_at = None
                record.cleared_by = None
            session.commit()
            session.refresh(record)
        except Exception:
            session.rollback()
            raise
        return record.to_state()


def clear_live_kill_switch(
    scope: object,
    *,
    actor: str = "unknown",
) -> bool:
    """Lift the halt on ``scope``. ``False`` when it was not halted.

    The row is kept and stamped rather than deleted, so the history above stays
    readable. Clearing a scope that is already clear is reported as a no-op
    instead of rewriting a second clear over the first one's attribution.
    """
    normalized_scope = _normalize_kill_switch_scope(scope)
    actor_name = str(actor or "unknown").strip() or "unknown"
    init_db()
    with get_session() as session:
        # Same write lock as set_live_kill_switch: a resume racing a halt must
        # serialise, not interleave a stale read into a lost update.
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        try:
            record = session.get(LiveKillSwitchModel, normalized_scope)
            if record is None or record.cleared_at is not None:
                return False
            record.cleared_at = _utcnow_naive()
            record.cleared_by = actor_name
            session.add(record)
            session.commit()
        except Exception:
            session.rollback()
            raise
    return True


def get_live_kill_switch_state(scope: object) -> LiveKillSwitchState | None:
    """One scope's stored state, cleared or active, or ``None`` if never halted."""
    normalized_scope = _normalize_kill_switch_scope(scope)
    init_db()
    with get_session() as session:
        record = session.get(LiveKillSwitchModel, normalized_scope)
        return None if record is None else record.to_state()


def read_live_kill_switch_scopes() -> dict[str, str]:
    """``{scope: mode}`` for every scope halted right now.

    One query, and it is the only read the daemon's hot paths make: the entry
    gate runs it before every entry and the tick enforcement once per tick. A
    scope cleared (or never halted) is simply absent.

    Raises on a database failure rather than returning ``{}``: an empty result
    is indistinguishable from "nothing is halted", which is the one answer that
    must never be produced by an unreadable database.
    """
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(LiveKillSwitchModel.scope, LiveKillSwitchModel.mode).where(
                LiveKillSwitchModel.cleared_at.is_(None)
            )
        ).all()
    return {str(scope): str(mode) for scope, mode in rows}


def list_stopped_enforced_deployment_ids() -> set[str]:
    """Deployment ids whose STOPPED enforcement already completed.

    Read once at daemon startup to rebuild the in-memory ledger, so a restart
    does not repeat cancel/flatten work that is already done.
    """
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(LiveDeploymentModel.id).where(
                LiveDeploymentModel.stopped_enforced_at.is_not(None)
            )
        ).all()
    return {str(row) for row in rows}


def claim_live_deployment_submission(
    deployment_id: str,
    token: str,
    *,
    ttl_seconds: float = LIVE_SUBMISSION_CLAIM_TTL_SECONDS,
    allow_paused: bool = False,
    refuse_entries_halt: bool = False,
) -> bool:
    """Take the single submission lease for one deployment, or refuse.

    Three independent facts have to hold, and the first two are decided by the database
    rather than by a status snapshot taken earlier in the dispatch:

    * the deployment is in a dispatchable status (the ``INSERT ... SELECT`` reads
      the live row, so a PAUSE that committed first wins the race) - ``ACTIVE``
      always, and ``PAUSED`` only when ``allow_paused`` is set;
    * no other process holds a lease for it (``UNIQUE(deployment_id)``).

    ``allow_paused`` is for exits only (the #126 decision): a PAUSED deployment closes
    what it holds but opens nothing. The caller is the daemon's claim site, which knows
    the signal kind; leaving it at the default keeps a plain status gate for entries.

    ``refuse_entries_halt`` adds a third fact for *entry* submissions only:
    the broker-reconciliation entries halt is checked inside the same
    statement, so a halt committed while the dispatcher was sizing the order
    still wins the race. Exits pass ``False`` - the halt is entry-only and
    must never freeze them.

    An expired lease is deleted first, in its own committed transaction, so a
    claimer that died mid-submission cannot wedge the deployment forever. The
    cleanup is committed separately on purpose: it must survive a refused
    claim, otherwise a permanently-busy deployment would also stop reaping its
    own dead leases.
    """
    normalized_id = str(deployment_id or "").strip()
    normalized_token = str(token or "").strip()
    if not normalized_id or not normalized_token:
        return False
    init_db()
    now = _utcnow_naive()
    expires_at = now + timedelta(seconds=max(float(ttl_seconds), 0.01))
    halt_predicate = ""
    if refuse_entries_halt:
        # json_extract mirrors live_deployment_entries_halted's truthiness for
        # every JSON type: missing/null/false/0/"" read as not halted, anything
        # else (the reconciler always stores a non-empty marker dict) blocks.
        halt_predicate = (
            "AND COALESCE(json_extract(settings, "
            f"'$.{ENTRIES_HALT_SETTINGS_KEY}'), 0) IN (0, '')"
        )
    # Built from the shared status tuple, never from caller text, so the set cannot be
    # widened by anything but this flag - and so the daemon's dispatch statuses and this
    # filter cannot drift apart.
    allowed = LIVE_DISPATCH_EXIT_STATUSES if allow_paused else LIVE_DISPATCH_ENTRY_STATUSES
    status_list = ", ".join(f"'{status}'" for status in allowed)
    status_filter = f"UPPER(status) IN ({status_list})"
    with get_session() as session:
        session.exec(
            delete(LiveDeploymentSubmissionClaimModel).where(
                (LiveDeploymentSubmissionClaimModel.deployment_id == normalized_id)
                & (LiveDeploymentSubmissionClaimModel.expires_at <= now)
            )
        )
        session.commit()
    with get_session() as session:
        try:
            result = session.execute(
                text(
                    "INSERT INTO live_deployment_submission_claims "
                    "(token, deployment_id, claimed_at, expires_at) "
                    "SELECT :token, id, :claimed_at, :expires_at FROM live_deployments "
                    f"WHERE id = :deployment_id AND {status_filter} "
                    f"{halt_predicate}"
                ),
                {
                    "token": normalized_token,
                    "claimed_at": now,
                    "expires_at": expires_at,
                    "deployment_id": normalized_id,
                },
            )
            session.commit()
            return int(result.rowcount or 0) == 1
        except IntegrityError:
            # The UNIQUE(deployment_id) lease is held: another dispatcher is
            # already submitting for this deployment. Refusing is the point.
            session.rollback()
            logger.warning(
                "Live deployment submission already claimed by another "
                "dispatcher; refusing the second claim",
                extra={"data": {"deployment_id": normalized_id, "token": normalized_token}},
            )
            return False
        except Exception:
            session.rollback()
            raise


def renew_live_deployment_submission(
    token: str,
    *,
    ttl_seconds: float = LIVE_SUBMISSION_CLAIM_TTL_SECONDS,
) -> bool:
    """Extend a held lease so a slow broker call does not lose it.

    The claim has a TTL, and a submission that outlives it used to become
    reclaimable while it was still at the broker: a second dispatcher would then
    take the lease and submit a duplicate order. Renewal is only valid for the
    token that still owns the row, so a lease that was already reaped or taken
    over cannot be revived.
    """
    normalized_token = str(token or "").strip()
    if not normalized_token:
        return False
    init_db()
    now = _utcnow_naive()
    expires_at = now + timedelta(seconds=max(float(ttl_seconds), 0.01))
    with get_session() as session:
        result = session.execute(
            text(
                "UPDATE live_deployment_submission_claims "
                "SET expires_at = :expires_at WHERE token = :token"
            ),
            {"expires_at": expires_at, "token": normalized_token},
        )
        session.commit()
        return int(result.rowcount or 0) == 1


def release_live_deployment_submission(token: str) -> bool:
    """Release a lease whose submission outcome is known.

    Never called when the outcome is unknown: a broker may have accepted an
    order whose response was lost, and releasing the lease would let the next
    signal submit a duplicate before anyone reconciled.
    """
    normalized_token = str(token or "").strip()
    if not normalized_token:
        return False
    init_db()
    with get_session() as session:
        result = session.exec(
            delete(LiveDeploymentSubmissionClaimModel).where(
                LiveDeploymentSubmissionClaimModel.token == normalized_token
            )
        )
        session.commit()
        return int(result.rowcount or 0) > 0


@dataclass(frozen=True)
class LiveDeploymentSubmissionClaim:
    """One observed submission lease, and whether it is still within its TTL."""

    token: str
    expires_at: datetime
    expired: bool


def list_live_deployment_submission_claims(
    deployment_id: str,
) -> list[LiveDeploymentSubmissionClaim]:
    """Read-only inventory of the submission leases held for ``deployment_id``.

    This never deletes anything. An expired-but-never-released claim is
    *evidence that an outcome was never observed*, and must not read as "nothing
    was in flight".
    """
    normalized_id = str(deployment_id or "").strip()
    if not normalized_id:
        return []
    init_db()
    now = _utcnow_naive()
    with get_session() as session:
        rows = session.exec(
            select(
                LiveDeploymentSubmissionClaimModel.token,
                LiveDeploymentSubmissionClaimModel.expires_at,
            ).where(LiveDeploymentSubmissionClaimModel.deployment_id == normalized_id)
        ).all()
    return [
        LiveDeploymentSubmissionClaim(
            token=str(row[0]),
            expires_at=row[1],
            expired=row[1] <= now,
        )
        for row in rows
    ]


class LiveDeploymentInUseError(RuntimeError):
    """Raised when a deployment cannot be deleted because records still reference it.

    A typed error instead of the driver's ``IntegrityError`` escaping through the ORM: the caller
    has to make a decision - refuse, archive, or delete the history deliberately first - and a
    ``sqlite3.IntegrityError`` cannot carry that. Nothing is deleted when this is raised, and the
    check happens before the delete rather than relying on the foreign key, so the behaviour is the
    same on a database whose ``live_signals.deployment_id`` key was never migrated in.
    """

    def __init__(
        self,
        deployment_id: str,
        *,
        signal_count: int | None = None,
        execution_count: int | None = None,
    ) -> None:
        detail = ""
        if signal_count is not None and execution_count is not None:
            detail = f" ({signal_count} signal(s), {execution_count} execution(s))"
        super().__init__(
            f"Deployment {deployment_id} still has records referencing it{detail}; nothing was "
            f"deleted. Resolve or remove those records explicitly if the history is expendable."
        )
        self.deployment_id = deployment_id
        self.signal_count = signal_count
        self.execution_count = execution_count


def update_live_deployment_account(
    deployment_id: str,
    account_id: str,
    *,
    acknowledge_unreconciled: bool = False,
) -> LiveDeploymentConfig | None:
    """Re-point a deployment at a different broker account.

    This is a safety-critical operation, so it is deliberately narrow:

    * the target account must exist;
    * an ACTIVE deployment is never re-pointed, because the running listener and
      its adapter still hold the old account until the next sync - the caller has
      to pause it first;
    * a live submission lease blocks the write, since the order would land on the
      *old* account after the re-point;
    * a lease that expired without being released blocks it too: the broker
      outcome was never observed, so whether that order reached the old account is
      unknown. The operator can verify the old account and retry with
      ``acknowledge_unreconciled=True``; the acknowledgement is audited by the
      caller.

    Returns None when the deployment does not exist.

    The target account is re-verified against the broker by the viewer endpoint
    immediately before this call, the same check arming performs. The stronger
    daemon-side ``demo_verified_at`` fingerprint is not part of this slice.
    """
    normalized_deployment = str(deployment_id or "").strip()
    normalized_account = str(account_id or "").strip()
    if not normalized_deployment or not normalized_account:
        raise ValueError("deployment_id and account_id are required")
    init_db()
    with get_session() as session:
        # Take the write lock before the in-flight check, not after it. A deferred
        # transaction only reads here, so a dispatcher could insert a claim between
        # the count and the commit: the re-point would then succeed with a
        # submission already on its way to the *old* account, which is the exact
        # thing the check exists to prevent. BEGIN IMMEDIATE serialises the check
        # against claim insertion, the same way save_live_execution does.
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        try:
            record = session.get(LiveDeploymentModel, normalized_deployment)
            if record is None:
                session.rollback()
                return None

            account = session.get(LiveAccountModel, normalized_account)
            if account is None:
                raise ValueError(
                    f"Refusing to re-point at unknown account '{account_id}'"
                )

            # G05: a re-point is a deployment write like any other, so it runs
            # the same rule set create does — the StockKit route check, the
            # settings validators, the intrinsic field checks and the per-broker
            # trailing mode (#150/#167: the new account's broker may not be able
            # to execute the mode, whether it comes from the deployment's own
            # override or the bot config its processor runs with). Before G05
            # only the trailing check ran here, so a deployment that create
            # would refuse could still be moved onto another account.
            re_pointed = record.to_live_deployment()
            route_env = _stockkit_route_env()
            # ``re_pointed.account_id`` is still the source account until the
            # write below lands, so the account-scoped env limits are resolved
            # against the target explicitly.
            _validate_deployment_settings_rules(
                re_pointed, account_id=normalized_account, env_values=route_env
            )
            _validate_deployment_write_rules(re_pointed, account, route_env)

            current_status = str(record.status or "").strip().upper()
            if current_status == "ACTIVE":
                raise ValueError(
                    "Refusing to re-point an ACTIVE deployment; pause it first so "
                    "the running listener cannot keep trading the old account"
                )

            # A live lease means a submission may be on its way to the old
            # account. A lease whose TTL elapsed without a release is worse, not
            # better: the outcome was never observed, so whether the order
            # reached the broker is unknown. Neither may be dropped silently by
            # a re-point.
            now = _utcnow_naive()
            leases = session.exec(
                select(LiveDeploymentSubmissionClaimModel.expires_at).where(
                    LiveDeploymentSubmissionClaimModel.deployment_id
                    == normalized_deployment
                )
            ).all()
            in_flight = sum(1 for expires_at in leases if expires_at > now)
            expired = len(leases) - in_flight
            if in_flight > 0:
                raise ValueError(
                    "Refusing to re-point a deployment with in-flight submissions; "
                    "drain them first"
                )
            if expired > 0 and not acknowledge_unreconciled:
                raise ValueError(
                    f"Refusing to re-point: {expired} submission lease(s) expired "
                    "without being released, so whether those orders reached the "
                    "old account is unknown. Verify the old account, then retry "
                    "with acknowledge_unreconciled=true"
                )
            if expired > 0:
                # The operator confirmed the old account was checked, so the
                # stale lease has served its purpose as evidence. Keeping it
                # would make every later control read the outcome as unknown.
                session.exec(
                    delete(LiveDeploymentSubmissionClaimModel).where(
                        (
                            LiveDeploymentSubmissionClaimModel.deployment_id
                            == normalized_deployment
                        )
                        & (LiveDeploymentSubmissionClaimModel.expires_at <= now)
                    )
                )

            record.account_id = normalized_account
            record.updated_at = _utcnow_naive()
            session.add(record)
            session.commit()
            session.refresh(record)
        except Exception:
            session.rollback()
            raise
    return record.to_live_deployment()


def record_live_control_audit(
    *,
    action: str,
    target_type: str,
    target_id: str,
    actor: str = "unknown",
    succeeded: bool = True,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append one state-changing live control to the audit trail.

    Written on the failure path as well as the success path, and deliberately
    never raises: an audit write that could abort the operation it is recording
    would be a worse failure than the missing record, so a failure here is logged
    and the caller carries on.
    """
    payload = {
        "id": str(uuid4()),
        "actor": str(actor or "unknown").strip() or "unknown",
        "action": str(action or "").strip(),
        "target_type": str(target_type or "").strip(),
        "target_id": str(target_id or "").strip(),
        "succeeded": bool(succeeded),
        "detail": dict(detail or {}),
    }
    try:
        init_db()
        with get_session() as session:
            session.add(
                LiveControlAuditModel(
                    id=payload["id"],
                    actor=payload["actor"],
                    action=payload["action"],
                    target_type=payload["target_type"],
                    target_id=payload["target_id"],
                    succeeded=payload["succeeded"],
                    detail_json=payload["detail"],
                )
            )
            session.commit()
    except Exception as exc:  # pragma: no cover - defensive
        logger.error(
            "Could not write the live control audit record; the change itself stands",
            extra={"data": {"action": payload["action"], "error": repr(exc)}},
        )
    return payload


def list_live_control_audit(
    *,
    limit: int = 100,
    target_id: str | None = None,
    action: str | None = None,
    created_after: datetime | None = None,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Most recent first. Read-only; there is no delete path on purpose.

    ``limit`` is capped at 1000 rows per page; callers needing a complete
    window must bound it with ``created_after`` and page with ``offset`` -
    the cap silently drops the oldest rows otherwise.
    """
    bounded = max(1, min(int(limit or 100), 1000))
    bounded_offset = max(0, int(offset or 0))
    init_db()
    with get_session() as session:
        statement = select(LiveControlAuditModel)
        if target_id:
            statement = statement.where(
                LiveControlAuditModel.target_id == str(target_id).strip()
            )
        if action is not None:
            statement = statement.where(
                LiveControlAuditModel.action == str(action).strip()
            )
        if created_after is not None:
            # ``created_at`` is stored naive UTC (``_utcnow_naive``).
            if created_after.tzinfo is not None:
                created_after = created_after.astimezone(timezone.utc).replace(
                    tzinfo=None
                )
            statement = statement.where(
                LiveControlAuditModel.created_at >= created_after
            )
        rows = session.exec(
            statement.order_by(
                LiveControlAuditModel.created_at.desc(),
                LiveControlAuditModel.id.desc(),
            )
            .offset(bounded_offset)
            .limit(bounded)
        ).all()
    return [
        {
            "id": row.id,
            "created_at": row.created_at.isoformat(),
            "actor": row.actor,
            "action": row.action,
            "target_type": row.target_type,
            "target_id": row.target_id,
            "succeeded": row.succeeded,
            "detail": row.detail_json or {},
        }
        for row in rows
    ]


def delete_live_deployment(deployment_id: str) -> bool:
    """Delete a deployment, refusing while signals or executions still reference it.

    It used to attempt the delete unconditionally, so any deployment with history raised a raw
    ``sqlite3.IntegrityError`` out of the ORM - the viewer turned that into a 500 after having
    already set the deployment PAUSED, leaving it stuck there. Deleting the signals as a cascade
    would have "worked", but it silently destroys the execution record of real trades, which is the
    one thing this database exists to keep.

    So the refusal is explicit and typed, the counts come with it, and the caller decides. Returns
    True when the row was deleted and False when it was already absent.
    """
    normalized_id = str(deployment_id or "").strip()
    if not normalized_id:
        return False
    init_db()
    with get_session() as session:
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        try:
            record = session.get(LiveDeploymentModel, normalized_id)
            if record is None:
                session.rollback()
                return False
            signal_count = int(
                session.exec(
                    select(func.count(LiveSignalModel.id)).where(
                        LiveSignalModel.deployment_id == normalized_id
                    )
                ).one()
                or 0
            )
            execution_count = int(
                session.exec(
                    select(func.count(LiveExecutionModel.id))
                    .join(
                        LiveSignalModel,
                        LiveExecutionModel.signal_id == LiveSignalModel.id,
                    )
                    .where(LiveSignalModel.deployment_id == normalized_id)
                ).one()
                or 0
            )
            if signal_count or execution_count:
                session.rollback()
                raise LiveDeploymentInUseError(
                    normalized_id,
                    signal_count=signal_count,
                    execution_count=execution_count,
                )
            session.delete(record)
            session.commit()
        except LiveDeploymentInUseError:
            raise
        except IntegrityError as exc:
            # A signal inserted between the count and the delete. The foreign key caught it, and the
            # caller gets the same typed refusal rather than a driver exception.
            session.rollback()
            raise LiveDeploymentInUseError(normalized_id) from exc
        except Exception:
            session.rollback()
            raise
    return True


def list_live_deployments_for_account(account_id: str) -> list[LiveDeploymentConfig]:
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(LiveDeploymentModel)
            .where(LiveDeploymentModel.account_id == account_id)
            .order_by(LiveDeploymentModel.created_at.desc(), LiveDeploymentModel.id.desc())
        ).all()
    return [row.to_live_deployment() for row in rows]


def list_live_balances(account_id: str) -> list[LiveBalanceRecord]:
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(LiveBalanceModel)
            .where(LiveBalanceModel.account_id == account_id)
            .order_by(LiveBalanceModel.timestamp.asc(), LiveBalanceModel.id.asc())
        ).all()
    return [row.to_live_balance() for row in rows]


def get_latest_live_balance(account_id: str) -> LiveBalanceRecord | None:
    normalized_account_id = str(account_id or "").strip()
    if not normalized_account_id:
        return None

    init_db()
    with get_session() as session:
        row = session.exec(
            select(LiveBalanceModel)
            .where(LiveBalanceModel.account_id == normalized_account_id)
            .order_by(LiveBalanceModel.timestamp.desc(), LiveBalanceModel.id.desc())
            .limit(1)
        ).first()
    if row is None:
        return None
    return row.to_live_balance()


_LATEST_BALANCES_ROW_BUDGET = 50


def get_latest_live_balances(account_ids: list[str]) -> dict[str, LiveBalanceRecord]:
    """Latest balance per account in one query (avoids N+1 polling access).

    Reads only the newest window of balance rows (`max(account_ids) *
    _LATEST_BALANCES_ROW_BUDGET`) instead of every historical row for the
    account, then keeps the first (newest) record per account. An account with
    no row inside the window still falls back to the per-account query path.
    """
    normalized_ids = sorted(
        {str(item or "").strip() for item in account_ids if str(item or "").strip()}
    )
    if not normalized_ids:
        return {}

    init_db()
    latest: dict[str, LiveBalanceRecord] = {}
    with get_session() as session:
        row_budget = max(len(normalized_ids) * _LATEST_BALANCES_ROW_BUDGET, 1)
        rows = session.exec(
            select(LiveBalanceModel)
            .where(LiveBalanceModel.account_id.in_(normalized_ids))
            .order_by(LiveBalanceModel.timestamp.desc(), LiveBalanceModel.id.desc())
            .limit(row_budget)
        ).all()

    for row in rows:
        record = row.to_live_balance()
        latest.setdefault(record.account_id, record)

    missing_ids = [account_id for account_id in normalized_ids if account_id not in latest]
    for account_id in missing_ids:
        record = get_latest_live_balance(account_id)
        if record is not None:
            latest[account_id] = record
    return latest


# ─── Loss circuit breaker (#301) ─────────────────────────────────────────────
#
# One row per scope in ``live_loss_breaker_state``. The observe/latch/reset
# helpers are deliberately dumb storage: threshold evaluation lives in
# ``live_runner.loss_breaker`` so this layer never decides whether trading is
# allowed. ``observe`` is the only writer of the equity series; its
# read-modify-write runs under a per-scope ``threading.Lock`` so the balance
# poll and an entry check observing the same scope from different worker
# threads cannot lose each other's update (a lost ``peak_equity`` update would
# understate drawdown; two first observations at once would raise
# ``IntegrityError`` on the primary key).

_OBSERVE_LOCKS_GUARD = threading.Lock()
_OBSERVE_LOCKS: dict[str, threading.Lock] = {}


def _loss_breaker_observe_lock(scope: str) -> threading.Lock:
    with _OBSERVE_LOCKS_GUARD:
        lock = _OBSERVE_LOCKS.get(scope)
        if lock is None:
            lock = threading.Lock()
            _OBSERVE_LOCKS[scope] = lock
        return lock


def _loss_breaker_utc_day(observed_at: datetime) -> str:
    """The UTC calendar day ``observed_at`` falls on, as ``YYYY-MM-DD``."""
    if observed_at.tzinfo is None:
        aware = observed_at.replace(tzinfo=timezone.utc)
    else:
        aware = observed_at
    return aware.astimezone(timezone.utc).date().isoformat()


def get_live_loss_breaker_state(scope: str) -> LiveLossBreakerRecord | None:
    normalized_scope = str(scope or "").strip()
    if not normalized_scope:
        return None
    init_db()
    with get_session() as session:
        row = session.get(LiveLossBreakerStateModel, normalized_scope)
    return row.to_record() if row is not None else None


def list_live_loss_breaker_states(
    account_id: str | None = None,
) -> list[LiveLossBreakerRecord]:
    init_db()
    with get_session() as session:
        statement = select(LiveLossBreakerStateModel).order_by(
            LiveLossBreakerStateModel.scope.asc()
        )
        if account_id is not None:
            statement = statement.where(
                LiveLossBreakerStateModel.account_id == str(account_id)
            )
        rows = session.exec(statement).all()
    return [row.to_record() for row in rows]


def _apply_loss_breaker_observation(
    row: LiveLossBreakerStateModel,
    *,
    equity_value: float,
    utc_day: str,
    observed_naive: datetime,
    anchor_value: float | None,
) -> None:
    """Apply one equity observation to an existing breaker ``row``.

    UTC day boundary: the daily breaker resets automatically. The new day's
    baseline is the equity last seen before the boundary, not this
    observation - a gap across midnight is a loss of the new day, not its
    starting capital. ``equity_anchor`` is write-once: it is filled only
    while the row's anchor is NULL, so the scope's equity series moves only
    with the deployment's own P&L afterwards.
    """
    if row.utc_day != utc_day:
        row.utc_day = utc_day
        row.day_start_equity = (
            float(row.last_equity) if row.last_equity is not None else equity_value
        )
        row.daily_breached = False
    if row.equity_anchor is None and anchor_value is not None:
        row.equity_anchor = anchor_value
    row.peak_equity = max(float(row.peak_equity), equity_value)
    row.last_equity = equity_value
    row.last_observed_at = observed_naive
    row.updated_at = observed_naive


def _validate_loss_breaker_series(
    normalized_scope: str,
    equity_value: float,
    anchor_value: float | None,
    *,
    equity_raw: object,
    anchor_raw: object,
) -> None:
    """Refuse a non-finite equity/anchor or an anchor on an account scope."""
    if not math.isfinite(equity_value):
        raise ValueError(f"loss breaker equity must be finite, got {equity_raw!r}")
    if anchor_value is not None and not math.isfinite(anchor_value):
        raise ValueError(
            f"loss breaker equity anchor must be finite, got {anchor_raw!r}"
        )
    if anchor_value is not None and normalized_scope.startswith("account:"):
        raise ValueError(
            "account scopes never carry an equity anchor; "
            f"got one for {normalized_scope!r}"
        )


def _observe_live_loss_breaker_row(
    normalized_scope: str,
    normalized_account: str,
    observed_at: datetime,
    resolve_series: Callable[
        [LiveLossBreakerRecord | None], tuple[float, float | None]
    ],
) -> LiveLossBreakerRecord:
    """One atomic equity-series write for ``normalized_scope``.

    ``resolve_series`` is invoked INSIDE the write transaction with the
    scope's current record (``None`` when it has no row yet) and returns
    ``(equity, equity_anchor_to_persist)``. Because the row read, the series
    computation and the write share one ``BEGIN IMMEDIATE`` transaction, a
    concurrent writer (the ``re-anchor`` CLI in another process) cannot land
    between the anchor read and the series write - the deployment scope's
    equity is always computed from the anchor that is actually stored.
    """
    observed_naive = _naive_utc(observed_at)
    utc_day = _loss_breaker_utc_day(observed_at)

    init_db()
    with _loss_breaker_observe_lock(normalized_scope), get_session() as session:
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        try:
            row = session.get(LiveLossBreakerStateModel, normalized_scope)
            prior = row.to_record() if row is not None else None
            equity_raw, anchor_raw = resolve_series(prior)
            equity_value = float(equity_raw)
            anchor_value = (
                float(anchor_raw) if anchor_raw is not None else None
            )
            _validate_loss_breaker_series(
                normalized_scope,
                equity_value,
                anchor_value,
                equity_raw=equity_raw,
                anchor_raw=anchor_raw,
            )
            if row is None:
                row = LiveLossBreakerStateModel(
                    scope=normalized_scope,
                    account_id=normalized_account,
                    utc_day=utc_day,
                    day_start_equity=equity_value,
                    peak_equity=equity_value,
                    daily_breached=False,
                    drawdown_breached=False,
                    last_equity=equity_value,
                    last_observed_at=observed_naive,
                    equity_anchor=anchor_value,
                    breach_detail_json=None,
                    updated_at=observed_naive,
                )
                session.add(row)
            else:
                if (
                    normalized_scope.startswith("deployment:")
                    and row.account_id != normalized_account
                ):
                    # The deployment was re-pointed at another account: the
                    # row follows it, so the old account's scope list (and
                    # its re-anchor P&L total) stops counting a deployment
                    # that no longer trades there.
                    row.account_id = normalized_account
                _apply_loss_breaker_observation(
                    row,
                    equity_value=equity_value,
                    utc_day=utc_day,
                    observed_naive=observed_naive,
                    anchor_value=anchor_value,
                )
            session.add(row)
            session.commit()
            session.refresh(row)
            return row.to_record()
        except Exception:
            session.rollback()
            raise


def observe_live_loss_breaker_series(
    scope: str,
    account_id: str,
    observed_at: datetime,
    resolve_series: Callable[
        [LiveLossBreakerRecord | None], tuple[float, float | None]
    ],
) -> LiveLossBreakerRecord:
    """Observe ``scope`` with its equity computed inside the write transaction.

    ``resolve_series`` receives the scope's current record (``None`` when it
    has no row yet) and returns ``(equity, equity_anchor_to_persist)``; it
    runs after ``BEGIN IMMEDIATE``, so the anchor it reads and the series it
    writes are one atomic step. Deployment scopes use this: their equity is
    ``equity_anchor + own P&L``, and computing it from a separately-read
    anchor would let a concurrent ``re-anchor`` overwrite the series with a
    stale-anchor value.
    """
    normalized_scope = str(scope or "").strip()
    normalized_account = str(account_id or "").strip()
    if not normalized_scope or not normalized_account:
        raise ValueError(
            "observe_live_loss_breaker_series requires a scope and an account_id"
        )
    return _observe_live_loss_breaker_row(
        normalized_scope, normalized_account, observed_at, resolve_series
    )


def observe_live_loss_breaker(
    scope: str,
    account_id: str,
    equity: float,
    observed_at: datetime,
    *,
    equity_anchor: float | None = None,
) -> LiveLossBreakerRecord:
    """Record one equity observation for ``scope`` and return the new state.

    First observation of a UTC day re-bases ``day_start_equity`` to the last
    equity observed before the boundary (the closest available estimate of
    start-of-day equity - it also captures an overnight gap a fresh baseline
    would hide) and clears the daily latch; with no earlier observation the
    current equity is the baseline. ``peak_equity`` only ever rises here - it
    is re-based solely by ``reset_live_loss_breaker_drawdown``. Breach flags
    are not evaluated here; ``latch_live_loss_breaker_breach`` owns them.

    A scope's first-ever observation always seeds ``day_start_equity`` and
    ``peak_equity`` from THAT observation - never from another scope's
    baseline. A deployment scope observes a synthetic equity on a different
    basis than the account scope, so inheriting the account row's baseline
    would trip a brand-new deployment instantly (or hide its first-day
    losses).

    ``equity_anchor`` is the deployment scope's anchored base (the scope's
    equity with its own P&L removed; see ``LiveLossBreakerRecord``). It is
    written only while the row's anchor is NULL - the first anchored
    observation fixes it and ``observe`` never rewrites it, so the scope's
    equity series moves only with the deployment's own P&L afterwards.
    ``reset_live_loss_breaker_drawdown`` is the only other writer.

    Scopes whose equity must be computed from the stored row (deployment
    scopes: ``anchor + own P&L``) must use
    :func:`observe_live_loss_breaker_series` instead, so the anchor read and
    the series write stay inside one transaction.
    """
    normalized_scope = str(scope or "").strip()
    normalized_account = str(account_id or "").strip()
    if not normalized_scope or not normalized_account:
        raise ValueError("observe_live_loss_breaker requires a scope and an account_id")
    equity_value = float(equity)
    if not math.isfinite(equity_value):
        raise ValueError(f"loss breaker equity must be finite, got {equity!r}")
    anchor_value = (
        float(equity_anchor) if equity_anchor is not None else None
    )
    if anchor_value is not None and not math.isfinite(anchor_value):
        raise ValueError(
            f"loss breaker equity anchor must be finite, got {equity_anchor!r}"
        )
    if anchor_value is not None and normalized_scope.startswith("account:"):
        raise ValueError(
            "account scopes never carry an equity anchor; "
            f"got one for {normalized_scope!r}"
        )
    return _observe_live_loss_breaker_row(
        normalized_scope,
        normalized_account,
        observed_at,
        lambda _record: (equity_value, anchor_value),
    )


def latch_live_loss_breaker_breach(
    scope: str,
    kind: str,
    detail: dict[str, Any],
    latched_at: datetime,
) -> bool:
    """Set the ``daily``/``drawdown`` latch on ``scope``; True when it transitions.

    The return value is what the caller alerts on: a scope already latched for
    that kind reports False so a standing breach alerts once per episode, not
    once per observation.
    """
    normalized_scope = str(scope or "").strip()
    if not normalized_scope:
        raise ValueError("latch_live_loss_breaker_breach requires a scope")
    if kind not in {"daily", "drawdown"}:
        raise ValueError(f"unknown loss breaker breach kind {kind!r}")
    latched_naive = _naive_utc(latched_at)

    init_db()
    with get_session() as session:
        row = session.get(LiveLossBreakerStateModel, normalized_scope)
        if row is None:
            raise KeyError(f"no loss breaker state for scope {normalized_scope!r}")
        flag = "daily_breached" if kind == "daily" else "drawdown_breached"
        already = bool(getattr(row, flag))
        setattr(row, flag, True)
        row.breach_detail_json = dict(detail)
        row.updated_at = latched_naive
        session.add(row)
        session.commit()
        return not already


def reset_live_loss_breaker_drawdown(
    scope: str,
    equity: float,
    reset_at: datetime,
) -> LiveLossBreakerRecord | None:
    """Operator reset of the drawdown breaker: clear the latch, re-base the peak.

    ``peak_equity`` is set to the current equity, not kept: the drawdown
    breaker measures from the peak, so a reset that kept the old high-water
    mark would re-trip on the very next observation. Returns ``None`` when the
    scope has no state row.

    A deployment scope's ``equity_anchor`` shifts by the same delta so the
    synthetic equity series (``equity_anchor + own P&L``) continues from the
    re-based equity instead of jumping back to the pre-reset anchor. Account
    scopes never carry an anchor, so this is a no-op for them.
    """
    normalized_scope = str(scope or "").strip()
    if not normalized_scope:
        raise ValueError("reset_live_loss_breaker_drawdown requires a scope")
    equity_value = float(equity)
    if not math.isfinite(equity_value):
        raise ValueError(f"loss breaker equity must be finite, got {equity!r}")
    reset_naive = _naive_utc(reset_at)

    init_db()
    with get_session() as session:
        row = session.get(LiveLossBreakerStateModel, normalized_scope)
        if row is None:
            return None
        previous_equity = (
            float(row.last_equity) if row.last_equity is not None else None
        )
        row.drawdown_breached = False
        row.peak_equity = equity_value
        row.last_equity = equity_value
        if row.equity_anchor is not None and previous_equity is not None:
            row.equity_anchor = float(row.equity_anchor) + (
                equity_value - previous_equity
            )
        row.last_observed_at = reset_naive
        row.updated_at = reset_naive
        session.add(row)
        session.commit()
        session.refresh(row)
        return row.to_record()


def reanchor_live_loss_breaker_deployment(
    scope: str,
    *,
    equity_anchor: float,
    reanchored_at: datetime,
    account_id: str,
) -> LiveLossBreakerRecord | None:
    """Operator re-anchor of a deployment scope's ``equity_anchor``.

    Sets ``equity_anchor`` to ``equity_anchor`` (the CURRENT residual -
    account equity minus the sum of all deployment P&L on the account) and
    moves ``last_equity`` to ``equity_anchor + own P&L``, where own P&L is
    ``last_equity - old equity_anchor`` read from the SAME row inside the
    write transaction when the row is already on ``account_id`` (a re-pointed
    row that has not been observed on the new account contributes 0 - its
    stored P&L belongs to the old account's residual basis), shifting
    ``day_start_equity`` and ``peak_equity`` by the same delta so no breaker
    fraction jumps. Existing breach latches are kept: re-anchoring fixes the
    measurement basis (after e.g. a large
    deposit/withdrawal or an account repoint); it does not clear a trip.
    ``account_id`` is the deployment's CURRENT account: the row's
    ``account_id`` is rewritten to it, so a re-pointed deployment's scope
    list and re-anchor P&L total follow the account it actually trades on.

    Deployment scopes only - account scopes never carry an anchor, so they
    are refused. ``last_observed_at`` is left alone: a re-anchor is not a
    market observation. Returns ``None`` when the scope has no state row.
    """
    normalized_scope = str(scope or "").strip()
    if not normalized_scope:
        raise ValueError("reanchor_live_loss_breaker_deployment requires a scope")
    kind, _, _ = normalized_scope.partition(":")
    if kind != "deployment":
        raise ValueError(
            "re-anchor applies to deployment scopes only, got "
            f"{normalized_scope!r}"
        )
    normalized_account = str(account_id or "").strip()
    if not normalized_account:
        raise ValueError(
            "reanchor_live_loss_breaker_deployment requires the deployment's "
            "current account_id"
        )
    anchor_value = float(equity_anchor)
    if not math.isfinite(anchor_value):
        raise ValueError(
            f"loss breaker equity anchor must be finite, got {equity_anchor!r}"
        )
    reanchored_naive = _naive_utc(reanchored_at)

    init_db()
    with _loss_breaker_observe_lock(normalized_scope), get_session() as session:
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        try:
            row = session.get(LiveLossBreakerStateModel, normalized_scope)
            if row is None:
                return None
            if row.last_equity is None:
                raise ValueError(
                    f"loss breaker scope {normalized_scope!r} has no last "
                    "observed equity; there is no series to re-anchor"
                )
            own_pnl = (
                float(row.last_equity) - float(row.equity_anchor)
                if (
                    row.account_id == normalized_account
                    and row.equity_anchor is not None
                )
                else 0.0
            )
            equity_value = anchor_value + own_pnl
            if not math.isfinite(equity_value):
                raise ValueError(
                    "loss breaker scope equity must be finite, got "
                    f"{equity_value!r}"
                )
            delta = equity_value - float(row.last_equity)
            row.equity_anchor = anchor_value
            row.account_id = normalized_account
            row.day_start_equity = float(row.day_start_equity) + delta
            row.peak_equity = float(row.peak_equity) + delta
            row.last_equity = equity_value
            row.updated_at = reanchored_naive
            session.add(row)
            session.commit()
            session.refresh(row)
            return row.to_record()
        except Exception:
            session.rollback()
            raise


# ─── Deployment trading flows (loss breaker, #301) ────────────────────────────
#
# The deployment loss-breaker scope cannot read a "deployment equity" from the
# broker: positions on a netted account belong to the account, not to a
# deployment. What the platform does have is the persisted fill ledger - every
# execution knows its deployment, symbol, side, quantity, price and commission.
# From it a deployment's trading P&L (realized AND unrealized, in account
# currency once marked with the current quote and pip value) is computable:
#
#     pnl = pip_value * (cash + net_qty * price_now) - commission
#
# where ``cash`` is net cash paid (negative) or received (positive) in
# qty x price units and ``net_qty`` the signed open quantity. This section only
# aggregates the ledger; marking to market and the breaker math live in
# ``live_runner.loss_breaker``.

#: ``actual_price_observed`` verdicts a fill's price may be trusted for P&L.
#: ``derived`` is the reconcile remainder's estimate - the best available and
#: excluding it would make every deployment that ever needed a reconcile
#: unmeasurable. ``sent_bad``/``absent``/``derived_unavailable`` and a
#: non-positive price are not a price. A NULL verdict is a row written before
#: the column existed; its ``actual_price`` was still recorded, so it counts
#: when positive.
_TRUSTED_FILL_PRICE_OBSERVED = ("observed", "derived")


def get_account_deployment_trading_flows(
    account_id: str,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Per-deployment, per-symbol trading flows for one account's breaker scopes.

    Returns ``{deployment_id: {symbol: flow}}`` where ``flow`` holds:

    * ``net_qty`` - signed filled quantity (buy ``+``, sell ``-``);
    * ``cash`` - ``-sum(sign * qty * actual_price)`` in qty x price units:
      net cash paid (negative) or received (positive);
    * ``commission`` - summed per-fill commission in account currency.
      KNOWN APPROXIMATION: a NULL commission is summed as 0. Alpaca crypto
      fees stay NULL until the CFEE backfill lands (about two days), so a
      crypto deployment's P&L is overstated by those fees until then.
      Failing closed instead would stop crypto deployments for days after
      each fill, so the runbook documents this as accepted;
    * ``unpriced_fills`` - fills whose ``actual_price`` cannot be trusted
      (see ``_TRUSTED_FILL_PRICE_OBSERVED``). Any non-zero count means the
      deployment's P&L cannot be computed exactly and the caller must fail
      closed rather than mark to market on a partial ledger.

    Every deployment on the account is covered whatever its status - a stopped
    deployment's ledger still describes positions at the broker. Deployments
    without fills are absent (their P&L is 0). Fails closed on a stored action
    other than buy/sell, like the quantity ledger.
    """
    normalized_account = str(account_id or "").strip()
    if not normalized_account:
        raise ValueError("An account id is required for deployment trading flows")
    trusted = or_(
        LiveExecutionModel.actual_price_observed.is_(None),
        LiveExecutionModel.actual_price_observed.in_(_TRUSTED_FILL_PRICE_OBSERVED),
    )
    priced = and_(
        LiveExecutionModel.actual_price > 0,
        trusted,
    )
    unpriced = ~priced
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(
                LiveSignalModel.deployment_id,
                func.upper(LiveSignalModel.symbol),
                LiveSignalModel.action,
                func.sum(LiveExecutionModel.filled_qty),
                func.sum(LiveExecutionModel.filled_qty * LiveExecutionModel.actual_price),
                func.sum(func.coalesce(LiveExecutionModel.commission, 0.0)),
                func.sum(case((unpriced, 1), else_=0)),
            )
            .join(LiveExecutionModel, LiveExecutionModel.signal_id == LiveSignalModel.id)
            .join(LiveDeploymentModel, LiveDeploymentModel.id == LiveSignalModel.deployment_id)
            .where(LiveDeploymentModel.account_id == normalized_account)
            .group_by(
                LiveSignalModel.deployment_id,
                func.upper(LiveSignalModel.symbol),
                LiveSignalModel.action,
            )
        ).all()
    flows: dict[str, dict[str, dict[str, Any]]] = {}
    for deployment_id, symbol, action, qty, qty_price, commission, unpriced_count in rows:
        normalized_action = str(action or "").strip().lower()
        quantity = float(qty or 0.0)
        qty_at_price = float(qty_price or 0.0)
        if normalized_action == "buy":
            sign = 1.0
        elif normalized_action == "sell":
            sign = -1.0
        else:
            raise ValueError(
                f"Live signal action {action!r} for deployment {deployment_id} "
                f"({symbol}) has no known position sign; the deployment loss "
                "breaker cannot compute its P&L."
            )
        dep = flows.setdefault(str(deployment_id), {})
        flow = dep.setdefault(
            str(symbol),
            {"net_qty": 0.0, "cash": 0.0, "commission": 0.0, "unpriced_fills": 0},
        )
        flow["net_qty"] += sign * quantity
        flow["cash"] += -sign * qty_at_price
        flow["commission"] += float(commission or 0.0)
        flow["unpriced_fills"] += int(unpriced_count or 0)
    return flows


#: ``live_control_audit.action`` written when a broker-side close could not be
#: attributed to one deployment's ledger (#144; the writer lands with #277).
#: The loss breaker treats any such row on the account as "the fill ledger may
#: be incomplete" and fails deployment scopes closed - a stale ledger P&L
#: would otherwise move every OTHER deployment's synthetic equity.
LEDGER_RECONCILIATION_AUDIT_ACTION = "ledger_reconciliation_required"

#: ``live_control_audit.action`` written by the operator resolution path
#: (``scripts.live_loss_breaker resolve-ledger-flag``): an operator has
#: reconciled the flagged ``account:symbol`` by hand. A flag counts as
#: UNRESOLVED only while it is newer than the latest resolution for the same
#: ``account:symbol`` - audit rows are append-only, so "resolved" can never
#: delete the flag, only supersede it.
LEDGER_RECONCILIATION_RESOLVED_AUDIT_ACTION = "ledger_reconciliation_resolved"


def _ledger_flag_account_like(account_id: str) -> str:
    """The LIKE pattern matching ``<account_id>:*`` audit target ids.

    The trailing colon keeps ``acc-1`` from matching ``acc-10:SYM``.
    """
    escaped_account = (
        str(account_id).replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )
    return f"{escaped_account}:%"


def _latest_audit_timestamps_by_target(
    session: Session, action: str, like_pattern: str
) -> dict[str, Any]:
    """``{target_id: max(created_at)}`` for one audit action on an account."""
    rows = session.exec(
        select(
            LiveControlAuditModel.target_id,
            func.max(LiveControlAuditModel.created_at),
        )
        .where(LiveControlAuditModel.action == action)
        .where(LiveControlAuditModel.target_id.like(like_pattern, escape="\\"))
        .group_by(LiveControlAuditModel.target_id)
    ).all()
    return {str(target_id): created_at for target_id, created_at in rows}


def list_unresolved_ledger_reconciliation_flags(account_id: str) -> list[str]:
    """The ``<account_id>:<SYMBOL>`` targets with an UNRESOLVED flag.

    ``flag_live_ledger_reconciliation`` (#277) writes one audit row per
    ``account:symbol`` whose broker position the persisted fill ledger cannot
    explain. A flag is unresolved while it is newer than the latest
    ``ledger_reconciliation_resolved`` row for the SAME target: the operator
    resolution command writes those, and a NEW flag after a resolution flags
    the target again. ``target_id`` is ``<account_id>:<SYMBOL>``; the LIKE
    pattern's trailing colon keeps ``acc-1`` from matching ``acc-10:SYM``.
    """
    normalized_account = str(account_id or "").strip()
    if not normalized_account:
        return []
    like_pattern = _ledger_flag_account_like(normalized_account)
    init_db()
    with get_session() as session:
        flagged = _latest_audit_timestamps_by_target(
            session, LEDGER_RECONCILIATION_AUDIT_ACTION, like_pattern
        )
        if not flagged:
            return []
        resolved = _latest_audit_timestamps_by_target(
            session, LEDGER_RECONCILIATION_RESOLVED_AUDIT_ACTION, like_pattern
        )
    return sorted(
        target_id
        for target_id, flagged_at in flagged.items()
        if target_id not in resolved
        or flagged_at is None
        or resolved[target_id] is None
        or flagged_at > resolved[target_id]
    )


def account_has_ledger_reconciliation_flags(account_id: str) -> bool:
    """Whether ``account_id`` has any UNRESOLVED ledger-reconciliation flag.

    See :func:`list_unresolved_ledger_reconciliation_flags`: ANY unresolved
    row means the ledger may be missing fills and deployment P&L derived from
    it is not trustworthy.
    """
    return bool(list_unresolved_ledger_reconciliation_flags(account_id))


def list_outstanding_ledger_flag_details(
    account_id: str, symbol: str
) -> list[dict[str, Any]]:
    """``detail`` payloads of the flag rows still outstanding on one target.

    "Outstanding" means newer than the latest
    ``ledger_reconciliation_resolved`` row for the SAME ``account:symbol`` -
    exactly the set :func:`list_unresolved_ledger_reconciliation_flags`
    counts as live, but with the per-flag payloads the bot needs to decide
    whether a booking may supersede them. Empty means the target is already
    resolved (or was never flagged).
    """
    normalized_account = str(account_id or "").strip()
    normalized_symbol = str(symbol or "").strip().upper()
    if not normalized_account or not normalized_symbol:
        return []
    target_id = f"{normalized_account}:{normalized_symbol}"
    init_db()
    with get_session() as session:
        resolved_at = session.exec(
            select(func.max(LiveControlAuditModel.created_at)).where(
                LiveControlAuditModel.action
                == LEDGER_RECONCILIATION_RESOLVED_AUDIT_ACTION,
                LiveControlAuditModel.target_id == target_id,
            )
        ).first()
        query = select(LiveControlAuditModel.detail_json).where(
            LiveControlAuditModel.action == LEDGER_RECONCILIATION_AUDIT_ACTION,
            LiveControlAuditModel.target_id == target_id,
        )
        if resolved_at is not None:
            query = query.where(LiveControlAuditModel.created_at > resolved_at)
        rows = session.exec(query).all()
    return [dict(detail) for detail in rows if isinstance(detail, dict)]


def resolve_ledger_reconciliation_flag(
    *,
    account_id: str,
    symbol: str,
    actor: str = "operator",
    note: str = "",
) -> dict[str, Any]:
    """Record the operator resolution of one ``account:symbol`` flag.

    Writes a ``ledger_reconciliation_resolved`` audit row against the same
    ``account:symbol`` target the flag used, so the flag stops counting as
    unresolved (it is newer-than-resolution that keeps it live - see
    :func:`list_unresolved_ledger_reconciliation_flags`). The flag row itself
    is never touched: the audit trail stays append-only. Never raises - the
    audit writer logs and returns its payload either way.
    """
    normalized_account = str(account_id or "").strip()
    normalized_symbol = str(symbol or "").strip().upper()
    if not normalized_account or not normalized_symbol:
        raise ValueError("resolve_ledger_reconciliation_flag requires account and symbol")
    return record_live_control_audit(
        action=LEDGER_RECONCILIATION_RESOLVED_AUDIT_ACTION,
        target_type="account_symbol",
        target_id=f"{normalized_account}:{normalized_symbol}",
        actor=actor,
        detail={
            "account_id": normalized_account,
            "symbol": normalized_symbol,
            "note": str(note or ""),
        },
    )


def list_untrusted_fill_references(
    account_id: str, *, limit: int = 20
) -> list[dict[str, Any]]:
    """Identities of the account's fills whose price cannot be trusted.

    The counterpart of ``unpriced_fills`` in
    :func:`get_account_deployment_trading_flows` for alerting: the aggregate
    only counts them, this names them so an operator can find and repair the
    rows. Same trust rule (``_TRUSTED_FILL_PRICE_OBSERVED`` + positive price).
    """
    normalized_account = str(account_id or "").strip()
    if not normalized_account:
        return []
    trusted = or_(
        LiveExecutionModel.actual_price_observed.is_(None),
        LiveExecutionModel.actual_price_observed.in_(_TRUSTED_FILL_PRICE_OBSERVED),
    )
    priced = and_(
        LiveExecutionModel.actual_price > 0,
        trusted,
    )
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(
                LiveSignalModel.deployment_id,
                LiveExecutionModel.id,
                func.upper(LiveSignalModel.symbol),
                LiveSignalModel.action,
                LiveExecutionModel.filled_qty,
                LiveExecutionModel.actual_price,
                LiveExecutionModel.actual_price_observed,
                LiveExecutionModel.broker_order_id,
                LiveExecutionModel.timestamp,
            )
            .join(LiveExecutionModel, LiveExecutionModel.signal_id == LiveSignalModel.id)
            .join(LiveDeploymentModel, LiveDeploymentModel.id == LiveSignalModel.deployment_id)
            .where(LiveDeploymentModel.account_id == normalized_account)
            .where(~priced)
            .order_by(LiveExecutionModel.timestamp.desc())
            .limit(max(1, int(limit)))
        ).all()
    return [
        {
            "execution_id": str(row[1]),
            "deployment_id": str(row[0]),
            "symbol": str(row[2]),
            "action": str(row[3] or ""),
            "filled_qty": float(row[4] or 0.0),
            "actual_price": float(row[5] or 0.0),
            "actual_price_observed": row[6],
            "broker_order_id": str(row[7] or ""),
            "timestamp": row[8].isoformat() if row[8] else None,
        }
        for row in rows
    ]


def list_live_signal_executions_for_deployments(
    deployment_ids: list[str],
) -> list[dict[str, Any]]:
    normalized_ids = sorted({item.strip() for item in deployment_ids if item and item.strip()})
    if not normalized_ids:
        return []

    init_db()
    with get_session() as session:
        rows = session.exec(
            select(LiveSignalModel, LiveExecutionModel)
            .join(LiveExecutionModel, LiveExecutionModel.signal_id == LiveSignalModel.id)
            .where(LiveSignalModel.deployment_id.in_(normalized_ids))
            .order_by(LiveExecutionModel.timestamp.desc(), LiveExecutionModel.id.desc())
        ).all()

    return _serialize_live_signal_execution_rows(rows)


def _bounded_query_limit(
    raw_limit: Any, *, default: int, maximum: int
) -> int:
    try:
        return max(1, min(int(raw_limit), maximum))
    except (TypeError, ValueError):
        return default


def _latest_executions_by_signal(
    execution_rows: list[LiveExecutionModel],
) -> dict[str, LiveExecutionModel]:
    latest_execution_by_signal: dict[str, LiveExecutionModel] = {}
    for execution in execution_rows:
        signal_id = str(execution.signal_id)
        if signal_id not in latest_execution_by_signal:
            latest_execution_by_signal[signal_id] = execution
    return latest_execution_by_signal


def _live_signal_deployment_base_fields(
    signal: LiveSignalModel,
) -> dict[str, Any]:
    return {
        "signal_id": str(signal.id),
        "deployment_id": str(signal.deployment_id),
        "symbol": str(signal.symbol or ""),
        "action": str(signal.action or ""),
        "source": str(signal.source or "internal"),
        "theoretical_price": float(signal.theoretical_price or 0.0),
        "signal_timestamp": signal.timestamp,
        "signal_metadata": signal.metadata_json or {},
    }


def _live_signal_deployment_execution_fields(
    execution: LiveExecutionModel | None,
) -> dict[str, Any]:
    return {
        "execution_id": str(execution.id) if execution is not None else None,
        "execution_timestamp": (
            execution.timestamp if execution is not None else None
        ),
        "actual_price": _optional_execution_price(execution),
        "actual_price_observed": (
            execution.actual_price_observed if execution is not None else None
        ),
        "filled_qty": (
            float(execution.filled_qty or 0.0) if execution is not None else None
        ),
        # NULL stays None: an unknown fee is not a zero fee (#124).
        "commission": _optional_commission(execution),
        "broker_order_id": (
            str(execution.broker_order_id or "") if execution is not None else None
        ),
    }


def _live_signal_deployment_payload(
    signal_rows: list[LiveSignalModel],
    latest_execution_by_signal: dict[str, LiveExecutionModel],
) -> list[dict[str, Any]]:
    payload: list[dict[str, Any]] = []
    for signal in signal_rows:
        execution = latest_execution_by_signal.get(str(signal.id))
        entry = _live_signal_deployment_base_fields(signal)
        entry.update(_live_signal_deployment_execution_fields(execution))
        payload.append(entry)
    return payload


def list_live_signals_for_deployments(
    deployment_ids: list[str],
    *,
    limit: int = 200,
) -> list[dict[str, Any]]:
    normalized_ids = sorted({item.strip() for item in deployment_ids if item and item.strip()})
    if not normalized_ids:
        return []

    bounded_limit = _bounded_query_limit(limit, default=200, maximum=1000)

    init_db()
    with get_session() as session:
        signal_rows = session.exec(
            select(LiveSignalModel)
            .where(LiveSignalModel.deployment_id.in_(normalized_ids))
            .order_by(LiveSignalModel.timestamp.desc(), LiveSignalModel.id.desc())
            .limit(bounded_limit)
        ).all()
        if not signal_rows:
            return []

        signal_ids = [str(row.id) for row in signal_rows]
        execution_rows = session.exec(
            select(LiveExecutionModel)
            .where(LiveExecutionModel.signal_id.in_(signal_ids))
            .order_by(LiveExecutionModel.timestamp.desc(), LiveExecutionModel.id.desc())
        ).all()

    latest_execution_by_signal = _latest_executions_by_signal(execution_rows)
    return _live_signal_deployment_payload(signal_rows, latest_execution_by_signal)


def _normalized_replay_deployment_ids(
    deployment_ids: list[str] | None,
) -> list[str]:
    return sorted(
        {str(item).strip() for item in (deployment_ids or []) if str(item).strip()}
    )


def _validate_replay_source(source: str | None) -> str:
    normalized_source = str(source or "").strip().lower()
    if normalized_source and (
        normalized_source != "internal" and not normalized_source.startswith("discord")
    ):
        raise ValueError(f"Invalid signal source '{source}'")
    return normalized_source


def _replay_signal_statement(
    normalized_ids: list[str],
    normalized_source: str,
    start: datetime | None,
    end: datetime | None,
) -> "SelectOfScalar[LiveSignalModel]":
    statement = select(LiveSignalModel).order_by(
        LiveSignalModel.timestamp.asc(),
        LiveSignalModel.id.asc(),
    )
    if normalized_ids:
        statement = statement.where(LiveSignalModel.deployment_id.in_(normalized_ids))
    if normalized_source == "internal":
        statement = statement.where(LiveSignalModel.source == "internal")
    elif normalized_source == "discord":
        statement = statement.where(
            or_(
                LiveSignalModel.source == "discord",
                LiveSignalModel.source.like("discord_%"),
            )
        )
    elif normalized_source:
        statement = statement.where(LiveSignalModel.source == normalized_source)
    if start is not None:
        statement = statement.where(LiveSignalModel.timestamp >= start)
    if end is not None:
        statement = statement.where(LiveSignalModel.timestamp <= end)
    return statement


def _replay_signal_payload(rows: list[LiveSignalModel]) -> list[dict[str, Any]]:
    payload: list[dict[str, Any]] = []
    for row in rows:
        metadata = dict(row.metadata_json or {})
        payload.append(
            {
                "signal_id": str(row.id),
                "deployment_id": str(row.deployment_id),
                "symbol": str(row.symbol or "").upper(),
                "action": str(row.action or "").lower(),
                "source": str(row.source or "internal").lower(),
                "timestamp": row.timestamp,
                "entry_price": float(row.theoretical_price or 0.0),
                "stop_loss": metadata.get("stop_loss"),
                "take_profit": metadata.get("take_profit"),
                "timeframe": str(metadata.get("timeframe") or ""),
                "metadata": metadata,
            }
        )
    return payload


def list_live_signals_for_replay(
    *,
    deployment_ids: list[str] | None = None,
    source: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int = 5000,
) -> list[dict[str, Any]]:
    normalized_ids = _normalized_replay_deployment_ids(deployment_ids)

    normalized_source = _validate_replay_source(source)

    bounded_limit = _bounded_query_limit(limit, default=5000, maximum=20000)

    init_db()
    with get_session() as session:
        statement = _replay_signal_statement(normalized_ids, normalized_source, start, end)
        rows = session.exec(statement.limit(bounded_limit)).all()

    return _replay_signal_payload(rows)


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


def _optional_execution_price(execution: LiveExecutionModel | None) -> float | None:
    """A row's price, or None when it is not a price (see `execution_price_is_usable`)."""
    if execution is None or not execution_price_is_usable(
        execution.actual_price, execution.actual_price_observed
    ):
        return None
    return float(execution.actual_price)


def _optional_commission(execution: LiveExecutionModel | None) -> float | None:
    """A row's commission, keeping NULL ("not known yet", #124) distinct from a known 0.0."""
    if execution is None or execution.commission is None:
        return None
    return float(execution.commission)


def _usable_quote_price(value: Any) -> float | None:
    """A quote-snapshot price as a usable number, or None (#134).

    Same rule as ``execution_price_is_usable`` applied to a quote side: only a
    finite, positive number counts. A missing or malformed snapshot value must
    read as "no snapshot", never as a quote at zero.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0.0 else None


def _live_slippage_decomposition(
    signal: LiveSignalModel,
    *,
    theoretical: float,
    actual: float | None,
) -> dict[str, Any]:
    """Split one fill's cost into signal delay, execution slippage and spread (#134).

    The legacy ``slippage``/``slippage_bps`` (``actual - theoretical``) mixes
    two different things: the market moving between the signal price and the
    quote at submit time (delay), and the fill landing away from that quote
    (execution). The spread is inside both. This decomposition separates them
    using the #125 quote snapshot persisted on the signal:

    * ``signal_delay_bps``: the same-side quote at submit vs the signal's
      theoretical price, in basis points of the theoretical price.
    * ``execution_slippage_bps``: the fill price vs that same-side quote.
    * ``spread_bps``: ``(ask - bid) / mid`` at submit - the quote width, a
      separate measure that is *not* additive to the other two.

    All three are **adverse-positive**: a positive value is a cost, for buys
    and sells alike (for a sell the direction is applied). Only
    ``signal_delay_bps + execution_slippage_bps`` reconstructs the
    adverse-positive total cost - ``slippage_bps`` for a buy,
    ``-slippage_bps`` for a sell under the legacy signed
    ``actual - theoretical`` convention. The spread sits *inside* both terms,
    so adding ``spread_bps`` would double-count it.
    Each is ``None`` independently when its inputs are missing -
    an unusable fill price hides only ``execution_slippage_bps``, and a signal
    with no quote snapshot hides all three and sets ``quote_snapshot_missing``.
    Exits never pass the entry quote gate, so a missing snapshot on an exit is
    expected rather than a gap: ``quote_snapshot_missing`` is ``None`` there.
    """
    bid = _usable_quote_price(signal.entry_quote_bid)
    ask = _usable_quote_price(signal.entry_quote_ask)
    quote_price = _usable_quote_price(signal.entry_quote_price)
    has_snapshot = bid is not None and ask is not None and quote_price is not None
    metadata = signal.metadata_json or {}
    is_exit = is_exit_only_signal_metadata(metadata) or str(
        metadata.get("signal_intent") or ""
    ) == "exit"
    result: dict[str, Any] = {
        "signal_delay_bps": None,
        "execution_slippage_bps": None,
        "spread_bps": None,
        "quote_snapshot_missing": (
            False if has_snapshot else (None if is_exit else True)
        ),
        "quote_bid": bid,
        "quote_ask": ask,
        "quote_price": quote_price,
        "quote_time": signal.entry_quote_time,
        "quote_source": signal.entry_quote_source,
    }
    if not has_snapshot:
        return result
    if ask < bid:
        # A crossed book is not a snapshot a model can decompose against; the
        # gate refuses these, so a persisted one is corrupt data, not a quote.
        result["quote_snapshot_missing"] = True
        result.update(
            {"quote_bid": None, "quote_ask": None, "quote_price": None}
        )
        return result
    mid = (bid + ask) / 2.0
    if mid > 0:
        result["spread_bps"] = ((ask - bid) / mid) * 10000.0
    if theoretical and math.isfinite(theoretical) and theoretical > 0:
        direction = 1.0 if str(signal.action or "").lower() == "buy" else -1.0
        result["signal_delay_bps"] = (
            direction * (quote_price - theoretical) / theoretical * 10000.0
        )
        if actual is not None:
            result["execution_slippage_bps"] = (
                direction * (actual - quote_price) / theoretical * 10000.0
            )
    return result


def _serialize_live_signal_execution_rows(rows: list[Any]) -> list[dict[str, Any]]:
    payload: list[dict[str, Any]] = []
    for signal, execution in rows:
        theoretical = float(signal.theoretical_price or 0.0)
        # An unusable price (#124, review of #143) is None, not 0.0: a 0.0 here would read as a
        # fill at zero and a slippage of -100%.
        actual = _optional_execution_price(execution)
        # #144: a broker-side close has no theoretical price of ours (the broker
        # decided the exit), so `actual - theoretical` is not a slippage - it would
        # read as the whole fill price. Report no slippage, never a fabricated one.
        broker_close = str(signal.source or "") == BROKER_CLOSE_SIGNAL_SOURCE
        slippage = (
            actual - theoretical
            if actual is not None and not broker_close
            else None
        )
        if slippage is None:
            slippage_bps = None
        else:
            slippage_bps = 0.0 if theoretical == 0 else (slippage / theoretical) * 10000.0
        payload.append(
            {
                "signal_id": signal.id,
                "execution_id": execution.id,
                "deployment_id": signal.deployment_id,
                "symbol": signal.symbol,
                "action": signal.action,
                "source": signal.source,
                "theoretical_price": theoretical,
                "actual_price": actual,
                "slippage": slippage,
                "slippage_bps": slippage_bps,
                **_live_slippage_decomposition(
                    signal, theoretical=theoretical, actual=actual
                ),
                "actual_price_observed": execution.actual_price_observed,
                "filled_qty": float(execution.filled_qty or 0.0),
                "requested_qty": (
                    float(execution.requested_qty)
                    if execution.requested_qty is not None
                    else None
                ),
                "order_type": execution.order_type,
                "commission": _optional_commission(execution),
                "signal_timestamp": signal.timestamp,
                "execution_timestamp": execution.timestamp,
                "producer_at": signal.producer_at,
                "message_received_at": signal.message_received_at,
                "order_submitted_at": signal.order_submitted_at,
                "broker_ack_at": signal.broker_ack_at,
                "broker_order_id": execution.broker_order_id,
                "signal_metadata": signal.metadata_json or {},
            }
        )
    return payload


def load_live_account_stats_inputs(
    account_id: str,
) -> tuple[list[LiveBalanceRecord], list[dict[str, Any]]]:
    normalized_account_id = str(account_id or "").strip()
    if not normalized_account_id:
        return [], []

    init_db()
    with get_session() as session:
        balance_rows = session.exec(
            select(LiveBalanceModel)
            .where(LiveBalanceModel.account_id == normalized_account_id)
            .order_by(LiveBalanceModel.timestamp.asc(), LiveBalanceModel.id.asc())
        ).all()

        deployment_rows = session.exec(
            select(LiveDeploymentModel)
            .where(LiveDeploymentModel.account_id == normalized_account_id)
            .order_by(LiveDeploymentModel.created_at.asc(), LiveDeploymentModel.id.asc())
        ).all()

        deployment_ids = {normalized_account_id}
        for deployment in deployment_rows:
            deployment_ids.add(str(deployment.id))
            strategy_name = str(deployment.strategy_name or "").strip()
            if strategy_name:
                deployment_ids.add(strategy_name)

        execution_rows: list[Any] = []
        if deployment_ids:
            execution_rows = session.exec(
                select(LiveSignalModel, LiveExecutionModel)
                .join(LiveExecutionModel, LiveExecutionModel.signal_id == LiveSignalModel.id)
                .where(LiveSignalModel.deployment_id.in_(sorted(deployment_ids)))
                .order_by(LiveExecutionModel.timestamp.asc(), LiveExecutionModel.id.asc())
            ).all()

    return (
        [row.to_live_balance() for row in balance_rows],
        _serialize_live_signal_execution_rows(execution_rows),
    )


def save_result_to_sqlite(result: BacktestResult) -> None:
    init_db()
    with get_session() as session:
        backtest_id = result.meta.id
        session.exec(delete(TradeRecord).where(TradeRecord.backtest_id == backtest_id))
        session.exec(delete(EquityPoint).where(EquityPoint.backtest_id == backtest_id))
        session.exec(delete(DrawingRecord).where(DrawingRecord.backtest_id == backtest_id))
        session.exec(delete(IndicatorRecord).where(IndicatorRecord.backtest_id == backtest_id))

        stored_data = dict(result.meta.data or {})
        stored_data["_backtest_config"] = {
            "risk_per_trade_pct": result.meta.risk_per_trade_pct,
            "max_position_exposure_pct": result.meta.max_position_exposure_pct,
            "max_leverage": result.meta.max_leverage,
            "modeling_resolution": result.meta.modeling_resolution,
            "signal_exit_fill": result.meta.signal_exit_fill,
            "allow_fallback_stop": result.meta.allow_fallback_stop,
            "reject_missing_stop": result.meta.reject_missing_stop,
            "require_explicit_column_roles": result.meta.require_explicit_column_roles,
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

        for trade in result.trades:
            exit_reason = trade.exit_reason
            if exit_reason is None and trade.exits:
                exit_reason = trade.exits[-1].reason
            session.add(
                TradeRecord(
                    backtest_id=backtest_id,
                    trade_nr=trade.id,
                    symbol=trade.symbol,
                    direction=trade.direction,
                    entry_time=trade.entry_time,
                    entry_price=trade.entry_price,
                    quantity=trade.quantity,
                    position_size=trade.position_size,
                    risk_amount=trade.risk_amount,
                    risk_percent=trade.risk_percent,
                    exits=[exit_item.to_dict() for exit_item in trade.exits],
                    pnl=trade.pnl,
                    pnl_pct=trade.pnl_pct,
                    fees=trade.fees,
                    net_pnl=trade.net_pnl,
                    r_multiple=trade.r_multiple,
                    mae=trade.mae,
                    mfe=trade.mfe,
                    holding_bars=trade.holding_bars,
                    exit_reason=exit_reason,
                    meta=trade.meta,
                    tags=trade.tags,
                )
            )

        for point in result.equity_curve:
            session.add(EquityPoint(backtest_id=backtest_id, time=point.time, equity=point.equity))

        for drawing in result.drawings:
            drawing_payload = dict(drawing)
            session.add(
                DrawingRecord(
                    backtest_id=backtest_id,
                    trade_nr=drawing_payload.get("trade_nr"),
                    type=str(drawing_payload.get("type", "")),
                    data=drawing_payload,
                )
            )

        for idx, indicator in enumerate(result.indicators):
            session.add(
                IndicatorRecord(
                    backtest_id=backtest_id,
                    series_nr=idx,
                    data=indicator.to_dict(),
                )
            )

        session.commit()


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
    """
    init_db()
    backtests_dir = DATA_DIR / "backtests"
    summary = {"migrated": 0, "skipped": 0, "failed": 0, "total": 0}

    if not backtests_dir.exists():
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

    for path in sorted(backtests_dir.glob("*.trades.json")):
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
            save_result_to_sqlite(result)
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
        rows = session.exec(
            select(BacktestRecord, trade_counts.c.trade_count)
            .outerjoin(trade_counts, trade_counts.c.backtest_id == BacktestRecord.id)
            .order_by(BacktestRecord.created_at.desc(), BacktestRecord.id.desc())
        ).all()

    payload: list[dict[str, Any]] = []
    for row in rows:
        backtest, trade_count = _extract_backtest_and_trade_count(row)
        if backtest is None:
            continue
        payload.append(_backtest_metadata_payload(backtest, trade_count))
    return payload


def list_backtest_fingerprint_rows() -> list[dict[str, Any]]:
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(BacktestRecord).order_by(BacktestRecord.created_at.desc(), BacktestRecord.id.desc())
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


def _validated_evidence_identifiers(
    *,
    component: str,
    flow_name: str,
    category: str,
) -> tuple[str, str, str]:
    """Validate and normalize the required evidence identifier fields."""
    normalized_component = str(component or "").strip()
    if not normalized_component:
        raise ValueError("component is required")
    normalized_flow_name = str(flow_name or "").strip()
    if not normalized_flow_name:
        raise ValueError("flow_name is required")
    normalized_category = str(category or "").strip().lower()
    if not normalized_category:
        raise ValueError("category is required")
    return normalized_component, normalized_flow_name, normalized_category


def _verification_evidence_run_record(
    session: Session,
    *,
    run_id: str,
    now_iso: str,
) -> VerificationEvidenceModel:
    """Load the existing evidence row for a run or create a fresh one."""
    existing = session.exec(
        select(VerificationEvidenceModel)
        .where(VerificationEvidenceModel.run_id == run_id)
        .limit(1)
    ).first()
    record = existing if isinstance(existing, VerificationEvidenceModel) else None
    if record is None:
        record = VerificationEvidenceModel(
            id=str(uuid4()),
            run_id=run_id,
            created_at=now_iso,
        )
    return record


def _verification_evidence_schedule(
    record: VerificationEvidenceModel,
    *,
    started_at: str | None,
    finished_at: str | None,
    duration_seconds: float | None,
    now_iso: str,
) -> tuple[str, str, float]:
    """Resolve started/finished timestamps and duration for an evidence upsert."""
    started_value = str(started_at or "").strip()
    if not started_value:
        started_value = str(record.started_at or "").strip() or now_iso
    finished_value = str(finished_at or "").strip()
    if not finished_value:
        finished_value = str(record.finished_at or "").strip() or now_iso

    safe_duration = _safe_duration_seconds(
        started_at=started_value,
        finished_at=finished_value,
        duration_seconds=duration_seconds,
    )
    if (
        duration_seconds is None
        and not str(started_at or "").strip()
        and not str(finished_at or "").strip()
        and record.duration_seconds is not None
    ):
        safe_duration = float(record.duration_seconds)
    return started_value, finished_value, safe_duration


def upsert_verification_evidence(
    *,
    component: str,
    flow_name: str,
    category: str,
    status: VerificationEvidenceStatus | str,
    started_at: str | None = None,
    finished_at: str | None = None,
    duration_seconds: float | None = None,
    git_sha: str | None = None,
    environment: str | None = None,
    mode: str | None = None,
    metadata: dict[str, Any] | None = None,
    error_summary: str | None = None,
    evidence_ref: str | None = None,
    manual_validation_required: bool = False,
    source: str = "",
    run_id: str | None = None,
) -> VerificationEvidenceRecord:
    normalized_component, normalized_flow_name, normalized_category = (
        _validated_evidence_identifiers(component=component, flow_name=flow_name, category=category)
    )

    status_value = status.value if isinstance(status, VerificationEvidenceStatus) else str(status)
    normalized_status = _normalize_evidence_status(status_value)
    now_iso = _now_iso()
    normalized_run_id = str(run_id or "").strip() or str(uuid4())
    normalized_metadata = dict(metadata or {})
    normalized_source = str(source or "").strip().lower()
    normalized_environment = str(environment or os.environ.get("APP_ENV", "local")).strip().lower()
    normalized_mode = str(mode or "").strip().lower()
    normalized_git_sha = str(git_sha or _detect_git_sha()).strip()
    normalized_error = str(error_summary or "").strip()
    normalized_evidence_ref = str(evidence_ref or "").strip()
    init_db()
    with get_session() as session:
        record = _verification_evidence_run_record(session, run_id=normalized_run_id, now_iso=now_iso)

        started_value, finished_value, safe_duration = _verification_evidence_schedule(
            record,
            started_at=started_at,
            finished_at=finished_at,
            duration_seconds=duration_seconds,
            now_iso=now_iso,
        )

        record.component = normalized_component
        record.flow_name = normalized_flow_name
        record.category = normalized_category
        record.status = normalized_status
        record.started_at = started_value
        record.finished_at = finished_value
        record.duration_seconds = safe_duration
        record.git_sha = normalized_git_sha
        record.environment = normalized_environment
        record.mode = normalized_mode
        record.metadata_json = normalized_metadata
        record.error_summary = normalized_error
        record.evidence_ref = normalized_evidence_ref
        record.manual_validation_required = bool(manual_validation_required)
        record.source = normalized_source
        record.updated_at = now_iso
        if not str(record.created_at or "").strip():
            record.created_at = now_iso

        session.add(record)
        session.commit()
        session.refresh(record)
        payload = _serialize_verification_evidence(record)
    return VerificationEvidenceRecord.model_validate(payload)


def list_verification_evidence_records(
    *,
    component: str | None = None,
    category: str | None = None,
    status: VerificationEvidenceStatus | str | None = None,
    limit: int = 200,
) -> list[VerificationEvidenceRecord]:
    init_db()
    try:
        bounded_limit = max(1, min(int(limit), 2000))
    except (TypeError, ValueError):
        bounded_limit = 200

    normalized_component = str(component or "").strip()
    normalized_category = str(category or "").strip().lower()
    if status is not None and str(status).strip():
        raw_status = status.value if isinstance(status, VerificationEvidenceStatus) else str(status)
        normalized_status = _normalize_evidence_status(raw_status)
    else:
        normalized_status = ""

    with get_session() as session:
        statement = select(VerificationEvidenceModel)
        if normalized_component:
            statement = statement.where(VerificationEvidenceModel.component == normalized_component)
        if normalized_category:
            statement = statement.where(VerificationEvidenceModel.category == normalized_category)
        if normalized_status:
            statement = statement.where(VerificationEvidenceModel.status == normalized_status)
        rows = session.exec(
            statement.order_by(
                VerificationEvidenceModel.finished_at.desc(),
                VerificationEvidenceModel.started_at.desc(),
                VerificationEvidenceModel.updated_at.desc(),
            ).limit(bounded_limit)
        ).all()

    payload: list[VerificationEvidenceRecord] = []
    for row in rows:
        if not isinstance(row, VerificationEvidenceModel):
            continue
        payload.append(VerificationEvidenceRecord.model_validate(_serialize_verification_evidence(row)))
    return payload


def list_verification_evidence_summary(
    *,
    component: str | None = None,
    category: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    records = list_verification_evidence_records(
        component=component,
        category=category,
        limit=max(limit * 20, 400),
    )
    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    for record in records:
        key = (record.component, record.flow_name, record.category)
        bucket = grouped.get(key)
        if bucket is None:
            bucket = {
                "component": record.component,
                "flow_name": record.flow_name,
                "category": record.category,
                "run_count": 0,
                "success_count": 0,
                "failed_count": 0,
                "partial_count": 0,
                "skipped_count": 0,
                "last_status": record.status.value,
                "last_run_at": record.finished_at or record.started_at or record.updated_at,
                "last_success_at": "",
                "last_error": "",
                "latest_git_sha": record.git_sha,
                "latest_environment": record.environment,
                "latest_mode": record.mode,
                "manual_validation_required": bool(record.manual_validation_required),
            }
            grouped[key] = bucket
        bucket["run_count"] += 1
        bucket[f"{record.status.value}_count"] += 1
        bucket["manual_validation_required"] = bool(bucket["manual_validation_required"]) or bool(
            record.manual_validation_required
        )
        if record.status == VerificationEvidenceStatus.SUCCESS and not bucket["last_success_at"]:
            bucket["last_success_at"] = record.finished_at or record.started_at or record.updated_at
        if not bucket["last_error"] and record.error_summary:
            bucket["last_error"] = record.error_summary

    items = list(grouped.values())
    items.sort(key=lambda item: str(item.get("last_run_at") or ""), reverse=True)
    bounded = max(1, min(int(limit), 2000))
    return items[:bounded]


def _task_status_to_evidence_status(task_status: str) -> str:
    normalized = normalize_task_status(task_status)
    return _TASK_STATUS_TO_EVIDENCE_STATUS[normalized]


def _task_requires_manual_validation(category: str) -> bool:
    normalized = str(category or "").strip().lower()
    if not normalized:
        return False
    return normalized in _MANUAL_VALIDATION_CATEGORIES


def _record_verification_evidence_for_task(
    *,
    task_id: str,
    task_type: str,
    status: str,
    config_json: dict[str, Any],
    progress_message: str,
    name: str,
    description: str,
    source: str,
    created_at: str,
    updated_at: str,
) -> None:
    category = str(config_json.get("category") or task_type or "task").strip().lower()
    evidence_status = _task_status_to_evidence_status(status)
    started_at = str(config_json.get("started_at") or created_at or "").strip()
    finished_at = str(config_json.get("finished_at") or updated_at or "").strip()
    error_summary = ""
    if evidence_status in {VerificationEvidenceStatus.FAILED.value, VerificationEvidenceStatus.PARTIAL.value}:
        error_summary = str(config_json.get("error") or progress_message or "").strip()

    metadata = {
        "task_id": task_id,
        "task_type": task_type,
        "task_status": status,
        "task_name": name,
        "task_description": description,
        "task_source": source,
        "progress_message": progress_message,
        "total_items": config_json.get("total_items"),
        "result": config_json.get("result"),
    }
    evidence_ref = str(config_json.get("log_file") or "").strip()
    upsert_verification_evidence(
        run_id=f"task:{task_id}",
        component=str(source or task_type or category or "task").strip().lower(),
        flow_name=str(name or task_type or "background-task").strip(),
        category=category or "task",
        status=evidence_status,
        started_at=started_at or created_at,
        finished_at=finished_at or updated_at,
        duration_seconds=config_json.get("duration_seconds"),
        mode=str(config_json.get("control_mode") or "").strip().lower(),
        metadata=metadata,
        error_summary=error_summary or None,
        evidence_ref=evidence_ref or None,
        manual_validation_required=_task_requires_manual_validation(category),
        source=source or "task",
    )


def _build_background_task_record(
    *,
    task_id: str,
    task_type: str,
    status: str,
    config_json: dict[str, Any],
    progress_message: str,
    name: str,
    description: str,
    source: str,
    created_at: str,
    updated_at: str,
) -> BackgroundTaskRecord:
    """Create a fresh background task row with all fields populated."""
    return BackgroundTaskRecord(
        id=task_id,
        type=task_type,
        status=status,
        config_json=config_json,
        progress_message=str(progress_message or ""),
        name=str(name or ""),
        description=str(description or ""),
        source=str(source or ""),
        created_at=created_at,
        updated_at=updated_at,
    )


def _update_background_task_record(
    record: BackgroundTaskRecord,
    *,
    task_type: str,
    status: str,
    config_json: dict[str, Any],
    progress_message: str,
    name: str,
    description: str,
    source: str,
    created_at: str | None,
    created_value: str,
    updated_value: str,
) -> None:
    """Overwrite an existing background task row in place."""
    record.type = task_type
    record.status = status
    record.config_json = config_json
    record.progress_message = str(progress_message or "")
    record.name = str(name or "")
    record.description = str(description or "")
    record.source = str(source or "")
    if created_at or not str(record.created_at or "").strip():
        record.created_at = created_value
    record.updated_at = updated_value


def _record_task_completion_evidence(
    *,
    task_id: str,
    task_type: str,
    status: str,
    config_json: dict[str, Any],
    progress_message: str,
    name: str,
    description: str,
    source: str,
    created_value: str,
    updated_value: str,
) -> None:
    """Mirror a finished task into verification evidence, logging on failure."""
    try:
        _record_verification_evidence_for_task(
            task_id=task_id,
            task_type=task_type,
            status=status,
            config_json=config_json,
            progress_message=str(progress_message or ""),
            name=str(name or ""),
            description=str(description or ""),
            source=str(source or ""),
            created_at=created_value,
            updated_at=updated_value,
        )
    except Exception as exc:
        logger.warning(
            "Failed to record verification evidence for task %s: %s",
            task_id,
            exc,
        )


def upsert_background_task_record(
    *,
    task_id: str,
    task_type: str,
    status: str,
    config_json: dict[str, Any] | None = None,
    progress_message: str = "",
    name: str = "",
    description: str = "",
    source: str = "",
    created_at: str | None = None,
    updated_at: str | None = None,
) -> None:
    normalized_id = str(task_id or "").strip()
    if not normalized_id:
        raise ValueError("task_id is required")

    normalized_type = str(task_type or "").strip() or "unknown"
    normalized_status = normalize_task_status(status)
    normalized_config = _strip_executable_command_fields(dict(config_json or {}))
    now_iso = _now_iso()
    created_value = str(created_at or "").strip() or now_iso
    updated_value = str(updated_at or "").strip() or now_iso

    init_db()
    with get_session() as session:
        record = session.get(BackgroundTaskRecord, normalized_id)
        if record is None:
            record = _build_background_task_record(
                task_id=normalized_id,
                task_type=normalized_type,
                status=normalized_status,
                config_json=normalized_config,
                progress_message=progress_message,
                name=name,
                description=description,
                source=source,
                created_at=created_value,
                updated_at=updated_value,
            )
        else:
            _update_background_task_record(
                record,
                task_type=normalized_type,
                status=normalized_status,
                config_json=normalized_config,
                progress_message=progress_message,
                name=name,
                description=description,
                source=source,
                created_at=created_at,
                created_value=created_value,
                updated_value=updated_value,
            )
        session.add(record)
        session.commit()

    if normalized_status in FINAL_TASK_STATUSES:
        _record_task_completion_evidence(
            task_id=normalized_id,
            task_type=normalized_type,
            status=normalized_status,
            config_json=normalized_config,
            progress_message=progress_message,
            name=name,
            description=description,
            source=source,
            created_value=created_value,
            updated_value=updated_value,
        )


def get_background_task_record(task_id: str) -> dict[str, Any] | None:
    normalized_id = str(task_id or "").strip()
    if not normalized_id:
        return None

    init_db()
    with get_session() as session:
        record = session.get(BackgroundTaskRecord, normalized_id)
    if record is None:
        return None
    return {
        "id": record.id,
        "type": record.type,
        "status": record.status,
        "config_json": dict(record.config_json or {}),
        "progress_message": str(record.progress_message or ""),
        "name": str(record.name or ""),
        "description": str(record.description or ""),
        "source": str(record.source or ""),
        "created_at": str(record.created_at or ""),
        "updated_at": str(record.updated_at or ""),
    }


def list_background_task_records(*, statuses: list[str] | None = None) -> list[dict[str, Any]]:
    init_db()
    with get_session() as session:
        statement = select(BackgroundTaskRecord)
        if statuses:
            normalized_statuses = [normalize_task_status(status) for status in statuses]
            if normalized_statuses:
                statement = statement.where(BackgroundTaskRecord.status.in_(normalized_statuses))
        rows = session.exec(
            statement.order_by(BackgroundTaskRecord.created_at.desc(), BackgroundTaskRecord.id.desc())
        ).all()

    payload: list[dict[str, Any]] = []
    for row in rows:
        record = _normalize_task_record(row)
        if record is None:
            continue
        payload.append(
            {
                "id": record.id,
                "type": record.type,
                "status": record.status,
                "config_json": dict(record.config_json or {}),
                "progress_message": str(record.progress_message or ""),
                "name": str(record.name or ""),
                "description": str(record.description or ""),
                "source": str(record.source or ""),
                "created_at": str(record.created_at or ""),
                "updated_at": str(record.updated_at or ""),
            }
        )
    return payload


def mark_background_tasks_interrupted(
    *,
    from_statuses: list[str] | tuple[str, ...] = ("queued", "running"),
) -> list[dict[str, Any]]:
    normalized = [normalize_task_status(status) for status in from_statuses]
    if not normalized:
        return []

    init_db()
    now_iso = _now_iso()
    with get_session() as session:
        rows = session.exec(
            select(BackgroundTaskRecord).where(BackgroundTaskRecord.status.in_(normalized))
        ).all()
        interrupted: list[dict[str, Any]] = []
        for row in rows:
            record = _normalize_task_record(row)
            if record is None:
                continue
            record.status = "interrupted"
            record.progress_message = "Interrupted by server restart"
            record.updated_at = now_iso
            session.add(record)
            interrupted.append(
                {
                    "id": record.id,
                    "type": record.type,
                    "status": record.status,
                    "config_json": dict(record.config_json or {}),
                    "progress_message": str(record.progress_message or ""),
                    "name": str(record.name or ""),
                    "description": str(record.description or ""),
                    "source": str(record.source or ""),
                    "created_at": str(record.created_at or ""),
                    "updated_at": str(record.updated_at or ""),
                }
            )
        session.commit()
    return interrupted


def delete_background_task_record(task_id: str) -> bool:
    normalized_id = str(task_id or "").strip()
    if not normalized_id:
        return False

    init_db()
    with get_session() as session:
        record = session.get(BackgroundTaskRecord, normalized_id)
        if record is None:
            return False
        session.delete(record)
        session.commit()
    return True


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


def _unwrap_equity_point_row(raw_row: Any) -> EquityPoint | None:
    """Coerce str/mapping/tuple/model query rows to an EquityPoint model."""
    if raw_row is None:
        return None
    if isinstance(raw_row, EquityPoint):
        row = raw_row
    elif hasattr(raw_row, "_mapping"):
        values = list(raw_row._mapping.values())
        row = values[0] if values else None
    elif isinstance(raw_row, (tuple, list)):
        row = raw_row[0] if raw_row else None
    else:
        row = raw_row
    return row if isinstance(row, EquityPoint) else None


def load_backtest_equity_points(backtest_id: str) -> list[EquityPointModel]:
    normalized_id = str(backtest_id or "").strip()
    if not normalized_id:
        return []

    init_db()
    with get_session() as session:
        rows = session.exec(
            select(EquityPoint)
            .where(EquityPoint.backtest_id == normalized_id)
            .order_by(EquityPoint.time.asc(), EquityPoint.id.asc())
        ).all()

    points: list[EquityPointModel] = []
    for raw_row in rows:
        row = _unwrap_equity_point_row(raw_row)
        if row is None:
            continue
        points.append(EquityPointModel(time=row.time, equity=row.equity))
    return points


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


def _equity_preview_query_params(
    normalized_ids: list[str], normalized_limit: int
) -> tuple[TextClause, dict[str, Any]]:
    """Build the ranked/bucketed preview SQL and its bound parameters."""
    params: dict[str, Any] = {"limit": normalized_limit}
    placeholders: list[str] = []
    for index, backtest_id in enumerate(normalized_ids):
        param_name = f"id_{index}"
        params[param_name] = backtest_id
        placeholders.append(f":{param_name}")

    if normalized_limit <= 1:
        ranked_query = text(
            f"""
            WITH ranked AS (
                SELECT
                    backtest_id,
                    time,
                    equity,
                    ROW_NUMBER() OVER (
                        PARTITION BY backtest_id
                        ORDER BY time DESC, id DESC
                    ) AS row_number
                FROM equity_points
                WHERE backtest_id IN ({", ".join(placeholders)})
            )
            SELECT backtest_id, time, equity
            FROM ranked
            WHERE row_number = 1
            ORDER BY time ASC, backtest_id ASC
            """
        )
    else:
        ranked_query = text(
            f"""
            WITH ordered AS (
                SELECT
                    backtest_id,
                    time,
                    equity,
                    ROW_NUMBER() OVER (
                        PARTITION BY backtest_id
                        ORDER BY time ASC, id ASC
                    ) AS row_number,
                    COUNT(*) OVER (
                        PARTITION BY backtest_id
                    ) AS total_count
                FROM equity_points
                WHERE backtest_id IN ({", ".join(placeholders)})
            ),
            bucketed AS (
                SELECT
                    backtest_id,
                    time,
                    equity,
                    row_number,
                    total_count,
                    CASE
                        WHEN total_count <= :limit THEN row_number
                        ELSE CAST(
                            ((row_number - 1) * 1.0 * (:limit - 1)) / (total_count - 1)
                            AS INTEGER
                        ) + 1
                    END AS bucket
                FROM ordered
            ),
            picked AS (
                SELECT
                    backtest_id,
                    time,
                    equity,
                    total_count,
                    bucket,
                    ROW_NUMBER() OVER (
                        PARTITION BY backtest_id, bucket
                        ORDER BY row_number ASC
                    ) AS bucket_first_rank,
                    ROW_NUMBER() OVER (
                        PARTITION BY backtest_id, bucket
                        ORDER BY row_number DESC
                    ) AS bucket_last_rank
                FROM bucketed
            )
            SELECT backtest_id, time, equity
            FROM picked
            WHERE total_count <= :limit
               OR (bucket = :limit AND bucket_last_rank = 1)
               OR (bucket != :limit AND bucket_first_rank = 1)
            ORDER BY time ASC, backtest_id ASC
            """
        )
    return ranked_query, params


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
    ranked_query, params = _equity_preview_query_params(normalized_ids, normalized_limit)

    with get_session() as session:
        rows = session.exec(ranked_query, params=params).all()

    previews: dict[str, list[EquityPointModel]] = {backtest_id: [] for backtest_id in normalized_ids}
    for row in rows:
        _append_equity_preview_row(previews, row)

    return previews


def _unwrap_model_row(row: Any) -> Any:
    if row is None:
        return None
    if hasattr(row, "_mapping"):
        mapping = row._mapping
        values = list(mapping.values())
        return values[0] if values else None
    if isinstance(row, (tuple, list)):
        return row[0] if row else None
    return row


def _load_backtest_child_rows(
    session: Session, backtest_id: str
) -> tuple[
    list[TradeRecord],
    list[EquityPoint],
    list[DrawingRecord],
    list[IndicatorRecord],
]:
    trade_rows = session.exec(
        select(TradeRecord)
        .where(TradeRecord.backtest_id == backtest_id)
        .order_by(TradeRecord.trade_nr.asc(), TradeRecord.id.asc())
    ).all()
    equity_rows = session.exec(
        select(EquityPoint)
        .where(EquityPoint.backtest_id == backtest_id)
        .order_by(EquityPoint.time.asc(), EquityPoint.id.asc())
    ).all()
    drawing_rows = session.exec(
        select(DrawingRecord)
        .where(DrawingRecord.backtest_id == backtest_id)
        .order_by(DrawingRecord.id.asc())
    ).all()
    indicator_rows = session.exec(
        select(IndicatorRecord)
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


def _build_backtest_equity_curve(equity_rows: list[Any]) -> list[EquityPointModel]:
    equity_curve = []
    for raw_row in equity_rows:
        row = _unwrap_model_row(raw_row)
        if row is None:
            continue
        equity_curve.append(EquityPointModel(time=row.time, equity=row.equity))
    return equity_curve


def _backtest_meta_from_record(backtest: BacktestRecord) -> BacktestMeta:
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


def load_backtest_result(backtest_id: str) -> BacktestResult | None:
    init_db()
    with get_session() as session:
        backtest = session.get(BacktestRecord, backtest_id)
        if backtest is None:
            return None

        trade_rows, equity_rows, drawing_rows, indicator_rows = _load_backtest_child_rows(
            session, backtest_id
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


def load_grid_result(grid_id: str) -> dict[str, Any] | None:
    """Load a single grid result payload from SQLite."""
    normalized_id = str(grid_id or "").strip()
    if not normalized_id:
        return None
    init_db()
    with get_session() as session:
        record = session.get(GridRecord, normalized_id)
    return _grid_record_payload(record) if isinstance(record, GridRecord) else None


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


def list_grid_results() -> list[GridRecord]:
    """List all grid results, newest first."""
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(GridRecord).order_by(GridRecord.created_at.desc())
        ).all()
    return [row for row in rows if isinstance(row, GridRecord)]


def load_grid_results(limit: int = 100) -> list[dict[str, Any]]:
    """Load persisted grid results from SQLite (newest first)."""
    return get_grid_results(limit=limit)
