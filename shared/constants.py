"""Shared constants for the trading platform.

Environment (.env) loading happens exactly once here, before any module reads
``os.environ`` for configuration, so every entry point resolves the same
configuration regardless of import order.
"""

import contextlib
import os
import re
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path

from dotenv import load_dotenv

from shared.paths import PathContainmentError, safe_join

try:  # pragma: no cover - pwd is not available on Windows
    import pwd
except ImportError:  # pragma: no cover - Windows
    pwd = None

# STORE vocabulary only - includes ``mn1``, whose bars have no fixed
# duration. Execution paths (live_runner, runner, risk, backtests) must
# import ``VALID_TIMEFRAMES`` from ``shared.models`` instead, which
# excludes the variable-duration tokens (#488); a test pins that split.
# The distinct name is deliberate: ``STORE_TIMEFRAMES`` cannot be
# mistaken for the execution vocabulary by a same-named import (#488).
STORE_TIMEFRAMES = ("tick", "s1", "1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w", "mn1")
VALID_DIRECTIONS = ("LONG", "SHORT")
VALID_ENGINES = ("native", "lean", "pynecore")
TIMEFRAME_ALIASES: dict[str, str] = {
    "m1": "1m",
    "h1": "1h",
    "d1": "1d",
    "monthly": "mn1",
}

# Store timeframes whose bars have no fixed duration. Every execution-path
# consumer reasons in fixed seconds — candle-close waits epoch-align bars,
# staleness budgets, bar durations and embargoes are all constant-based —
# so these are refused here until calendar-aware handling exists (#488).
# Declared as a set so a future variable-duration timeframe (e.g. quarterly)
# joins the exclusion by name, not by another hard-coded comparison.
_VARIABLE_DURATION_TIMEFRAMES = frozenset({"mn1"})

# Public spelling for execution-path modules that must refuse
# variable-duration tokens BEFORE asking for a fixed bar length - e.g.
# ``execution_timing.timeframe_seconds``, whose ``None`` means "no fixed
# bar" and would otherwise read a monthly label as "no limit" (#488).
VARIABLE_DURATION_TIMEFRAMES = _VARIABLE_DURATION_TIMEFRAMES

# Fixed-duration store timeframes, enumerated explicitly: a future
# variable-duration token must be named in ``_VARIABLE_DURATION_TIMEFRAMES``
# — it cannot slip into the execution vocabulary merely by matching the
# ``<n><unit>`` grammar (#488 pre-mortem).
_FIXED_DURATION_TIMEFRAMES = frozenset(
    {"tick", "s1", "1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w"}
)

# Public spelling of the fixed-duration half of the classification, for
# consumers (``shared.models``) that re-export the pair without reaching
# into private names (#514 pre-mortem).
FIXED_DURATION_TIMEFRAMES = _FIXED_DURATION_TIMEFRAMES

_UNCLASSIFIED_TIMEFRAMES = tuple(
    tf
    for tf in STORE_TIMEFRAMES
    if tf not in _VARIABLE_DURATION_TIMEFRAMES
    and tf not in _FIXED_DURATION_TIMEFRAMES
)
if _UNCLASSIFIED_TIMEFRAMES:
    raise ValueError(
        "store timeframes with no execution classification: "
        f"{_UNCLASSIFIED_TIMEFRAMES}; add each to "
        "_VARIABLE_DURATION_TIMEFRAMES or _FIXED_DURATION_TIMEFRAMES"
    )

# A token in BOTH classes is a misclassification, not an unclassified one —
# e.g. ``mn1`` added to the fixed set would leak into ``VALID_TIMEFRAMES``
# and give live paths a fabricated bar length (#488 pre-mortem).
_MISCLASSIFIED_TIMEFRAMES = (
    _VARIABLE_DURATION_TIMEFRAMES & _FIXED_DURATION_TIMEFRAMES
)
if _MISCLASSIFIED_TIMEFRAMES:
    raise ValueError(
        "timeframes classified as both fixed and variable duration: "
        f"{sorted(_MISCLASSIFIED_TIMEFRAMES)}"
    )

# Every fixed-duration token must actually parse as a ``<n><unit>`` bar (or
# be the ``tick``/``s1`` specials): a variable-duration label added to the
# fixed set only — never to ``_VARIABLE_DURATION_TIMEFRAMES`` — fails here
# instead of leaking a fabricated bar length into the execution vocabulary
# (#488 pre-mortem).
_FIXED_BAR_RE = re.compile(r"^\d+[smhdw]$")
_BAD_FIXED_TOKENS = tuple(
    tf
    for tf in _FIXED_DURATION_TIMEFRAMES
    if tf not in {"tick", "s1"} and _FIXED_BAR_RE.match(tf) is None
)
if _BAD_FIXED_TOKENS:
    raise ValueError(
        "fixed-duration timeframes that do not parse as bar lengths: "
        f"{_BAD_FIXED_TOKENS}; classify them in "
        "_VARIABLE_DURATION_TIMEFRAMES instead"
    )

# Execution vocabulary, deliberately narrower than the store's
# ``STORE_TIMEFRAMES``: monthly data is downloadable and analysable but
# refused on the execution paths. This is the single definition
# (``shared.models`` re-exports it) so the store and execution vocabularies
# cannot drift into two sources of truth (#514).
VALID_TIMEFRAMES = tuple(
    tf
    for tf in STORE_TIMEFRAMES
    if tf not in _VARIABLE_DURATION_TIMEFRAMES
)
if set(VALID_TIMEFRAMES) & _VARIABLE_DURATION_TIMEFRAMES:
    raise ValueError(
        "variable-duration timeframes leaked into the execution "
        f"vocabulary: {sorted(set(VALID_TIMEFRAMES) & _VARIABLE_DURATION_TIMEFRAMES)}"
    )

# The CLI spelling set, which is deliberately wider than TIMEFRAME_ALIASES above.
#
# TIMEFRAME_ALIASES is what model and config validation uses, so it stays small and
# strict: an alias that is not there fails validation, which is the right answer for a
# stored artifact. A command line is the opposite case - a person typing `--timeframes
# m15` should be understood, not rejected. Both grid entry points therefore accepted
# these fourteen spellings.
#
# This lived as an identical fourteen-entry literal in `runner/backtest_grid.py` and
# `data_tools/download_grid_market_data.py`, with no test relating the two copies. That
# is the same shape as the drifted hand-copied timeframe *list* already found in the
# grid downloader and fixed by deriving it: two copies agree until the moment one is
# edited, and then they disagree silently, with the disagreement only observable as a
# grid that accepts a timeframe one entry point normalises and the other does not.
#
# Every value must be in STORE_TIMEFRAMES, and every key in TIMEFRAME_ALIASES
# must be present here with the same target — the grid map *extends* the one
# base map rather than duplicating it, so the two cannot drift (#514).
# `tests/test_grid_timeframe_set.py` asserts both.
GRID_TIMEFRAME_ALIASES: dict[str, str] = {
    **TIMEFRAME_ALIASES,
    "1min": "1m",
    "min1": "1m",
    "m5": "5m",
    "m15": "15m",
    "m30": "30m",
    "hour1": "1h",
    "h4": "4h",
    "hour4": "4h",
    "daily": "1d",
    "day": "1d",
}

# The label ``data_tools.catalog_builder`` writes into ``source`` /
# ``asset_class`` when a re-merge sees an entry spanning several values.
# It is a presentation sentinel, not a real value: producers must not
# re-aggregate it and consumers (``viewer.main``) must treat it as "no
# value". One constant so the two sides cannot drift (#514 pre-mortem).
DATA_MERGE_SENTINEL = "mixed"


def normalize_timeframe(timeframe: str | None) -> str:
    """Normalize timeframe aliases to canonical values.

    Returns canonical values for known aliases (e.g. m1 -> 1m) and safely
    passes through already-normalized or unknown values.
    """
    normalized = str(timeframe or "").strip().lower()
    if not normalized:
        return ""
    return TIMEFRAME_ALIASES.get(normalized, normalized)


def normalize_symbols(symbols: Sequence[str] | None) -> list[str]:
    """Uppercase stripped symbol entries, dropping blanks.

    One normalizer for the symbol lists of the deployment path: the YAML a deployment is
    written from, the ``symbol_filter`` stored in ``live_deployments``, and the read-only
    comparison of the stored ``symbols`` against the YAML. Two copies of this rule disagree
    the moment one is edited, and " AAPL" vs "AAPL" is exactly the drift a comparison then
    reports forever. Stored ``symbols`` are not normalized on write, so the comparison
    reports a padded one as an error instead of matching it. Per-symbol helpers elsewhere
    (for example the market-data stream's key normalization) are not list normalizers and
    are not routed through this function.
    """
    return [str(symbol).strip().upper() for symbol in (symbols or []) if str(symbol).strip()]

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

# Resolved data and log directories (cross-platform)
_data_dir_env = os.environ.get("DATA_DIR") or os.environ.get("TRADING_DATA_DIR")
_log_dir_env = os.environ.get("LOG_DIR")


def _resolve_data_dir(raw_value: str | None) -> Path:
    """Resolve DATA_DIR deterministically.

    The configured value is authoritative: it is used verbatim (after
    ``~`` expansion) without filesystem-based candidate scoring, so two
    processes given the same configuration always agree on DATA_DIR. An
    unset configuration falls back to ``<repo>/data``.
    """
    default_path = (PROJECT_ROOT / "data").resolve()
    if not raw_value:
        return default_path

    configured = Path(raw_value).expanduser()
    if not configured.is_absolute():
        configured = (PROJECT_ROOT / configured).resolve()
    return configured.resolve()


def set_data_dir(path: str | Path) -> None:
    """Override DATA_DIR for the current process (test isolation hook).

    Keeps the derived module-level constants (DATA_DIR, OPTIMIZATIONS_DIR)
    and the already-imported ``shared.database`` bindings in sync.
    """
    global DATA_DIR, OPTIMIZATIONS_DIR
    resolved = Path(path).expanduser().resolve()
    DATA_DIR = resolved
    OPTIMIZATIONS_DIR = DATA_DIR / "optimizations"
    _sync_database_paths()


def reset_data_dir() -> None:
    """Restore the process-wide DATA_DIR resolved from the environment."""
    global DATA_DIR, OPTIMIZATIONS_DIR
    DATA_DIR = _resolve_data_dir(os.environ.get("DATA_DIR") or os.environ.get("TRADING_DATA_DIR"))
    OPTIMIZATIONS_DIR = DATA_DIR / "optimizations"
    _sync_database_paths()


def _sync_database_paths() -> None:
    """Mirror DATA_DIR/DB_PATH into an already-imported shared.database.

    Only synchronizes when ``shared.database`` is already in ``sys.modules``
    (importing it here would be a second, circular initialization path). The
    lazily created engine is disposed and reset so the next ``get_engine()``
    binds to the new DB_PATH — a cached engine must never keep pointing at the
    previous data directory while ``database.DB_PATH`` already claims the new
    one. The schema-initialization flag is reset too, so the tables are
    (re-)created in the new location on the next ``init_db()``. An explicit
    ``database.ENGINE`` override is left untouched.
    """
    database = sys.modules.get("shared.database")
    if database is None:
        return
    database.DATA_DIR = DATA_DIR
    database.DB_PATH = DATA_DIR / "backtests.db"
    with contextlib.suppress(Exception):
        database.reset_engine()
    with contextlib.suppress(Exception):
        database.reset_initialized()


DATA_DIR = _resolve_data_dir(_data_dir_env)
LOG_DIR = (
    Path(_log_dir_env).expanduser().resolve() if _log_dir_env else (PROJECT_ROOT / "logs").resolve()
)
OPTIMIZATIONS_DIR = DATA_DIR / "optimizations"

# Parquet OHLCV column names (canonical)
OHLCV_COLUMNS = ("timestamp", "open", "high", "low", "close", "volume")

# Path to bundled genesis baseline (shipped with the repo)
GENESIS_BASELINE_PATH = (
    Path(__file__).resolve().parent.parent / "data_tools" / "config" / "dukascopy_genesis.json"
)


def resolve_genesis_path(data_dir: Path | None = None) -> Path:
    """Return the best available dukascopy_genesis.json path.

    Prefers runtime file in DATA_DIR (contains user discoveries),
    falls back to the repo-bundled baseline.
    """
    runtime_path = (data_dir or DATA_DIR) / "dukascopy_genesis.json"
    if runtime_path.exists():
        return runtime_path
    return GENESIS_BASELINE_PATH


def resolve_executable(name: str) -> str:
    """Resolve an executable path, handling Windows .cmd/.bat extensions."""
    path = shutil.which(name)
    if path:
        return path
    if os.name == "nt":
        for ext in (".cmd", ".bat", ".exe"):
            path = shutil.which(name + ext)
            if path:
                return path
    raise FileNotFoundError(f"Executable '{name}' not found in PATH")


def ensure_path_within_workspace(path: Path) -> Path:
    """Resolve ``path`` and reject anything outside the project workspace.

    Guards operator-facing CLI tools against LLM-supplied arguments that
    escape the repository (python:S8707). The path is resolved first, so a
    relative value keeps its ``Path.resolve()`` meaning -- relative to the
    process working directory, as it always has -- and the containment
    decision is :func:`shared.paths.safe_join`'s. The workspace root itself is
    accepted because callers name directories as well as files.
    """
    resolved = path.expanduser().resolve()
    try:
        return safe_join(PROJECT_ROOT, resolved, allow_absolute=True, allow_base=True)
    except PathContainmentError as exc:
        raise ValueError(f"Path escapes the project workspace: {resolved}") from exc
