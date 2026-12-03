"""Migrate the legacy OHLCV layout into the manifest layout (#471).

Old layout::

    <src>/ohlcv/{source}/{asset_class}/[{region}/]{symbol}/{tf}.parquet
    <src>/ohlcv/{source}/{asset_class}/[{region}/]{symbol}/{tf}_{bid,ask}.parquet
    <src>/ohlcv/{source}/{asset_class}/[{region}/]{symbol}/{tf}_{YYYY}_{MM}.parquet
    <src>/ohlcv/{source}/{asset_class}/{symbol}.parquet          # flat 1d variant

New layout (written through :func:`shared.ohlcv_store.write_frame`)::

    <dst>/ohlcv/<source>/manifest.json
    <dst>/ohlcv/<source>/<SYMBOL>/<SYMBOL>_<TF>.parquet
    <dst>/ohlcv/<source>/<SYMBOL>/<SYMBOL>_<TF>_<YYYY>_<MM>.parquet

``_bid``/``_ask`` split files are merged into ONE two-sided frame
(``bid_*``/``ask_*`` columns) before writing. ``asset_class``/``region`` are
taken from the old path. A symbol that appears under more than one
(asset_class, region) pair within a source is a collision. A collision is
resolved only when every copy shares ONE region and the asset classes
include ``etf`` with no class outside ``equity``/``etf``/``index`` (e.g.
SPY filed under all three in the US tree): the copy with the longest
coverage (earliest first timestamp, then most rows) is kept and written
with ``asset_class="etf"``. Every other collision — including a
cross-region one — is skipped and reported, never silently merged: the
new layout keys symbols uniquely per source. Any target that cannot be
read, merged, validated or written is a failure: it is reported and the
run exits non-zero. ``--dry-run`` runs the same read/merge/validation
checks, so a clean dry run implies a clean real run apart from I/O errors.
Nothing is ever deleted.

Usage::

    python -m scripts.migrate_ohlcv_layout \
        --src /mnt/data/ohlcv --dst /new/data/ohlcv \
        [--source dukascopy ...] [--skip-source dukascopy] [--dry-run]
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

# isort: split

# --- import-origin guard ---
# `shared` must resolve to this checkout, not the installed package. The mechanism lives in
# scripts/import_origin.py; only the invocation is per script. scripts/ goes on sys.path - never
# the repo root, which would repair `import shared` and defeat the guard - so a direct run is
# refused (exit 2) instead of mutating another tree's schema. See
# tests/test_script_import_origin.py; run as:
#     python -m scripts.migrate_ohlcv_layout
import sys as _sys
from pathlib import Path as _path

_scripts_dir = str(_path(__file__).resolve().parent)
if _scripts_dir not in _sys.path:
    _sys.path.insert(0, _scripts_dir)
import import_origin as _guard

_guard.ensure_own_checkout("migrate_ohlcv_layout")
# --- end import-origin guard ---
from shared import ohlcv_store
from shared.constants import GRID_TIMEFRAME_ALIASES, STORE_TIMEFRAMES, normalize_timeframe

_OHLCV_COLUMNS = ("open", "high", "low", "close", "volume")
_PARQUET_SUFFIX = ".parquet"

#: Old on-disk timeframe spellings → platform timeframe. Covers the canonical
#: STORE_TIMEFRAMES stems plus every alias the downloaders ever wrote
#: (JForex ``m1``/``h1``/``d1``/``w1`` stems, grid CLI spellings).
_OLD_TF_ALIASES: dict[str, str] = {
    **GRID_TIMEFRAME_ALIASES,
    "w1": "1w",
    "tick": "tick",
    "s1": "s1",
}

_SEGMENT_RE = re.compile(r"^(?P<tf>.+)_(?P<segment>\d{4}_\d{2})$")


@dataclass
class _SideFrames:
    """The parquet frames collected for one (symbol, tf, segment) target."""

    plain: pd.DataFrame | None = None
    bid: pd.DataFrame | None = None
    ask: pd.DataFrame | None = None


@dataclass
class MigrationReport:
    """What the run did (or would do, under --dry-run)."""

    written: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    collisions: list[str] = field(default_factory=list)
    resolved: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    per_source: dict[str, dict[str, int]] = field(default_factory=dict)

    def summary_lines(self) -> list[str]:
        lines = ["per-source summary:"]
        for source in sorted(self.per_source):
            counts = self.per_source[source]
            lines.append(
                f"  {source}: written={counts.get('written', 0)} "
                f"skipped={counts.get('skipped', 0)} "
                f"collisions={counts.get('collisions', 0)} "
                f"resolved={counts.get('resolved', 0)} "
                f"failed={counts.get('failed', 0)}"
            )
        for kind, items in (
            ("collision", self.collisions),
            ("resolved", self.resolved),
            ("skipped", self.skipped),
            ("failed", self.failures),
        ):
            lines.extend(f"  {kind}: {item}" for item in items)
        if (
            not self.written
            and not self.skipped
            and not self.collisions
            and not self.failures
        ):
            lines.append("  (nothing to migrate)")
        return lines


def _old_timeframe(stem: str) -> tuple[str, str] | None:
    """Old file stem → (platform timeframe, segment).

    Accepts ``{tf}``, ``{tf}_{YYYY}_{MM}`` and the alias spellings the
    downloaders wrote (``m1``, ``h1``, ``w1``, …). Returns None for stems
    that cannot be mapped — the caller reports them as skipped.
    """
    text = stem.strip().lower()
    segment = ""
    segment_match = _SEGMENT_RE.match(text)
    if segment_match is not None:
        text = segment_match.group("tf")
        segment = segment_match.group("segment")
    normalized = normalize_timeframe(text)
    if normalized not in STORE_TIMEFRAMES:
        normalized = _OLD_TF_ALIASES.get(text, "")
    if normalized not in STORE_TIMEFRAMES:
        return None
    return normalized, segment


def _classify_old_file(rel_parts: list[str]) -> tuple[str, str, str, str, str] | None:
    """Map an old-layout path (relative to the src root, file included) to
    ``(asset_class, region, symbol, timeframe, segment)``.

    Returns None when the path does not match the old layout or the file
    stem cannot be mapped to a platform timeframe — the caller reports it
    as skipped.
    """
    if len(rel_parts) < 3 or not rel_parts[-1].endswith(_PARQUET_SUFFIX):
        return None
    asset_class = rel_parts[1]
    filename = rel_parts[-1]
    # Flat variant: {source}/{asset_class}/{symbol}.parquet → implicit 1d.
    if len(rel_parts) == 3:
        symbol = filename[: -len(_PARQUET_SUFFIX)]
        if not symbol or "." in symbol or _old_timeframe(symbol) is not None:
            return None
        return asset_class, "", symbol, "1d", ""
    if len(rel_parts) == 4:
        region, symbol = "", rel_parts[2]
    elif len(rel_parts) == 5:
        region, symbol = rel_parts[2], rel_parts[3]
    else:
        return None
    stem = filename[: -len(_PARQUET_SUFFIX)]
    prefix = f"{symbol}_"
    if stem.lower().startswith(prefix.lower()):
        stem = stem[len(prefix) :]
    base_stem, _side = _strip_side_suffix(stem)
    parsed = _old_timeframe(base_stem)
    if parsed is None:
        return None
    timeframe, segment = parsed
    return asset_class, region, symbol, timeframe, segment


def _strip_side_suffix(stem: str) -> tuple[str, str]:
    """``h1_bid`` → ("h1", "bid"); ``1h`` → ("1h", "")."""
    lowered = stem.lower()
    for side in ("_bid", "_ask"):
        if lowered.endswith(side):
            return stem[: -len(side)], side[1:]
    return stem, ""


def _read_old_frame(path: Path) -> pd.DataFrame:
    frame = pd.read_parquet(path)
    frame.columns = [str(column).lower() for column in frame.columns]
    return frame


def _merge_side_frames(frames: _SideFrames) -> pd.DataFrame:
    """Merge plain/bid/ask frames into one frame for ``write_frame``.

    With split sides the result carries ``bid_*``/``ask_*`` columns; the
    canonical ``open..volume`` come from the plain frame when present, else
    the bid side, else the ask side.
    """
    parts: list[pd.DataFrame] = []
    plain = frames.plain
    if plain is not None:
        parts.append(plain)
    for side, frame in (("bid", frames.bid), ("ask", frames.ask)):
        if frame is None:
            continue
        renamed = frame.copy()
        renamed.columns = [
            column if column == "timestamp" else f"{side}_{column}"
            for column in renamed.columns
        ]
        parts.append(renamed)
    if not parts:
        raise ValueError("nothing to merge")
    merged = parts[0]
    for extra in parts[1:]:
        merged = merged.merge(extra, on="timestamp", how="outer")
    merged = merged.sort_values("timestamp").reset_index(drop=True)
    if plain is None:
        # No canonical columns stored: expose the bid side (else ask) as
        # open/high/low/close/volume so engines keep working.
        source_side = "bid" if frames.bid is not None else "ask"
        for column in _OHLCV_COLUMNS:
            side_column = f"{source_side}_{column}"
            if side_column in merged.columns and column not in merged.columns:
                merged[column] = merged[side_column]
    return merged


def _collect_source(
    src_root: Path, source: str
) -> tuple[dict[tuple[str, str, str, str], dict[str, object]], list[str]]:
    """Group a source's old-layout parquets into write targets.

    Returns ``{(symbol, asset_class, region, tf|segment): {symbol,
    timeframe, segment, asset_class, region, frames: {plain|bid|ask: path}}}``
    plus skipped-file descriptions.
    """
    targets: dict[tuple[str, str, str, str], dict[str, object]] = {}
    skipped: list[str] = []
    source_dir = src_root / source
    for parquet in sorted(source_dir.rglob("*.parquet")):
        rel = parquet.relative_to(src_root).parts
        classified = _classify_old_file(list(rel))
        if classified is None:
            skipped.append(f"{source}: unrecognized file {parquet}")
            continue
        asset_class, region, symbol, timeframe, segment = classified
        # Canonical store spellings (symbol upper, class/region lower) so
        # case variants of one ticker group into a single collision
        # candidate instead of overwriting each other at write time.
        asset_class = asset_class.strip().lower()
        region = region.strip().lower()
        symbol = symbol.strip().upper()
        stem = parquet.name[: -len(_PARQUET_SUFFIX)]
        prefix = f"{symbol}_"
        if stem.lower().startswith(prefix.lower()):
            stem = stem[len(prefix) :]
        _base, side = _strip_side_suffix(stem)
        slot = side if side in {"bid", "ask"} else "plain"
        # asset_class/region are part of the key so the same symbol under two
        # old layouts lands in two targets — that is exactly the collision
        # the migration must refuse to merge silently.
        key = (symbol, asset_class, region, f"{timeframe}|{segment}")
        target = targets.setdefault(
            key,
            {
                "symbol": symbol,
                "timeframe": timeframe,
                "segment": segment,
                "asset_class": asset_class,
                "region": region,
                "frames": {},
            },
        )
        slots = target["frames"]
        assert isinstance(slots, dict)
        if slot in slots:
            skipped.append(
                f"{source}: duplicate {slot} file for {symbol}/{timeframe} "
                f"({parquet.name})"
            )
            continue
        slots[slot] = parquet
    return targets, skipped


def _parquet_first_rows(path: Path) -> tuple[pd.Timestamp, int]:
    """(first timestamp, row count) of one old-layout parquet.

    Row-group statistics answer both without a full read; when the timestamp
    stats are missing the timestamp column alone is read.
    """
    import pyarrow.parquet as pq

    try:
        parquet = pq.ParquetFile(str(path))
        rows = int(parquet.metadata.num_rows)
    except (OSError, ValueError) as exc:
        # Unreadable metadata must not silently zero the row count: it
        # could lose a coverage tie-break and pick the wrong winner.
        raise ValueError(f"cannot read parquet metadata from {path}: {exc}") from exc
    bounds = ohlcv_store.timestamp_bounds(path)
    if bounds is not None:
        if pd.isna(bounds[0]):
            raise ValueError(f"cannot read timestamps from {path}: NaT bound")
        return bounds[0], rows
    try:
        frame = pd.read_parquet(path, columns=["timestamp"])
    except Exception as exc:
        # Coverage that cannot be measured must not silently disqualify this
        # copy from the collision winner pick — abort the migration loudly.
        raise ValueError(f"cannot read timestamps from {path}: {exc}") from exc
    first = pd.Timestamp(frame["timestamp"].min())
    if pd.isna(first):
        raise ValueError(f"cannot read timestamps from {path}: all-NaT timestamps")
    if first.tzinfo is None:
        first = first.tz_localize("UTC")
    else:
        first = first.tz_convert("UTC")
    return first, max(rows, len(frame))


def _collision_winner(
    targets: dict[tuple[str, str, str, str], dict[str, object]],
    symbol: str,
    metas: set[tuple[str, str]],
) -> tuple[str, str]:
    """Pick the (asset_class, region) copy of ``symbol`` with the longest
    coverage: earliest first timestamp across its files, then most rows."""
    best_meta: tuple[str, str] | None = None
    best_key: tuple[pd.Timestamp, int] | None = None
    for meta in sorted(metas):
        firsts: list[pd.Timestamp] = []
        rows = 0
        for target in targets.values():
            if (str(target["asset_class"]), str(target["region"])) != meta:
                continue
            if str(target["symbol"]) != symbol:
                continue
            slots = target["frames"]
            assert isinstance(slots, dict)
            for path in slots.values():
                first, count = _parquet_first_rows(Path(path))
                firsts.append(first)
                rows += count
        first = min(firsts) if firsts else pd.Timestamp.max
        # Earliest first wins; ties go to the copy with most rows (negated
        # so the smaller key is better throughout).
        key = (first, -rows)
        if best_key is None or key < best_key:
            best_key = key
            best_meta = meta
    assert best_meta is not None
    return best_meta


def migrate(
    src_root: str | Path,
    dst_root: str | Path,
    *,
    sources: Iterable[str] | None = None,
    skip_sources: Iterable[str] = (),
    dry_run: bool = False,
) -> MigrationReport:
    """Run the migration; returns the report (writes unless ``dry_run``)."""
    src = Path(src_root)
    dst = Path(dst_root)
    # --dst is the new ohlcv root; write_frame needs its data root, which is
    # the parent of a directory literally named "ohlcv".
    ohlcv_dst = dst if dst.name == "ohlcv" else dst / "ohlcv"
    data_root = ohlcv_dst.parent

    wanted = {str(name).lower() for name in (sources or [])}
    skipped_sources = {str(name).lower() for name in skip_sources}
    report = MigrationReport()

    if not src.is_dir():
        report.failures.append(f"source root missing: {src}")
        return report

    source_names = sorted(
        child.name
        for child in src.iterdir()
        if child.is_dir()
        and (not wanted or child.name.lower() in wanted)
        and child.name.lower() not in skipped_sources
    )

    for source in source_names:
        targets, skipped = _collect_source(src, source)
        report.per_source.setdefault(
            source,
            {"written": 0, "skipped": 0, "collisions": 0, "resolved": 0, "failed": 0},
        )
        report.skipped.extend(f"{item}" for item in skipped)
        report.per_source[source]["skipped"] += len(skipped)

        # Collisions: one symbol mapping to more than one (asset_class, region).
        # Collisions resolve to the longest-coverage copy only when every
        # copy shares ONE region and the asset classes include "etf" with
        # nothing outside equity/index — canonicalised to asset_class "etf".
        # Anything else, cross-region collisions included, fails loudly.
        symbol_meta: dict[str, set[tuple[str, str]]] = {}
        for target in targets.values():
            symbol_meta.setdefault(str(target["symbol"]), set()).add(
                (str(target["asset_class"]), str(target["region"]))
            )
        collided = {
            symbol for symbol, metas in symbol_meta.items() if len(metas) > 1
        }
        resolved_winners: dict[str, tuple[str, str]] = {}
        failed_symbols: dict[str, str] = {}
        collision_symbols: set[str] = set()
        for symbol in sorted(collided):
            metas = symbol_meta[symbol]
            classes = {asset_class for asset_class, _region in metas}
            regions = {region for _asset_class, region in metas}
            if (
                "etf" in classes
                and classes <= {"equity", "etf", "index"}
                and len(regions) == 1
            ):
                try:
                    winner = _collision_winner(targets, symbol, metas)
                except Exception as exc:
                    # Coverage that cannot be measured fails the run
                    # cleanly: no copy is written and the rest migrates.
                    report.failures.append(f"{source}: symbol {symbol}: {exc}")
                    failed_symbols[symbol] = str(exc)
                    report.per_source[source]["failed"] += 1
                    continue
                # ``winner`` must be one of the ORIGINAL (asset_class,
                # region) metas — the per-target loop below compares
                # against it to drop losing copies. Storing the canonical
                # "etf" class here would skip every target silently. An
                # explicit raise, not assert: guards must survive -O.
                if winner not in metas:
                    raise ValueError(
                        f"collision winner {winner} is not an original "
                        f"(asset_class, region) meta for {symbol}"
                    )
                resolved_winners[symbol] = winner
                report.resolved.append(
                    f"{source}: symbol {symbol} resolved to {winner} as etf"
                )
                report.per_source[source]["resolved"] += 1
                continue
            metas_sorted = sorted(metas)
            report.collisions.append(
                f"{source}: symbol {symbol} appears under multiple layouts {metas_sorted}; skipped"
            )
            collision_symbols.add(symbol)
            report.per_source[source]["collisions"] += 1
        # Every collided symbol must be accounted for: resolved to a
        # winner, reported as an unresolvable collision, or failed with a
        # reason — anything else would drop its targets silently. An
        # explicit raise, not assert: guards must survive -O.
        unaccounted = collided - (
            resolved_winners.keys() | failed_symbols.keys() | collision_symbols
        )
        if unaccounted:
            raise ValueError(
                f"collided symbols not resolved, collided, or failed: "
                f"{sorted(unaccounted)}"
            )
        skipped_symbols = collided - resolved_winners.keys()

        for (_symbol, _asset, _region, _tfseg), target in sorted(targets.items()):
            symbol = str(target["symbol"])
            if symbol in failed_symbols:
                # A failed resolution drops every target of the symbol —
                # record each one so the data loss is visible per file,
                # not only as one aggregate failure line.
                report.skipped.append(
                    f"{source}: {symbol}/{target['timeframe']}: "
                    f"collision resolution failed ({failed_symbols[symbol]}); dropped"
                )
                report.per_source[source]["skipped"] += 1
                continue
            if symbol in skipped_symbols:
                # Unresolvable collision: every target of the symbol is
                # dropped — enumerate each one like the resolved-loser
                # path so nothing disappears silently.
                report.skipped.append(
                    f"{source}: {symbol}/{target['timeframe']}: "
                    "unresolvable collision; dropped"
                )
                report.per_source[source]["skipped"] += 1
                continue
            asset_class = str(target["asset_class"])
            if symbol in resolved_winners:
                winner = resolved_winners[symbol]
                if (asset_class, str(target["region"])) != winner:
                    # The losing copy's targets are dropped by the
                    # resolution — record each one so a timeframe the
                    # winner lacks is visible in the report, not silent.
                    report.skipped.append(
                        f"{source}: {symbol}/{target['timeframe']}: "
                        f"superseded by collision winner {winner}"
                    )
                    report.per_source[source]["skipped"] += 1
                    continue
                asset_class = "etf"
            timeframe = str(target["timeframe"])
            segment = str(target["segment"])
            slots = target["frames"]
            assert isinstance(slots, dict)
            label = f"{source}/{symbol}/{timeframe}" + (f"_{segment}" if segment else "")
            try:
                side_frames = _SideFrames(
                    plain=_read_old_frame(slots["plain"]) if "plain" in slots else None,
                    bid=_read_old_frame(slots["bid"]) if "bid" in slots else None,
                    ask=_read_old_frame(slots["ask"]) if "ask" in slots else None,
                )
                merged = _merge_side_frames(side_frames)
                # The same pre-write checks write_frame runs before touching
                # disk, so --dry-run proves a clean real run apart from I/O.
                # This call IS the dry-run contract — do not drop it as
                # redundant with write_frame's own validation.
                ohlcv_store.data_path(
                    data_root, source, symbol, timeframe, segment=segment
                )
                merged = ohlcv_store.validate_write_frame(merged)
            except Exception as exc:
                report.failures.append(f"{source}: {symbol}/{timeframe}: {exc}")
                report.per_source[source]["failed"] += 1
                continue
            if dry_run:
                report.written.append(f"{label} (dry-run)")
                report.per_source[source]["written"] += 1
                continue
            try:
                ohlcv_store.write_frame(
                    data_root,
                    source,
                    symbol,
                    timeframe,
                    merged,
                    asset_class=asset_class,
                    region=str(target["region"]),
                    segment=segment,
                )
            except Exception as exc:
                report.failures.append(f"{source}: {symbol}/{timeframe}: {exc}")
                report.per_source[source]["failed"] += 1
                continue
            report.written.append(label)
            report.per_source[source]["written"] += 1
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--src", required=True, help="old ohlcv root ({source}/{asset_class}/...)")
    parser.add_argument(
        "--dst",
        required=True,
        help="new ohlcv root (<data>/ohlcv) or its data dir",
    )
    parser.add_argument(
        "--source", action="append", default=[], help="limit to this source (repeatable)"
    )
    parser.add_argument(
        "--skip-source",
        action="append",
        default=[],
        help="skip this source (repeatable)",
    )
    parser.add_argument("--dry-run", action="store_true", help="report only, write nothing")
    args = parser.parse_args(argv)

    report = migrate(
        args.src,
        args.dst,
        sources=args.source or None,
        skip_sources=args.skip_source,
        dry_run=args.dry_run,
    )
    for line in report.summary_lines():
        print(line)
    for label in report.written:
        print(f"  wrote: {label}")
    return 1 if report.collisions or report.failures else 0


if __name__ == "__main__":
    sys.exit(main())
