"""Reading the Discord signal archive, shared by its offline scripts (#308).

Imported by ``scripts/signal_archive_market_features.py`` and
``scripts/signal_archive_labels.py``; not a command of its own.
"""

from __future__ import annotations

# --- import-origin guard ---
import sys as _sys
from pathlib import Path as _path

_scripts_dir = str(_path(__file__).resolve().parent)
if _scripts_dir not in _sys.path:
    _sys.path.insert(0, _scripts_dir)
import import_origin as _guard

_guard.ensure_own_checkout("signal_archive_common")
# --- end import-origin guard ---

import json
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pandas as pd

from live_runner.signal_archive import ARCHIVE_FILE_PREFIX, ARCHIVE_SUFFIX
from shared.constants import normalize_timeframe
from shared.logging import get_logger

logger = get_logger("signal-archive")


def archive_day(path: Path) -> str:
    """The ``YYYY-MM-DD`` an archive filename carries, or ""."""
    name = path.name
    if not (name.startswith(ARCHIVE_FILE_PREFIX) and name.endswith(ARCHIVE_SUFFIX)):
        return ""
    return name[len(ARCHIVE_FILE_PREFIX) : -len(ARCHIVE_SUFFIX)]


def archive_files(signal_log_dir: Path, since: str = "", until: str = "") -> list[Path]:
    """Daily archive files in scope, oldest first."""
    files = sorted(
        path
        for path in signal_log_dir.glob(f"{ARCHIVE_FILE_PREFIX}*{ARCHIVE_SUFFIX}")
        if archive_day(path)
    )
    if since:
        files = [p for p in files if archive_day(p) >= since]
    if until:
        files = [p for p in files if archive_day(p) <= until]
    return files


def iter_records(path: Path) -> Iterator[dict[str, Any]]:
    """Parse a JSONL archive file, skipping lines that do not parse."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning(
            "Signal archive file unreadable; skipping",
            extra={"data": {"path": str(path), "error": str(exc)}},
        )
        return
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            # A crash mid-write can leave a partial line; the archive contract
            # says readers skip it.
            continue
        if isinstance(record, dict):
            yield record


def signal_fields(record: Mapping[str, Any]) -> tuple[str, str, str] | None:
    """``(symbol, timeframe, message_created_at)`` for an archivable signal.

    Only ``discord_signal_received`` records carry the raw signal; rejected
    parses have no symbol to join on and are skipped by the caller's count.
    """
    if record.get("type") != "discord_signal_received":
        return None
    if record.get("parse_status") != "parsed":
        return None
    signal = record.get("signal")
    if not isinstance(signal, Mapping):
        return None
    symbol = str(signal.get("symbol") or "").strip().upper()
    if not symbol:
        return None
    timeframe = normalize_timeframe(str(signal.get("timeframe") or ""))
    created_at = str(record.get("message_created_at") or "").strip()
    return symbol, timeframe, created_at


def parse_signal_time(created_at: str) -> pd.Timestamp | None:
    try:
        moment = pd.Timestamp(created_at)
    except (ValueError, TypeError):
        return None
    if pd.isna(moment):
        return None
    if moment.tzinfo is None:
        moment = moment.tz_localize("UTC")
    return moment.tz_convert("UTC")


def dedupe_key(record: Mapping[str, Any]) -> tuple[str, str, str] | None:
    """Dedupe identity of a record, or ``None`` when it is never deduped.

    Only ``discord_signal_received`` records dedupe: a restart can re-archive
    the same message, and one message can also be *received* by two bot
    listeners running different parsers, so the key carries the listener
    identity (``bot_name``/``account_id``) next to the message id. Every
    other record type - ``discord_signal_decision`` shares the received
    record's ``discord_message_id`` - always produces its own sidecar record.
    """
    if record.get("type") != "discord_signal_received":
        return None
    message_id = str(record.get("discord_message_id") or "")
    if not message_id:
        return None
    return (
        message_id,
        str(record.get("bot_name") or ""),
        str(record.get("account_id") or ""),
    )
