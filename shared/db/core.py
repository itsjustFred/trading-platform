"""Core database engine, session, schema migrations and shared row helpers.

Split out of ``shared/database.py``: this module owns engine construction,
the SQLite URL helpers, ``init_db``/``get_session`` and the schema migration
sequence. Store modules (``shared.backtest_store``, ``shared.tasks_store``,
``shared.services_store``) and the live state stores under ``live_runner/``
build on it.

Note for tests: ``get_session``/``init_db`` are bound *by value* into each
consumer module's namespace, so patching ``shared.db.core.get_session`` does
not reach store callers — patch the name on the module
that reads it (or patch ``ENGINE``/``DB_PATH``/``DATA_DIR`` here, which every
reader resolves through this module's globals).
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import subprocess
import threading
from contextlib import (
    contextmanager,
)
from datetime import (
    datetime,
    timezone,
)
from pathlib import (
    Path,
)
from typing import (
    Any,
    Iterator,
)
from urllib.parse import (
    parse_qsl,
    unquote,
    urlparse,
)
from uuid import (
    uuid4,
)

from sqlalchemy import (
    event,
    text,
)
from sqlalchemy.engine import (
    Connection,
    Engine,
    make_url,
)
from sqlmodel import (
    Session,
    SQLModel,
    create_engine,
)

import shared.db.models  # noqa: F401 - registers store tables on SQLModel.metadata
from shared.alpaca_symbols import (
    classify_alpaca_symbol,
)
from shared.constants import (
    DATA_DIR as RESOLVED_DATA_DIR,
)
from shared.constants import (
    PROJECT_ROOT,
)
from shared.logging import get_logger

logger = get_logger("database")



# shared.constants loads .env exactly once (see its module docstring); importing
# DATA_DIR/PROJECT_ROOT from it here makes that ordering dependency explicit
# instead of relying on callers importing shared.constants first.
# PROJECT_ROOT must come from shared.constants: this file sits one directory
# deeper than it did in the old shared/database.py, so a __file__-relative
# computation here would resolve to shared/, not the repo root.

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
    # the stores serve backtests, tools and live state too - while the daemon's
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
            "DATA_DIR drift detected: shared.db.core is using %s while "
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
    ``shared.db.core.ENGINE = engine``) always wins — it is used as handed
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



def _utcnow_naive() -> datetime:
    """Timezone-aware UTC now, stored naive to keep the existing schema."""
    return datetime.now(timezone.utc).replace(tzinfo=None)



def _naive_utc(value: datetime) -> datetime:
    """``value`` as the naive UTC wall time SQLite stores, so bounds compare like with like."""
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)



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



@contextmanager
def get_session() -> Iterator[Session]:
    with Session(get_engine()) as session:
        yield session



def init_db() -> None:
    global _DB_INITIALIZED
    # Live-state and service models are defined in ``shared.db.live_models``
    # and ``shared.services_store``; importing them here (lazily, to keep the
    # dependency one-way) registers them on ``SQLModel.metadata`` before
    # ``create_all`` runs. Backtest and task models are registered by the
    # ``shared.db.models`` import at module top.
    import shared.db.live_models  # noqa: F401
    import shared.services_store  # noqa: F401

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



def _add_live_executions_pip_value(connection: Connection) -> None:
    """Add `live_executions.pip_value`, the account-currency value of one qty
    unit per 1.0 price move (#784).

    The viewer's realized-PnL walk multiplies ``(price - avg) * filled_qty``
    by it; cTrader ``filled_qty`` is in 0.01-lot units, so without the stored
    value every money figure is wrong by the contract size and the
    quote->account conversion.

    Nullable with no default and no index, like the other evidence columns:
    NULL is "no trusted value" - every row predating this column, and any fill
    whose best-effort lookup failed - which readers must treat as unknown
    money, never an implied 1.0. Additive only: an older daemon keeps writing
    without knowing the column, and a reader that ignores it behaves exactly
    as before. No-ops when the column already exists.
    """
    column_names = _table_column_names(connection, "live_executions")
    if not column_names:
        return
    if "pip_value" not in column_names:
        connection.execute(text("ALTER TABLE live_executions ADD COLUMN pip_value FLOAT"))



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



def _add_live_balances_history_index(connection: Connection) -> None:
    """Index ``live_balances`` the way its history reads order it (#786).

    Additive, so a process still running the previous code is unaffected apart
    from its writes waiting (``busy_timeout``) while the index is first built.
    """
    connection.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_live_balances_account_timestamp "
            "ON live_balances (account_id, timestamp, id)"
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
        _add_live_balances_history_index(connection)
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
        _add_live_executions_pip_value(connection)
        # Last of the additive columns before the rebuild: the rebuild copies every column,
        # so the additive ones must already exist.
        _make_live_executions_commission_nullable(connection)
        # Independent of the rebuild (both run in one transaction); the rebuild copies whatever
        # sign the rows hold, so the order is not load-bearing.
        _migrate_ctrader_commission_to_cost(connection)
