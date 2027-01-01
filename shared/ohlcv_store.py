"""The OHLCV store: the single place that knows the on-disk layout (#471).

Layout (``$DATA_DIR/ohlcv``)::

    <source>/manifest.json
    <source>/<SYMBOL>/<SYMBOL>_<TF>.parquet
    <source>/<SYMBOL>/<SYMBOL>_<TF>_<YYYY>_<MM>.parquet   # TICK/S1 segments only

``<TF>`` is the file token (``M1``, ``H1``, ``TICK``, …); the platform keeps
its timeframe strings (``1m``, ``1h``, ``tick``, …) everywhere else, so this
module owns the only mapping between the two spellings. Two-sided sources
store ``bid_*``/``ask_*`` columns in ONE file — there are no ``_bid``/``_ask``
sibling files.

Everything outside this module must go through these functions: nothing else
builds or parses OHLCV paths or walks the ``ohlcv`` tree. Old-layout support
lives only in ``scripts/migrate_ohlcv_layout.py``.
"""

from __future__ import annotations

import contextlib
import copy
import json
import logging
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Iterator, Mapping

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no fcntl
    # Reads (find_dataset/read_frame) work fine without it; only
    # manifest_update_lock needs it, and it refuses loudly below. The MT5
    # CI jobs on windows-latest only ever read the store.
    fcntl = None  # type: ignore[assignment]

import pandas as pd

from shared import venue_calendar
from shared.constants import OHLCV_COLUMNS, STORE_TIMEFRAMES, normalize_timeframe

logger = logging.getLogger(__name__)

__all__ = [
    "DatasetEntry",
    "apply_date_filter",
    "bound_has_time",
    "data_path",
    "dataset_bounds",
    "declared_stat_problems",
    "default_asset_class",
    "entry_for_path",
    "find_dataset",
    "find_datasets",
    "frames_kept",
    "list_datasets",
    "load_dataset",
    "manifest_path",
    "manifest_update_lock",
    "mirror_prefix",
    "normalize_ohlcv_frame",
    "parquet_timestamp_bounds",
    "parse_date_bound",
    "platform_timeframe",
    "read_frame",
    "read_manifest",
    "register_file",
    "segment_for_path",
    "selection_rank",
    "source_dir",
    "source_name",
    "store_root",
    "store_signature",
    "tf_token",
    "timestamp_bounds",
    "timestamp_bounds_from_parquet",
    "validate_manifest",
    "validate_write_frame",
    "write_frame",
    "write_manifest",
]

_PLATFORM_TIMEFRAMES = frozenset(STORE_TIMEFRAMES)

#: OHLC side prefixes a frame may carry; every derived column set below
#: comes from this one list so a new side cannot bypass validation.
_SIDE_PREFIXES = ("", "bid_", "ask_")

#: OHLC price column names across all sides a frame may carry.
_OHLC_PRICE_COLUMNS = frozenset(
    f"{prefix}{name}"
    for prefix in _SIDE_PREFIXES
    for name in ("open", "high", "low", "close")
)

#: Columns whose values must be numeric and finite-or-NaN. NaN volume is
#: legitimate (no-volume instruments), but a non-numeric or ±inf value is
#: corrupt and could poison volume-based sizing.
_VALUE_CHECKED_COLUMNS = _OHLC_PRICE_COLUMNS | frozenset(
    f"{prefix}volume" for prefix in _SIDE_PREFIXES
)

#: File-token spellings, derived from the platform timeframe strings so the
#: two can never disagree: ``1m``→``M1``, ``1h``→``H1``, ``1w``→``W1``,
#: ``tick``→``TICK``, ``s1``→``S1``, ``mn1``→``MN1``.
_TOKEN_RE = re.compile(r"^(\d+)([mhdw])$")
_TOKEN_UNIT = {"m": "m", "h": "h", "d": "d", "w": "w"}
_FILE_TOKEN_RE = re.compile(r"^([A-Z]+)(\d+)$")

#: ``data_source`` selection ranking preserved from the retired
#: ``contract.select_ohlcv_path``: asset-class plausibility first, then this
#: source priority, then name.
_SOURCE_PRIORITY = {
    "huggingface": 0,
    "dukascopy": 1,
    "yfinance": 2,
    "alpaca": 3,
}
_METAL_SYMBOLS = {"XAUUSD", "XAGUSD", "XAUEUR", "XAGEUR", "XAUGBP", "XAGGBP"}

#: Per-source asset-class fallback for manifests written before
#: ``asset_class`` was required (the R2 Dukascopy manifest). Anything not
#: listed resolves to ``""``, which makes slippage fail closed — the same
#: outcome the old path-derived lookup produced for unclassifiable paths.
_DUKASCOPY_ASSET_CLASSES = {
    "forex": {"EURUSD", "GBPUSD", "USDJPY", "USDCHF", "USDCAD", "AUDUSD"},
    "metals": {"XAUUSD", "XAGUSD"},
    "indices": {"NAS100", "SP500", "US30", "DAX", "EURO50", "FTSE100"},
    "energy": {"BRENT", "CRUDE"},
}
_DEFAULT_ASSET_CLASS_BY_SOURCE: dict[str, dict[str, str]] = {
    "dukascopy": {
        symbol: asset_class
        for asset_class, symbols in _DUKASCOPY_ASSET_CLASSES.items()
        for symbol in symbols
    }
}

_SAFE_COMPONENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_PARQUET_SUFFIX = ".parquet"


@dataclass(frozen=True)
class DatasetEntry:
    """One stored dataset (symbol × timeframe) resolved through the manifest."""

    source: str
    symbol: str
    timeframe: str  # platform spelling ("1h"), never the file token
    asset_class: str
    region: str
    source_symbol: str
    path: Path
    rows: int
    first: str
    last: str
    segments: tuple[Path, ...] = ()
    #: ``filename -> (rows, first, last)`` as declared in the manifest —
    #: per-file stats so listings never have to open the parquet files.
    #: Read-only mapping (entries are cached process-wide); excluded from
    #: equality/hash.
    file_stats: Mapping[str, tuple[int, str, str]] = field(
        default_factory=lambda: MappingProxyType({}), compare=False
    )
    #: ``filename -> column names`` as declared in the manifest (writers
    #: record the schema at publish time) so listings can report columns -
    #: e.g. the two-sided ``bid_*``/``ask_*`` marker - without opening the
    #: parquet files. Files written before this field existed simply have
    #: no entry. Read-only mapping; excluded from equality/hash.
    file_columns: Mapping[str, tuple[str, ...]] = field(
        default_factory=lambda: MappingProxyType({}), compare=False
    )

    def segment_label(self, path: str | Path) -> str:
        """Segment label for ``path`` already known to belong to this dataset.

        Same answer as :func:`segment_for_path` but without a manifest
        lookup — for callers iterating ``self.segments``. String-based so
        listings over tens of thousands of files stay cheap.
        """
        prefix = f"{self.symbol}_{tf_token(self.timeframe)}"
        name = str(path).rsplit("/", 1)[-1]
        stem = name.rsplit(".", 1)[0] if "." in name else name
        if stem.startswith(f"{prefix}_"):
            return stem[len(prefix) + 1 :]
        return ""


def _platform_timeframe(timeframe: str) -> str:
    normalized = normalize_timeframe(str(timeframe or "").strip())
    if normalized not in _PLATFORM_TIMEFRAMES:
        raise ValueError(f"Unknown OHLCV timeframe: {timeframe!r}")
    return normalized


def _safe_component(value: str, *, what: str) -> str:
    text = str(value or "").strip()
    if not text or not _SAFE_COMPONENT_RE.fullmatch(text) or ".." in text:
        raise ValueError(f"Invalid OHLCV {what}: {value!r}")
    return text


def source_name(source: str) -> str:
    """The normalized source directory name (``Dukascopy`` → ``dukascopy``).

    Public twin of the private validation every store path applies, for
    callers that need the on-disk/R2 source spelling without a ``data_root``.
    """
    return _source_name(source)


def mirror_prefix(source: str) -> str:
    """Key prefix of ``source`` in the R2 mirror (``dukascopy`` → ``dukascopy/``).

    The bucket mirrors ``<data_root>/ohlcv/``, so a file's key is this prefix
    plus its path below :func:`source_dir`. The one definition for the upload
    (``data_tools/dukascopy/upload.py``) and the CI sync
    (``scripts/ci/fetch_ohlcv.py``): with one spelling per side the upload
    refreshed keys nobody read (#861).
    """
    return f"{_source_name(source)}/"


def _source_name(source: str) -> str:
    return _safe_component(source, what="source").lower()


def _symbol_name(symbol: str) -> str:
    # One spelling store-wide, like asset_class/region: readers match
    # symbols case-insensitively, so writers canonicalize to uppercase —
    # "spy" and "SPY" must be one manifest entry, not two datasets whose
    # coverage find_dataset could split.
    return _safe_component(symbol, what="symbol").upper()


def store_root(data_root: str | Path) -> Path:
    """``<data_root>/ohlcv`` — the single place that knows the root name."""
    return Path(data_root) / "ohlcv"


def source_dir(data_root: str | Path, source: str) -> Path:
    return store_root(data_root) / _source_name(source)


_MANIFEST_FILENAME = "manifest.json"


def manifest_path(data_root: str | Path, source: str) -> Path:
    return source_dir(data_root, source) / _MANIFEST_FILENAME


def temp_sibling(path: Path) -> Path:
    """Publish-temp sibling of ``path``: ``.<name>.<pid>.tmp``.

    The pid-in-name contract is shared with the Dukascopy pipeline's
    orphan-temp cleanup (``data_tools/dukascopy/pipeline.py``
    ``_TMP_PID_RE``); both sides pin it at import time (#488).
    """
    return path.with_name(f".{path.name}.{os.getpid()}.tmp")


def tf_token(timeframe: str) -> str:
    """Platform timeframe string → file token (``1h`` → ``H1``)."""
    normalized = _platform_timeframe(timeframe)
    if normalized == "tick":
        return "TICK"
    if normalized == "s1":
        return "S1"
    if normalized == "mn1":
        return "MN1"
    match = _TOKEN_RE.fullmatch(normalized)
    if match is None:  # pragma: no cover - STORE_TIMEFRAMES guards this
        raise ValueError(f"Unknown OHLCV timeframe: {timeframe!r}")
    return f"{match.group(2).upper()}{match.group(1)}"


_PLATFORM_TF_CACHE: dict[str, str] = {}


def platform_timeframe(token: str) -> str:
    """File token → platform timeframe string (``H1`` → ``1h``)."""
    text = str(token or "").strip().upper()
    cached = _PLATFORM_TF_CACHE.get(text)
    if cached is not None:
        return cached
    if text == "TICK":
        result = "tick"
    elif text == "S1":
        result = "s1"
    elif text == "MN1":
        result = "mn1"
    else:
        match = _FILE_TOKEN_RE.fullmatch(text)
        if match is None:
            raise ValueError(f"Unknown OHLCV file token: {token!r}")
        unit, count = match.group(1).lower(), match.group(2)
        if unit not in _TOKEN_UNIT:
            raise ValueError(f"Unknown OHLCV file token: {token!r}")
        candidate = f"{count}{unit}"
        if candidate not in _PLATFORM_TIMEFRAMES:
            raise ValueError(f"Unknown OHLCV file token: {token!r}")
        result = candidate
    _PLATFORM_TF_CACHE[text] = result
    return result


# Every store timeframe must round-trip through the file-token spellings: a
# new ``STORE_TIMEFRAMES`` entry needs its ``tf_token``/``platform_timeframe``
# case (like ``mn1``→``MN1``) or publishing raises mid-write with no token
# (#488). Asserted at import so the vocabulary and the token grammar cannot
# drift apart silently.
for _tf in STORE_TIMEFRAMES:
    if platform_timeframe(tf_token(_tf)) != _platform_timeframe(_tf):
        raise ValueError(
            f"OHLCV timeframe {_tf!r} does not round-trip through "
            "tf_token/platform_timeframe; add its file-token spelling"
        )
del _tf


def data_path(
    data_root: str | Path,
    source: str,
    symbol: str,
    timeframe: str,
    *,
    segment: str = "",
) -> Path:
    """``<root>/<source>/<SYMBOL>/<SYMBOL>_<TF>[_{segment}].parquet``."""
    sym = _symbol_name(symbol)
    name = f"{sym}_{tf_token(timeframe)}"
    if str(segment or "").strip():
        name += f"_{_safe_component(segment, what='segment')}"
    return source_dir(data_root, source) / sym / f"{name}.parquet"


def parse_dataset_path(
    data_root: str | Path, path: str | Path
) -> tuple[str, str, str] | None:
    """``(source, symbol, filename)`` for a path inside the store, or None.

    The only place besides :func:`entry_for_path` that knows the store's
    three-component ``<source>/<SYMBOL>/<file>`` shape; callers must not
    re-derive it from path parts themselves.
    """
    try:
        resolved = Path(path).resolve()
        relative = resolved.relative_to(store_root(data_root).resolve())
    except (OSError, ValueError):
        return None
    parts = relative.parts
    if len(parts) != 3:
        return None
    return parts[0], parts[1], parts[2]


_MANIFEST_CACHE_LOCK = threading.Lock()
_MANIFEST_CACHE: dict[Path, tuple[tuple[int, int, int], Mapping[str, Any]]] = {}
_MANIFEST_CACHE_LIMIT = 64


def _manifest_stamp(path: Path) -> tuple[int, int, int] | None:
    """``(mtime_ns, size, inode)`` identifying one manifest's on-disk state."""
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size, stat.st_ino)


def _manifest_payload(data_root: str | Path, source: str) -> Mapping[str, Any]:
    """The shared cached manifest payload — READ-ONLY for callers.

    In-module hot paths (dataset listing, per-file path resolution) read
    through this so a multi-MB manifest is parsed once per process, not
    once per lookup. The returned mapping is shared process-wide and
    top-level-mutation-proof: in-place writes raise ``TypeError`` instead
    of silently corrupting every other reader. ``read_manifest`` exists
    for callers that need to mutate — it hands out a private deep copy.
    """
    path = manifest_path(data_root, source)
    stamp = _manifest_stamp(path)
    if stamp is not None:
        with _MANIFEST_CACHE_LOCK:
            cached = _MANIFEST_CACHE.get(path)
        if cached is not None and cached[0] == stamp:
            return cached[1]
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Corrupt OHLCV manifest {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"OHLCV manifest {path} is not a JSON object")
    shared = MappingProxyType(payload)
    # Cache only when the stamp survived the read: writers publish via
    # ``os.replace`` (inode always changes), so an unchanged stamp across
    # the read means the parsed content is the file the stamp describes.
    # A replace mid-read would otherwise pin new content to the old stamp.
    if stamp is not None and _manifest_stamp(path) == stamp:
        with _MANIFEST_CACHE_LOCK:
            if len(_MANIFEST_CACHE) >= _MANIFEST_CACHE_LIMIT:
                _MANIFEST_CACHE.clear()
            _MANIFEST_CACHE[path] = (stamp, shared)
    return shared


def read_manifest(data_root: str | Path, source: str) -> dict[str, Any]:
    """The source's ``manifest.json`` as a dict; ``{}`` only when absent.

    A present-but-corrupt manifest raises: reading it as empty would
    silently drop every declared dataset and produce wrong backtests.

    Returns a private deep copy of the cached payload, so callers may
    mutate the result freely without corrupting other readers. Callers
    that only inspect the manifest should use ``list_datasets`` /
    ``find_dataset`` / ``entry_for_path`` instead of paying for the copy.
    """
    # dict() unwraps the MappingProxyType — deepcopy cannot pickle it.
    return copy.deepcopy(dict(_manifest_payload(data_root, source)))


def write_manifest(
    data_root: str | Path, source: str, manifest: Mapping[str, Any]
) -> Path:
    """Atomically replace ``<source>/manifest.json`` (temp file + replace)."""
    path = manifest_path(data_root, source)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = temp_sibling(path)
    tmp.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    os.replace(tmp, path)
    return path


@contextlib.contextmanager
def manifest_update_lock(data_root: str | Path, source: str):
    """Serialize a manifest read-modify-write per source across processes.

    ``write_frame``/``register_file`` update ``manifest.json`` as a
    read-modify-write. The parquet write itself is atomic, but two
    concurrent writers for the same source (viewer download tasks,
    scheduler refresh, CLI) could each read a stale manifest and drop the
    other's entry — a silently missing dataset. An ``flock`` on a per-source
    lock file makes the critical section atomic across processes; the lock
    file sits next to the manifest and is never deleted. Linux-only, like
    the rest of the platform.
    """
    if fcntl is None:  # pragma: no cover - exercised only on Windows
        raise RuntimeError(
            "OHLCV manifest updates require a POSIX platform (fcntl); "
            "the Windows MT5 CI path is read-only"
        )
    src = _source_name(source)
    lock_path = source_dir(data_root, src) / ".manifest.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def default_asset_class(source: str, symbol: str) -> str:
    """Asset-class fallback for a source's manifests that predate the field.

    Writers that know a symbol's class should pass ``asset_class`` to
    :func:`write_frame` explicitly; this is the same per-source default table
    readers apply when a manifest entry lacks the key.
    """
    return _fallback_asset_class(_source_name(source), symbol)


def _fallback_asset_class(source: str, symbol: str) -> str:
    table = _DEFAULT_ASSET_CLASS_BY_SOURCE.get(source, {})
    return table.get(str(symbol).strip().upper(), "")


def _entry_asset_class(meta: Mapping[str, Any], source: str, symbol: str) -> str:
    # One spelling store-wide: consumers (sizing, slippage, the
    # data_source filter) compare asset_class without re-normalizing, so a
    # mixed-case manifest value is folded to lowercase on read.
    value = str(meta.get("asset_class") or "").strip().lower()
    if value:
        return value
    return _fallback_asset_class(source, symbol)


def _entry_source_symbol(meta: Mapping[str, Any], source: str, symbol: str) -> str:
    value = str(meta.get("source_symbol") or "").strip()
    if value:
        return value
    source_key = str(meta.get(f"{source}_symbol") or "").strip()
    return source_key or symbol


def _parse_dataset_filename(symbol: str, filename: str) -> tuple[str, str] | None:
    """``{SYMBOL}_{TF}.parquet`` / ``{SYMBOL}_{TF}_{seg}.parquet`` → (token, seg).

    The symbol is taken from the manifest key, so symbols containing
    underscores or token-like suffixes cannot be mis-split: the remainder
    after ``{symbol}_`` must start with a known file token.
    """
    if not filename.endswith(_PARQUET_SUFFIX):
        return None
    stem = filename[: -len(_PARQUET_SUFFIX)]
    prefix = f"{symbol}_"
    if not stem.startswith(prefix):
        return None
    rest = stem[len(prefix) :]
    token, _, segment = rest.partition("_")
    if token not in _ALL_FILE_TOKENS:
        return None
    return token, segment


_ALL_FILE_TOKENS = frozenset(tf_token(tf) for tf in _PLATFORM_TIMEFRAMES)


def _manifest_symbol_key(manifest: Mapping[str, Any], symbol: str) -> str | None:
    """The manifest's own key for ``symbol`` (case-insensitive fallback)."""
    if symbol in manifest:
        return symbol
    wanted = symbol.upper()
    for key in manifest:
        if str(key).upper() == wanted:
            return str(key)
    return None


def _file_stat(meta: Any) -> tuple[int, str, str]:
    if not isinstance(meta, Mapping):
        return 0, "", ""
    try:
        rows = int(meta.get("rows") or 0)
    except (TypeError, ValueError):
        rows = 0
    return rows, str(meta.get("first") or ""), str(meta.get("last") or "")


def _manifest_timestamp(raw: object):
    """Parse a manifest ``first``/``last`` stat; ``None`` when unparseable.

    Always returns a UTC-aware stamp so ``min``/``max`` across a dataset's
    files can never mix naive and aware values (which raises ``TypeError``).
    """
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        # Fast path: writers emit ISO-8601 strings.
        stamp = datetime.fromisoformat(text)
    except ValueError:
        try:
            stamp = pd.Timestamp(raw)
        except (TypeError, ValueError):
            return None
    if stamp.tzinfo is None:
        return stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc)


def _dataset_entries_for_symbol(
    src: str,
    symbol: str,
    meta: Mapping[str, Any],
    *,
    src_dir: str,
) -> list[DatasetEntry]:
    """Dataset entries for ONE manifest symbol (``symbol`` is the manifest key).

    ``entry_for_path`` resolves a single file through this so a lookup never
    rebuilds every dataset of a source; ``_dataset_entries_for_source`` is
    the whole-manifest loop over it. ``src_dir`` is the source directory as
    a string so file paths are built without repeated pathlib joins —
    listings touch tens of thousands of files.
    """
    files = meta.get("files")
    if not isinstance(files, Mapping):
        return []
    # Group the declared files by platform timeframe. File names carry
    # the token; anything unparseable is skipped here and reported by
    # validate_manifest.
    grouped: dict[str, list[str]] = {}
    for filename in files:
        parsed = _parse_dataset_filename(symbol, str(filename))
        if parsed is None:
            continue
        token, _segment = parsed
        try:
            timeframe = platform_timeframe(token)
        except ValueError:
            continue
        grouped.setdefault(timeframe, []).append(str(filename))

    path_prefix = f"{src_dir}/{symbol}/"
    entries: list[DatasetEntry] = []
    for timeframe, names in grouped.items():
        entries.append(
            _dataset_entry_for_timeframe(
                src, symbol, meta, timeframe, names,
                files=files, path_prefix=path_prefix,
            )
        )
    return entries


def _segment_file_stats(
    file_meta: Any,
) -> tuple[int, str, str, tuple[str, ...] | None]:
    """Row count, first/last timestamps and declared columns for one file."""
    file_rows, file_first, file_last = _file_stat(file_meta)
    declared_columns = (
        file_meta.get("columns") if isinstance(file_meta, Mapping) else None
    )
    columns = (
        tuple(str(c) for c in declared_columns)
        if isinstance(declared_columns, (list, tuple))
        else None
    )
    return file_rows, file_first, file_last, columns


def _dataset_entry_for_timeframe(
    src: str,
    symbol: str,
    meta: Mapping[str, Any],
    timeframe: str,
    names: list[str],
    *,
    files: Mapping[str, Any],
    path_prefix: str,
) -> DatasetEntry:
    """Aggregate one timeframe's declared files into a single entry."""
    rows = 0
    firsts: list = []
    lasts: list = []
    file_stats: dict[str, tuple[int, str, str]] = {}
    file_columns: dict[str, tuple[str, ...]] = {}
    canonical_name = f"{symbol}_{tf_token(timeframe)}.parquet"
    preferred: Path | None = None
    paths: list[Path] = []
    for filename in sorted(names):
        file_rows, file_first, file_last, columns = _segment_file_stats(
            files[filename]
        )
        rows += file_rows
        file_stats[filename] = (file_rows, file_first, file_last)
        if columns is not None:
            file_columns[filename] = columns
        path = Path(f"{path_prefix}{filename}")
        paths.append(path)
        if filename == canonical_name:
            preferred = path
        for raw, sink in ((file_first, firsts), (file_last, lasts)):
            stamp = _manifest_timestamp(raw)
            if stamp is not None:
                sink.append(stamp)
    first = min(firsts).isoformat() if firsts else ""
    last = max(lasts).isoformat() if lasts else ""
    return DatasetEntry(
        source=src,
        symbol=symbol,
        timeframe=timeframe,
        asset_class=_entry_asset_class(meta, src, symbol),
        region=str(meta.get("region") or "").strip().lower(),
        source_symbol=_entry_source_symbol(meta, src, symbol),
        path=preferred if preferred is not None else paths[0],
        rows=rows,
        first=first,
        last=last,
        segments=tuple(paths),
        file_stats=MappingProxyType(file_stats),
        file_columns=MappingProxyType(file_columns),
    )


def _dataset_entries_for_source(
    data_root: str | Path, source: str
) -> list[DatasetEntry]:
    """All manifest-declared datasets of one source (manifest-driven)."""
    return _dataset_entries_of_symbols(data_root, source, lambda _symbol: True)


def _dataset_entries_of_symbols(
    data_root: str | Path, source: str, wanted: Callable[[str], bool]
) -> list[DatasetEntry]:
    """Datasets of the manifest symbols ``wanted`` accepts, in manifest order.

    Building an entry is the expensive part, so a lookup of one symbol must
    not build the entries of a 20k-dataset store and filter them afterwards.
    """
    src = _source_name(source)
    manifest = _manifest_payload(data_root, src)
    src_dir = str(source_dir(data_root, src))
    entries: list[DatasetEntry] = []
    for manifest_symbol, meta in manifest.items():
        symbol = str(manifest_symbol)
        if not wanted(symbol) or not isinstance(meta, Mapping):
            continue
        entries.extend(_dataset_entries_for_symbol(src, symbol, meta, src_dir=src_dir))
    return entries


def _unmanifested_file_count(data_root: str | Path, source: str) -> int:
    """Parquet files on disk that no manifest entry declares (for the warning)."""
    src_dir = source_dir(data_root, source)
    if not src_dir.is_dir():
        return 0
    manifest = _manifest_payload(data_root, source)
    declared: set[str] = set()
    for meta in manifest.values():
        if isinstance(meta, Mapping) and isinstance(meta.get("files"), Mapping):
            for filename in meta["files"]:
                declared.add(str(filename))
    count = 0
    # scandir keeps dirent type info, so symbol dirs cost no extra stat and
    # file names are matched without Path/glob overhead — this walks every
    # symbol directory on large stores.
    try:
        with os.scandir(src_dir) as top:
            symbol_dirs = [entry.path for entry in top if entry.is_dir()]
    except OSError as exc:
        logger.debug("Could not scan OHLCV source %s for unmanifested files: %s", source, exc)
        return 0
    for symbol_dir in symbol_dirs:
        try:
            with os.scandir(symbol_dir) as files:
                for parquet in files:
                    if (
                        parquet.name.endswith(_PARQUET_SUFFIX)
                        and parquet.name not in declared
                    ):
                        count += 1
        except OSError as exc:
            logger.debug("Could not scan %s for unmanifested files: %s", symbol_dir, exc)
            continue
    return count


_UNMANIFESTED_LOCK = threading.Lock()
# manifest path -> stamp of the manifest its directory was last compared with
_UNMANIFESTED_CHECKED: dict[Path, tuple[int, int, int]] = {}


def _warn_unmanifested(data_root: str | Path, source: str) -> None:
    """Log how many files the manifest does not declare, once per manifest state.

    The count walks every symbol directory of the source, which no single
    dataset lookup should pay for. A source without a manifest is counted
    every time.
    """
    manifest = manifest_path(data_root, source)
    stamp = _manifest_stamp(manifest)
    if stamp is not None:
        with _UNMANIFESTED_LOCK:
            if _UNMANIFESTED_CHECKED.get(manifest) == stamp:
                return
            _UNMANIFESTED_CHECKED[manifest] = stamp
    count = _unmanifested_file_count(data_root, source)
    if count:
        logger.warning(
            "OHLCV source %s: %d parquet file(s) on disk are not in "
            "manifest.json and are ignored",
            source,
            count,
        )


def store_signature(data_root: str | Path) -> tuple[tuple[str, tuple[int, int, int] | None], ...]:
    """``(source, manifest stamp)`` for every source dir — the store's metadata fingerprint.

    Changes whenever a manifest appears, disappears or is rewritten (writers
    replace ``manifest.json`` atomically, so mtime/inode always move), and
    when a source directory is added or removed. Parquet files themselves
    are manifest-declared, so unmanifested disk churn does not change the
    signature — listings are manifest-driven by design.
    """
    root = store_root(data_root)
    if not root.is_dir():
        return ()
    signature: list[tuple[str, tuple[int, int, int] | None]] = []
    for child in sorted(root.iterdir(), key=lambda item: item.name):
        if not child.is_dir():
            continue
        # child is already a directory on disk — read its manifest directly
        # rather than re-validating the name through manifest_path (a stray
        # non-source directory must not break the signature).
        signature.append((child.name, _manifest_stamp(child / _MANIFEST_FILENAME)))
    return tuple(signature)


_LIST_CACHE_LOCK = threading.Lock()
_LIST_CACHE_LIMIT = 32
# (source, symbol, timeframe, store signature) -> entries; the signature makes
# every entry stale the moment any manifest changes.
_LIST_DATASETS_CACHE: dict[tuple[Any, ...], list[DatasetEntry]] = {}


def list_datasets(
    data_root: str | Path,
    *,
    source: str = "",
    symbol: str = "",
    timeframe: str = "",
) -> list[DatasetEntry]:
    """Manifest-driven dataset listing for the whole store or a subset.

    Files on disk that the manifest does not declare are ignored (one logged
    warning per source). ``symbol``/``timeframe`` filters compare case-
    insensitively on the platform timeframe spelling.

    Listings are cached per filter set and invalidated by
    :func:`store_signature` — rebuilding a 20k-dataset store costs seconds,
    so repeated lookups (per-symbol ``find_dataset`` calls, viewer scans)
    must not rescan the manifests.
    """
    root = store_root(data_root)
    if str(source or "").strip():
        sources = [_source_name(source)]
    elif root.is_dir():
        sources = sorted(
            child.name for child in root.iterdir() if child.is_dir()
        )
    else:
        sources = []

    wanted_symbol = str(symbol or "").strip().upper()
    wanted_timeframe = ""
    if str(timeframe or "").strip():
        # Unknown spellings simply match nothing (filter semantics).
        wanted_timeframe = normalize_timeframe(str(timeframe).strip())

    ohlcv_root = store_root(data_root)
    signature = tuple(
        (src, _manifest_stamp(ohlcv_root / src / _MANIFEST_FILENAME)) for src in sources
    )
    cache_key = (
        str(root),
        str(source or "").strip().lower(),
        wanted_symbol,
        wanted_timeframe,
        signature,
    )
    with _LIST_CACHE_LOCK:
        cached = _LIST_DATASETS_CACHE.pop(cache_key, None)
        if cached is not None:
            _LIST_DATASETS_CACHE[cache_key] = cached  # now the most recently used
    if cached is not None:
        return list(cached)

    entries: list[DatasetEntry] = []
    for src in sources:
        _warn_unmanifested(data_root, src)
        found = (
            _dataset_entries_of_symbols(
                data_root, src, lambda name: name.upper() == wanted_symbol
            )
            if wanted_symbol
            else _dataset_entries_for_source(data_root, src)
        )
        for entry in found:
            if wanted_timeframe and entry.timeframe != wanted_timeframe:
                continue
            entries.append(entry)

    with _LIST_CACHE_LOCK:
        # Drop the least recently used one: the listing of the whole store is
        # the expensive one, and a row of symbol lookups must not push it out.
        while len(_LIST_DATASETS_CACHE) >= _LIST_CACHE_LIMIT:
            del _LIST_DATASETS_CACHE[next(iter(_LIST_DATASETS_CACHE))]
        _LIST_DATASETS_CACHE[cache_key] = entries
    return list(entries)


def selection_rank(entry: DatasetEntry, symbol: str) -> tuple[Any, ...]:
    """The ``select_ohlcv_path`` ranking, now fed by manifest metadata.

    Public so non-engine readers (the viewer) pick the SAME dataset
    ``find_dataset`` would — one ranking, one source of truth.
    """
    # The retired path-based lookup compared lowercased components; manifest
    # values keep their case, so the plausibility checks lowercase here.
    asset_class = entry.asset_class.lower()
    if symbol in _METAL_SYMBOLS:
        asset_rank = 0 if asset_class == "metals" else 1
    elif len(symbol) == 6 and symbol.isalpha():
        asset_rank = 0 if asset_class == "forex" else 1
    else:
        # Equity- and index-like spellings — exchange-session instruments —
        # must not rank below "equity" copies. The spelling sets are the
        # canonical ones in shared.venue_calendar, the same sets slippage
        # and the exposure resolver read.
        plausible = (
            venue_calendar.US_EQUITY_ASSET_CLASSES
            | venue_calendar.INDEX_ASSET_CLASSES
        )
        asset_rank = 0 if asset_class in plausible else 1
    source_rank = _SOURCE_PRIORITY.get(entry.source, 4)
    return (
        asset_rank,
        source_rank,
        entry.source,
        entry.symbol,
        entry.timeframe,
        entry.path.as_posix(),
    )


def find_datasets(
    data_root: str | Path,
    symbol: str,
    *,
    timeframe: str = "",
    data_source: str = "",
) -> list[DatasetEntry]:
    """Ranked dataset candidates for ``symbol``, optionally one timeframe.

    ``symbol`` is required; a blank value raises ``ValueError``. ``timeframe``
    is optional: blank lists every stored timeframe, a known spelling is
    normalized, and an unknown spelling raises ``ValueError`` (same contract
    as :func:`find_dataset`). ``data_source`` keeps the historical
    ``select_ohlcv_path`` filter semantics: it matches source, asset class or
    region and an unmatched filter yields an empty list.
    """
    normalized_symbol = str(symbol or "").strip().upper()
    if not normalized_symbol:
        raise ValueError("find_datasets requires a non-empty symbol")
    normalized_timeframe = (
        _platform_timeframe(timeframe) if str(timeframe or "").strip() else ""
    )

    candidates = list_datasets(
        data_root, symbol=normalized_symbol, timeframe=normalized_timeframe
    )
    requested = str(data_source or "").strip().lower()
    if requested:
        candidates = [
            entry
            for entry in candidates
            if requested
            in {
                str(value).lower()
                for value in (entry.source, entry.asset_class, entry.region)
                if value
            }
        ]
    return sorted(
        candidates, key=lambda entry: selection_rank(entry, normalized_symbol)
    )


def find_dataset(
    data_root: str | Path,
    symbol: str,
    timeframe: str,
    *,
    data_source: str = "",
) -> DatasetEntry | None:
    """The deterministically chosen dataset for ``symbol``/``timeframe``.

    ``symbol`` and ``timeframe`` are required coordinates: a blank value or
    a timeframe that resolves to no platform timeframe raises
    ``ValueError``. An unknown ``symbol`` (no stored data) and a
    ``data_source`` filter that matches nothing are misses and return
    ``None``.

    With ``data_source`` only entries whose source, asset class or region
    matches (the historical ``select_ohlcv_path`` filter, quirks included)
    are considered; otherwise every source's copy competes under the
    preserved asset-class/source ranking with ties broken by name.
    """
    normalized_timeframe = _platform_timeframe(timeframe)
    candidates = find_datasets(
        data_root,
        symbol,
        timeframe=normalized_timeframe,
        data_source=data_source,
    )
    return candidates[0] if candidates else None


def entry_for_path(data_root: str | Path, path: str | Path) -> DatasetEntry | None:
    """The manifest dataset a stored parquet path belongs to, or None."""
    try:
        resolved = Path(path).resolve()
        relative = resolved.relative_to(store_root(data_root).resolve())
    except (OSError, ValueError):
        return None
    parts = relative.parts
    if len(parts) != 3:
        return None
    source, symbol, filename = parts
    try:
        # The source directory matches case-insensitively, exactly like the
        # ``source`` argument of find_dataset/list_datasets (``_source_name``
        # folds case); the symbol directory resolves through the manifest
        # key lookup and the file name must carry the stored symbol
        # spelling, so entry_for_path and find_dataset agree on the file.
        src = _source_name(source)
    except ValueError:
        return None
    manifest = _manifest_payload(data_root, src)
    key = _manifest_symbol_key(manifest, symbol)
    if key is None:
        return None
    meta = manifest.get(key)
    if not isinstance(meta, Mapping):
        return None
    parsed = _parse_dataset_filename(key, filename)
    if parsed is None:
        return None
    token, _segment = parsed
    try:
        timeframe = platform_timeframe(token)
    except ValueError:
        return None
    # Only this symbol's files are expanded — rebuilding every dataset of
    # the source per lookup made path resolution quadratic on large stores.
    src_dir = str(source_dir(data_root, src))
    for entry in _dataset_entries_for_symbol(src, key, meta, src_dir=src_dir):
        if entry.timeframe != timeframe:
            continue
        if filename in {segment.name for segment in entry.segments}:
            return entry
    return None


def segment_for_path(data_root: str | Path, path: str | Path) -> str:
    """The manifest segment label for a stored parquet path (``""`` if none)."""
    entry = entry_for_path(data_root, path)
    if entry is None:
        return ""
    prefix = f"{entry.symbol}_{tf_token(entry.timeframe)}"
    stem = Path(path).stem
    if stem == prefix:
        return ""
    if stem.startswith(f"{prefix}_"):
        return stem[len(prefix) + 1 :]
    return ""


def _read_segment_frames(
    paths: list[Path], *, declared: bool = False
) -> list[pd.DataFrame]:
    frames: list[pd.DataFrame] = []
    for path in paths:
        try:
            frame = pd.read_parquet(path)
        except FileNotFoundError:
            # Manifest-declared segments are a promise: a missing file would
            # silently shrink coverage, so it fails loudly like any other
            # read error. Only a bare-path probe may read as "no data".
            if declared or len(paths) > 1:
                raise
            logger.warning("OHLCV parquet missing: %s", path)
            continue
        frame.columns = [str(column).lower() for column in frame.columns]
        frames.append(frame)
    return frames


# ─── Date filter convention (F9) ────────────────────────────────────────────


def bound_has_time(value: str) -> bool:
    """Whether a date-filter bound carries a time component.

    Strip a trailing zone designator first so ``+00:00``'s colon cannot
    masquerade as a time separator and silently turn an end-of-day bound
    into midnight.
    """
    zone_stripped = re.sub(r"(?:Z|z|[+-]\d{2}:?\d{2})$", "", str(value).strip())
    return "T" in zone_stripped or "t" in zone_stripped or ":" in zone_stripped


def parse_date_bound(value: str, *, is_end: bool) -> pd.Timestamp:
    """Parse a ``start_date``/``end_date`` value into an inclusive filter bound.

    Decision Record (Cleanup 16-A, 2026-08-31): a date-only end boundary is
    inclusive of the full day. Concretely:

    - ``"2024-01-15"`` as a start bound → ``2024-01-15T00:00:00Z``;
    - ``"2024-01-15"`` as an end bound → ``2024-01-15T23:59:59.999999Z``;
    - a value carrying a time component (``"2024-01-15T14:30:00Z"``) is used
      as-is; naive timestamps are interpreted as UTC.

    Raises:
        ValueError: If ``value`` is empty or not parseable as a timestamp.
    """
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("Date filter value cannot be empty")

    normalized = raw.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"Invalid date filter value: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    # Date-only means no TIME component; ``bound_has_time`` strips a
    # trailing zone first so its colon cannot masquerade as a time
    # separator.
    if is_end and not bound_has_time(raw):
        parsed = parsed + timedelta(days=1) - timedelta(microseconds=1)
    return pd.Timestamp(parsed)


def apply_date_filter(
    frame: pd.DataFrame,
    *,
    start: str | None,
    end: str | None,
    timestamp_column: str = "timestamp",
) -> pd.DataFrame:
    """Filter ``frame`` to the inclusive [start, end] window (see F9 above).

    Empty/None bounds are treated as unbounded on that side. The frame must
    carry a UTC-convertible ``timestamp`` column.

    This must be the ONLY date filter applied to the frame. A caller that
    pre-filters with a bare-date string comparison (``df[df["timestamp"] <=
    end_date]``) truncates at midnight and reintroduces the F9 end-day
    truncation bug before this helper ever sees the data.
    """
    if start:
        frame = frame[
            frame[timestamp_column] >= parse_date_bound(start, is_end=False)
        ]
    if end:
        frame = frame[
            frame[timestamp_column] <= parse_date_bound(end, is_end=True)
        ]
    return frame


# ─── OHLCV column normalization (bid_/ask_-prefixed feeds) ─────────────────


def normalize_ohlcv_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Fill canonical ``open/high/low/close/volume`` from ``bid_*`` columns.

    In-memory counterpart of
    ``data_tools.download_grid_market_data.normalize_ohlcv_columns``
    (which rewrites parquet files and drops non-OHLCV columns -- unsuitable
    here because ``ask_*``/spread columns must survive for ask-side stop
    monitoring). Dukascopy index/energy feeds store ``bid_open/bid_high/...``
    (plus ``ask_*``) instead of, or alongside all-NaN, plain OHLC. Missing
    values are filled per-value from the ``bid_`` counterpart (the bid side
    is the conservative, MT5-chart equivalent series); existing non-null
    canonical values always win. All other columns pass through untouched.

    C-1: this helper is NON-MUTATING — it works on a copy and returns it.
    Callers must use the return value; the input frame is never modified
    in place.
    """
    frame = frame.copy()
    for canonical in ("open", "high", "low", "close", "volume"):
        bid_col = f"bid_{canonical}"
        if bid_col not in frame.columns:
            continue
        if canonical not in frame.columns:
            frame[canonical] = frame[bid_col].to_numpy()
        else:
            frame[canonical] = frame[canonical].fillna(frame[bid_col])
    return frame


#: Price windows kept in memory by :func:`frames_kept` take at most this much.
KEPT_FRAMES_MAX_BYTES = 256 * 1024 * 1024


class _KeptFrames:
    """The windows read so far, shared by everything inside :func:`frames_kept`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._users = 0
        self._frames: dict[tuple[Any, ...], pd.DataFrame] = {}
        self._bytes = 0

    def enter(self) -> None:
        with self._lock:
            self._users += 1

    def leave(self) -> None:
        with self._lock:
            self._users -= 1
            if self._users == 0:
                self._frames.clear()
                self._bytes = 0

    def key(
        self, paths: list[Path], start: str | None, end: str | None, columns: list[str] | None
    ) -> tuple[Any, ...] | None:
        """What a window is made of, or ``None`` when it is not to be kept.

        Taken before the files are read: a file replaced meanwhile has another
        state at the next look-up, and is read again.
        """
        if self._users == 0:
            return None
        try:
            states = [(str(path), path.stat()) for path in paths]
        except OSError:
            return None  # the read itself reports a missing file
        return (
            tuple((path, st.st_mtime_ns, st.st_size, st.st_ino) for path, st in states),
            start,
            end,
            None if columns is None else tuple(columns),
        )

    def get(self, key: tuple[Any, ...] | None) -> pd.DataFrame | None:
        with self._lock:
            frame = self._frames.get(key) if key is not None else None
        # A copy: strategies and engines may write into the frame they get.
        return None if frame is None else frame.copy()

    def add(self, key: tuple[Any, ...] | None, frame: pd.DataFrame) -> None:
        if key is None:
            return
        size = int(frame.memory_usage(deep=True).sum())
        if size > KEPT_FRAMES_MAX_BYTES:
            return
        kept = frame.copy()
        with self._lock:
            if (
                self._users > 0
                and key not in self._frames
                and self._bytes + size <= KEPT_FRAMES_MAX_BYTES
            ):
                self._frames[key] = kept
                self._bytes += size


_kept_frames = _KeptFrames()


@contextlib.contextmanager
def frames_kept() -> Iterator[None]:
    """Inside this block :func:`read_frame` reads an unchanged window once.

    For work that runs many backtests over a few windows (a study, a
    walk-forward, a grid). Usable as a decorator. The window's bounds are part
    of what is looked up, so a training window never answers for a validation
    or test window. Everything is dropped when the last block ends.
    """
    _kept_frames.enter()
    try:
        yield
    finally:
        _kept_frames.leave()


def read_frame(
    entry_or_path: DatasetEntry | str | Path,
    *,
    start: str | None = None,
    end: str | None = None,
    columns: list[str] | None = None,
) -> pd.DataFrame:
    """Load a dataset's frame: lowercase cols, UTC-sorted, bid-side canonical.

    ``open/high/low/close/volume`` are always present in the output — for
    two-sided files without plain columns they are the ``bid_*`` side (via
    :func:`normalize_ohlcv_frame`); ``bid_*``/``ask_*`` columns are kept.
    Segments are concatenated in order. ``start``/``end`` follow the shared
    date-filter convention (a date-only end bound is inclusive of the day).
    The caller owns the returned frame, also inside :func:`frames_kept`.
    """
    if isinstance(entry_or_path, DatasetEntry):
        paths = list(entry_or_path.segments) or [entry_or_path.path]
        declared = True
    else:
        paths = [Path(entry_or_path)]
        declared = False

    key = _kept_frames.key(paths, start, end, columns)
    kept = _kept_frames.get(key)
    if kept is not None:
        return kept

    frames = _read_segment_frames(paths, declared=declared)
    if not frames:
        return pd.DataFrame()
    frame = pd.concat(frames, ignore_index=True, sort=False)
    frame = normalize_ohlcv_frame(frame)
    if "timestamp" not in frame.columns:
        return pd.DataFrame()
    parsed = pd.to_datetime(frame["timestamp"], utc=True, errors="coerce")
    unparseable = int(parsed.isna().sum())
    if unparseable:
        logger.warning(
            "OHLCV read dropped %d row(s) with unparseable timestamps", unparseable
        )
    frame["timestamp"] = parsed
    frame = frame.dropna(subset=["timestamp"]).sort_values("timestamp")
    frame = apply_date_filter(frame, start=start, end=end)
    for column in OHLCV_COLUMNS:
        if column not in frame.columns:
            frame[column] = pd.NA
    if columns is not None:
        wanted = [str(column).lower() for column in columns]
        present = [column for column in wanted if column in frame.columns]
        frame = frame.loc[:, present]
    frame = frame.reset_index(drop=True)
    if not unparseable:  # otherwise every read keeps its warning
        _kept_frames.add(key, frame)
    return frame


def load_dataset(
    data_root: str | Path,
    symbol: str,
    timeframe: str,
    *,
    start: str | None = None,
    end: str | None = None,
    data_source: str = "",
    columns: list[str] | None = None,
) -> tuple[DatasetEntry | None, pd.DataFrame]:
    """Select and load the dataset ``find_dataset`` would choose.

    Returns ``(entry, frame)``; on a miss the entry is ``None`` and the frame
    is empty. This is the single select+read seam engines and tools should
    use instead of pairing ``find_dataset``/``read_frame`` at every call
    site. ``start``/``end``/``columns`` are forwarded to :func:`read_frame`.
    """
    entry = find_dataset(
        data_root, symbol, timeframe, data_source=data_source
    )
    if entry is None:
        return None, pd.DataFrame()
    return entry, read_frame(entry, start=start, end=end, columns=columns)


_TIMESTAMP_BOUNDARY_CANDIDATES = ("timestamp", "datetime", "date", "time")


def _timestamp_column_name(columns: list[str], requested: str | None) -> str | None:
    lowered = {str(column).lower(): str(column) for column in columns}
    if requested is not None:
        return lowered.get(str(requested).lower())
    for candidate in _TIMESTAMP_BOUNDARY_CANDIDATES:
        if candidate in lowered:
            return lowered[candidate]
    return None


def _boundary_timestamp(value: Any) -> pd.Timestamp | None:
    parsed = pd.to_datetime(value, utc=True, errors="coerce")
    return None if pd.isna(parsed) else pd.Timestamp(parsed)


def _row_group_edge_timestamp(
    parquet: Any, column_name: str, row_group_index: int, *, last: bool
) -> pd.Timestamp | None:
    group = parquet.read_row_group(row_group_index, columns=[column_name])
    if not group.num_rows:
        return None
    position = group.num_rows - 1 if last else 0
    return _boundary_timestamp(group.column(0)[position].as_py())


def _row_group_stat_timestamp(
    metadata: Any, column_index: int, row_group_index: int, boundary: str
) -> pd.Timestamp | None:
    stats = metadata.row_group(row_group_index).column(column_index).statistics
    if stats is None or not getattr(stats, "has_min_max", False):
        return None
    return _boundary_timestamp(stats.min if boundary == "min" else stats.max)


def _stats_only_bounds(
    metadata: Any, column_index: int
) -> tuple[pd.Timestamp, pd.Timestamp] | None:
    """Bounds from row-group statistics alone — no row-group data is read.

    The historical ``timestamp_bounds`` contract: a file whose *every* row
    group carries min/max statistics yields their min/max, and a file with
    incomplete statistics yields ``None`` so callers fall back to a real
    read instead of trusting partial metadata. A statistic that exists but
    does not parse counts as incomplete and takes the whole file with it —
    partial metadata must never stand in for a real read.
    """
    lows: list[pd.Timestamp] = []
    highs: list[pd.Timestamp] = []
    for row_group_index in range(metadata.num_row_groups):
        stats = metadata.row_group(row_group_index).column(column_index).statistics
        if stats is None or not getattr(stats, "has_min_max", False):
            return None
        low = _boundary_timestamp(stats.min)
        high = _boundary_timestamp(stats.max)
        if low is None or high is None:
            return None
        lows.append(low)
        highs.append(high)
    if not lows:
        return None
    return min(lows), max(highs)


def _edge_bound_timestamp(
    parquet: Any,
    column_name: str,
    metadata: Any,
    column_index: int,
    boundary: str,
    *,
    verify_edges: bool,
) -> pd.Timestamp | None:
    """Boundary-row timestamp for ``boundary`` ("min"→first row, "max"→last).

    The leading edge is read only when the first row group lacks its min
    statistic — only the trailing edge can go stale, because that is where
    appends land. ``verify_edges=True`` therefore always cross-checks the
    last row of the final row group against its statistic (resume/coverage
    callers must not rewind to a stale max); ``verify_edges=False`` reads the
    trailing edge only when its statistic is missing (catalog summaries).
    """
    last_group = metadata.num_row_groups - 1
    row_group_index = last_group if boundary == "max" else 0
    stat = _row_group_stat_timestamp(metadata, column_index, row_group_index, boundary)
    tail_check = boundary == "max" and verify_edges
    if stat is not None and not tail_check:
        return None
    return _row_group_edge_timestamp(
        parquet, column_name, row_group_index, last=boundary == "max"
    )


def timestamp_bounds_from_parquet(
    parquet: Any,
    *,
    timestamp_column: str | None = "timestamp",
    verify_edges: bool = True,
    stats_only: bool = False,
) -> tuple[pd.Timestamp, pd.Timestamp] | None:
    """(min, max) timestamp bounds from an open ``pyarrow.parquet.ParquetFile``.

    ``timestamp_column`` names the column to read; ``None`` auto-selects the
    first timestamp-like column (``timestamp``, ``datetime``, ``date``,
    ``time``). Three caller rules, all statistics-first:

    - ``stats_only=True`` never reads row-group data and returns ``None``
      unless every row group carries min/max statistics — the store contract
      behind :func:`timestamp_bounds`, where a partial-metadata answer must
      not replace a real read.
    - ``verify_edges=True`` (the resume/coverage default) takes the max from
      the final row group's statistic cross-checked against its actual last
      row — the only edge a stale statistic can understate — so a resume
      point can never sit past a stored bar. The first row is read only when
      the leading row group lacks its min statistic.
    - ``verify_edges=False`` reads a boundary row only when that row group
      lacks the matching statistic (cheap catalog summaries).

    Returns ``None`` when the file has no rows or no parseable timestamp
    bound.
    """
    metadata = parquet.metadata
    if metadata is None or metadata.num_rows == 0 or metadata.num_row_groups == 0:
        return None
    columns = [str(name) for name in parquet.schema_arrow.names]
    selected = _timestamp_column_name(columns, timestamp_column)
    if selected is None:
        return None
    column_index = columns.index(selected)

    if stats_only:
        return _stats_only_bounds(metadata, column_index)

    last_group = metadata.num_row_groups - 1
    lows: list[pd.Timestamp] = []
    highs: list[pd.Timestamp] = []
    # Only the boundary row groups count: one out-of-order row group must
    # not inflate the coverage a resume or a gap check acts on.
    for row_group_index, boundary in ((0, "min"), (last_group, "max")):
        stat = _row_group_stat_timestamp(
            metadata, column_index, row_group_index, boundary
        )
        if stat is not None:
            (lows if boundary == "min" else highs).append(stat)
    first_edge = _edge_bound_timestamp(
        parquet, selected, metadata, column_index, "min", verify_edges=verify_edges
    )
    if first_edge is not None:
        lows.append(first_edge)
    last_edge = _edge_bound_timestamp(
        parquet, selected, metadata, column_index, "max", verify_edges=verify_edges
    )
    if last_edge is not None:
        highs.append(last_edge)

    if not lows or not highs:
        return None
    return min(lows), max(highs)


def parquet_timestamp_bounds(
    path: str | Path,
    *,
    timestamp_column: str | None = "timestamp",
    verify_edges: bool = True,
    stats_only: bool = False,
) -> tuple[pd.Timestamp, pd.Timestamp] | None:
    """Cheap (min, max) timestamp bounds for one parquet file.

    Opens the file and delegates to :func:`timestamp_bounds_from_parquet`;
    unreadable files raise so callers can decide whether that is a warning or
    a hard error.
    """
    import pyarrow.parquet as pq

    parquet = pq.ParquetFile(str(path))
    return timestamp_bounds_from_parquet(
        parquet,
        timestamp_column=timestamp_column,
        verify_edges=verify_edges,
        stats_only=stats_only,
    )


def timestamp_bounds(path: str | Path) -> tuple[pd.Timestamp, pd.Timestamp] | None:
    """(min, max) timestamp of a store parquet, or None when unavailable.

    Thin store-facing wrapper over :func:`parquet_timestamp_bounds`: it keeps
    the historical "unreadable means no bounds" contract for manifest
    validation and coverage fallbacks, and reads no row-group data — files
    whose statistics are incomplete yield ``None`` so callers fall back to a
    real read. That keeps coverage checks (``runner.universe_provenance``)
    and manifest validation metadata-only even for index-sized universes.
    """
    try:
        return parquet_timestamp_bounds(path, stats_only=True)
    except (OSError, ValueError, IndexError, AttributeError, KeyError):
        return None


def dataset_bounds(entry: DatasetEntry) -> tuple[pd.Timestamp, pd.Timestamp] | None:
    """(first, last) coverage of a dataset as UTC timestamps.

    The manifest's ``first``/``last`` win; when either is missing or
    unparseable the row-group statistics of the segment files are used for
    both bounds. None when no bound can be established.
    """
    parsed: list[pd.Timestamp | None] = []
    for raw in (entry.first, entry.last):
        timestamp: pd.Timestamp | None = None
        if str(raw or "").strip():
            try:
                candidate = pd.Timestamp(raw)
                timestamp = (
                    candidate.tz_localize("UTC")
                    if candidate.tzinfo is None
                    else candidate.tz_convert("UTC")
                )
            except (ValueError, TypeError, OverflowError):
                timestamp = None
        parsed.append(timestamp)
    if parsed[0] is not None and parsed[1] is not None:
        return parsed[0], parsed[1]

    lows: list[pd.Timestamp] = []
    highs: list[pd.Timestamp] = []
    for segment in entry.segments or (entry.path,):
        bounds = timestamp_bounds(segment)
        if bounds is None:
            return None
        lows.append(bounds[0])
        highs.append(bounds[1])
    if not lows:
        return None
    return min(lows), max(highs)


def declared_stat_problems(path: str | Path, file_meta: Any) -> list[str]:
    """Differences between a parquet file and its manifest ``files`` entry.

    Compares ``rows``, ``first`` and ``last``; a stat the entry does not
    declare is not checked. Timestamps are compared as instants because the
    writers spell them differently (``str`` vs ``isoformat``). ``columns`` is
    left out on purpose: the Dukascopy pipeline skips a rewrite when only the
    column names differ, so the entry may legitimately name others than the
    file. Reads the footer, plus one boundary row group where it carries no
    timestamp statistics.
    """
    import pyarrow.parquet as pq

    meta = file_meta if isinstance(file_meta, Mapping) else {}
    try:
        parquet = pq.ParquetFile(str(path))
        actual_rows = int(parquet.metadata.num_rows)
        # Every row group's statistics; the boundary rows only when some are missing.
        bounds = timestamp_bounds_from_parquet(
            parquet, stats_only=True
        ) or timestamp_bounds_from_parquet(parquet, verify_edges=False)
    except (OSError, ValueError) as exc:
        return [f"unreadable ({type(exc).__name__})"]
    problems: list[str] = []
    expected_rows = meta.get("rows")
    if expected_rows is not None and actual_rows != expected_rows:
        problems.append(f"rows mismatch (manifest {expected_rows}, file {actual_rows})")
    for name, actual in zip(("first", "last"), bounds or (), strict=False):
        expected = meta.get(name)
        # An unparseable stat is None here and so differs from every bar.
        if expected and _boundary_timestamp(expected) != actual:
            problems.append(f"{name} mismatch (manifest {expected}, file {actual})")
    return problems


def _parquet_row_count(path: Path) -> int | None:
    import pyarrow.parquet as pq

    try:
        return int(pq.ParquetFile(str(path)).metadata.num_rows)
    except (OSError, ValueError, AttributeError):
        return None


def _validate_symbol_meta(
    data_root: str | Path, source: str, symbol: str, meta: Any
) -> list[str]:
    problems: list[str] = []
    label = f"{source}/{symbol}"
    if not isinstance(meta, Mapping):
        return [f"{label}: manifest entry is not an object"]
    files = meta.get("files")
    if not isinstance(files, Mapping) or not files:
        problems.append(f"{label}: missing required 'files' mapping")
        files = {}
    asset_class = _entry_asset_class(meta, source, symbol)
    if not asset_class:
        problems.append(f"{label}: no asset_class (manifest or source default)")
    for filename, file_meta in files.items():
        parsed = _parse_dataset_filename(symbol, str(filename))
        if parsed is None:
            problems.append(f"{label}: unparseable file name {filename!r}")
            continue
        token, _segment = parsed
        try:
            platform_timeframe(token)
        except ValueError:
            problems.append(f"{label}: unknown TF token in {filename!r}")
        path = source_dir(data_root, source) / symbol / str(filename)
        if not path.is_file():
            problems.append(f"{label}: declared file missing on disk: {filename}")
            continue
        problems.extend(
            f"{label}: {filename} {problem}"
            for problem in declared_stat_problems(path, file_meta)
        )
    return problems


def validate_manifest(data_root: str | Path, source: str) -> list[str]:
    """Manifest problems for one source: missing files, stat mismatches, bad names."""
    src = _source_name(source)
    path = manifest_path(data_root, src)
    if not path.is_file():
        return [f"{src}: manifest.json missing"]
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"{src}: manifest.json unreadable: {exc}"]
    if not isinstance(payload, dict):
        return [f"{src}: manifest.json is not a JSON object"]
    problems: list[str] = []
    for symbol, meta in payload.items():
        problems.extend(_validate_symbol_meta(data_root, src, str(symbol), meta))
    return problems


def _validate_write_frame(
    frame: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.Series]:
    """Lowercase columns and enforce the write contract; returns (frame, ts)."""
    frame = frame.copy()
    frame.columns = [str(column).lower() for column in frame.columns]
    if "timestamp" not in frame.columns:
        raise ValueError("write_frame requires a 'timestamp' column")
    has_plain = all(column in frame.columns for column in ("open", "high", "low", "close"))
    has_bid = all(
        f"bid_{column}" in frame.columns for column in ("open", "high", "low", "close")
    )
    if not (has_plain or has_bid):
        raise ValueError(
            "write_frame requires open/high/low/close columns, plain or bid_-prefixed"
        )
    _validate_ohlc_values(frame)
    timestamps = pd.to_datetime(frame["timestamp"], utc=True, errors="coerce")
    if timestamps.isna().any():
        raise ValueError("write_frame timestamps must all be valid")
    if not timestamps.is_unique:
        raise ValueError("write_frame timestamps must be unique")
    if not timestamps.is_monotonic_increasing:
        raise ValueError("write_frame timestamps must be sorted ascending")
    return frame, timestamps


def _validate_ohlc_values(frame: pd.DataFrame) -> None:
    """OHLC columns must be numeric; ±inf is never a valid price.

    NaN is the missing-bar convention — engines handle gapped and sparse
    data (including partially null auxiliary sides), so it is allowed in
    every position. Values are coerced with ``to_numeric`` so non-numeric
    sentinels (``"abc"``) are rejected as corrupt rather than silently
    becoming NaN, while ``"inf"`` parses to a non-finite value. ``volume``
    is checked too — NaN stays allowed for no-volume instruments.
    """
    for column in frame.columns:
        if column not in _VALUE_CHECKED_COLUMNS:
            continue
        raw = frame[column]
        numeric = pd.to_numeric(raw, errors="coerce")
        if (numeric.isna() & raw.notna()).any():
            raise ValueError(f"write_frame {column} contains non-numeric values")
        if numeric.isin([float("inf"), float("-inf")]).any():
            raise ValueError(f"write_frame {column} contains non-finite values")


def validate_write_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """The :func:`write_frame` column/timestamp contract, without writing.

    Returns the lowercased frame ``write_frame`` would store and raises
    ``ValueError`` on the same violations, so callers (the layout
    migration's ``--dry-run``) can prove a frame is writable without
    touching disk.
    """
    checked, _timestamps = _validate_write_frame(frame)
    return checked


def write_frame(
    data_root: str | Path,
    source: str,
    symbol: str,
    timeframe: str,
    frame: pd.DataFrame,
    *,
    asset_class: str,
    region: str = "",
    source_symbol: str = "",
    segment: str = "",
    extra_meta: Mapping[str, Any] | None = None,
) -> Path:
    """Write one dataset file atomically and update the source manifest.

    Validates the column contract (``timestamp`` plus OHLC — plain or
    ``bid_``-prefixed — always; ``volume``/``ask_*`` optional) and requires
    sorted, unique, UTC timestamps. ``rows``/``first``/``last`` are recomputed
    from the frame, never trusted from the caller. The manifest is written
    after the data file, also atomically.

    The manifest update is a read-modify-write serialized per source by an
    ``flock`` (see :func:`manifest_update_lock`), so concurrent writers —
    viewer download tasks, scheduler refresh, CLI — cannot drop each
    other's entries.
    """
    src = _source_name(source)
    sym = _symbol_name(symbol)
    path = data_path(data_root, src, sym, timeframe, segment=segment)
    checked, timestamps = _validate_write_frame(frame)

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = temp_sibling(path)
    try:
        checked.to_parquet(tmp, index=False)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

    with manifest_update_lock(data_root, src):
        # _manifest_payload is the shared cached dict — copy before
        # mutating so uncommitted entries never leak to other readers.
        manifest = copy.deepcopy(dict(_manifest_payload(data_root, src)))
        meta = manifest.get(sym)
        if not isinstance(meta, dict):
            meta = {}
            manifest[sym] = meta
        files = meta.get("files")
        if not isinstance(files, dict):
            files = {}
            meta["files"] = files
        files[path.name] = {
            "rows": len(checked),
            "first": str(timestamps.min()),
            "last": str(timestamps.max()),
            # Manifest-driven listings report the schema (e.g. the viewer's
            # two-sided ``bid_*``/``ask_*`` marker) without opening the
            # parquet - the whole point of #507's manifest fast path.
            "columns": [str(c) for c in checked.columns],
        }
        meta["asset_class"] = str(asset_class or "").strip().lower()
        meta["region"] = str(region or "").strip().lower()
        meta["source_symbol"] = str(source_symbol or "").strip() or sym
        if extra_meta:
            for key, value in extra_meta.items():
                meta[str(key)] = value
        write_manifest(data_root, src, manifest)
    return path


def register_file(
    data_root: str | Path,
    source: str,
    symbol: str,
    timeframe: str,
    path: str | Path,
    *,
    asset_class: str,
    region: str = "",
    source_symbol: str = "",
    segment: str = "",
    extra_meta: Mapping[str, Any] | None = None,
) -> Path:
    """Declare an already-written parquet in the source manifest.

    ``rows``/``first``/``last`` are recomputed from the file's parquet
    metadata and timestamp statistics — never trusted from the caller. Use
    this for byte-identical copies (aliases) where re-writing the frame
    through :func:`write_frame` would be wasted I/O; ``write_frame`` remains
    the writer for frames held in memory.

    The manifest update uses the same per-source ``flock`` as
    :func:`write_frame`.
    """
    src = _source_name(source)
    sym = _symbol_name(symbol)
    target = Path(path)
    expected = data_path(data_root, src, sym, timeframe, segment=segment)
    if target.resolve() != expected.resolve():
        raise ValueError(f"register_file path {target} is not {expected}")
    if not target.is_file():
        raise ValueError(f"register_file target does not exist: {target}")

    rows = _parquet_row_count(target)
    bounds = timestamp_bounds(target)
    columns: list[str] = []
    try:
        import pyarrow.parquet as pq

        columns = [str(c) for c in pq.ParquetFile(str(target)).schema_arrow.names]
    except Exception as exc:  # noqa: BLE001 - schema is advisory; rows/bounds already guard
        logger.warning(
            "register_file could not read parquet schema for %s: %s",
            target,
            exc,
        )
        columns = []
    with manifest_update_lock(data_root, src):
        # See write_frame: the cached manifest payload must not be mutated.
        manifest = copy.deepcopy(dict(_manifest_payload(data_root, src)))
        meta = manifest.get(sym)
        if not isinstance(meta, dict):
            meta = {}
            manifest[sym] = meta
        files = meta.get("files")
        if not isinstance(files, dict):
            files = {}
            meta["files"] = files
        files[expected.name] = {
            "rows": rows or 0,
            "first": bounds[0].isoformat() if bounds else "",
            "last": bounds[1].isoformat() if bounds else "",
            "columns": columns,
        }
        meta["asset_class"] = str(asset_class or "").strip().lower()
        meta["region"] = str(region or "").strip().lower()
        meta["source_symbol"] = str(source_symbol or "").strip() or sym
        if extra_meta:
            for key, value in extra_meta.items():
                meta[str(key)] = value
        write_manifest(data_root, src, manifest)
    return target
