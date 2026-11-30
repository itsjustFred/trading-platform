"""
Centralized logging module for trading-platform services.

Provides structured JSON logging with file rotation and console output (stdout,
or stderr after route_console_logs_to_stderr()).

Usage:
    from shared.logging import get_logger
    logger = get_logger("viewer")
    logger.info("Backtest loaded", extra={"data": {"backtest_id": "abc", "trade_count": 42}})

Configuration via environment variables:
    LOG_LEVEL   — DEBUG, INFO, WARNING, ERROR, CRITICAL (default: INFO)
    LOG_DIR     — Directory for log files (default: ~/logs)
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import sys
import threading
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from shared.constants import LOG_DIR

# Module-level so tests can inject a fake clock; replacements must stay
# monotonic and thread-safe - the cool-down windows depend on both.
_monotonic_clock = time.monotonic

LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
LOG_TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"

MAX_BYTES = 10 * 1024 * 1024
BACKUP_COUNT = 5
_REDACTED = "[Filtered]"
_SENSITIVE_MARKERS = (
    "api_key",
    "apikey",
    "app_secret",
    "authorization",
    "broker_login",
    "cookie",
    "credential",
    "dsn",
    "github_token",
    "password",
    "private_key",
    "refresh_token",
    "secret",
    "session",
    "token",
    "webhook",
)
_SENSITIVE_KEY_PARTS = (
    "apikey",
    "appsecret",
    "authorization",
    "brokerlogin",
    "cookie",
    "credential",
    "dsn",
    "githubtoken",
    "password",
    "privatekey",
    "refreshtoken",
    "secret",
    "session",
    "token",
    "webhook",
)
_SENSITIVE_VALUE_RE = re.compile(
    r"(?i)(?:api[_-]?key|app[_-]?secret|broker[_-]?login|credential|"
    r"github[_-]?token|password|passwd|private[_-]?key|refresh[_-]?token|"
    r"secret|session[_-]?id|webhook|(?:^|[^a-z])token(?:[^a-z]|$))"
)
_SENSITIVE_KEY_PATTERN = (
    r"(?:access[_-]?token|api[_-]?key|apikey|app[_-]?secret|broker[_-]?login|"
    r"cookie|credential|dsn|github[_-]?token|password|passwd|private[_-]?key|"
    r"refresh[_-]?token|secret(?:[_-]?key)?|session(?:[_-]?id)?|token|webhook|"
    r"client[_-]?secret)"
)
_SENSITIVE_QUERY_RE = re.compile(
    r"(?i)([?&](?:access_token|accessToken|api_key|apiKey|apikey|app_secret|"
    r"appSecret|broker_login|brokerLogin|credential|dsn|key|password|refresh_token|"
    r"refreshToken|secret|secret_key|secretKey|session|sessionId|token)=)([^&#\s]+)"
)
_SENSITIVE_ASSIGNMENT_RE = re.compile(
    rf"(?i)([\"']?(?:{_SENSITIVE_KEY_PATTERN})[\"']?\s*[:=]\s*[\"']?)"
    rf"([^\"',;&\s}}]+)"
)
_SENSITIVE_QUOTED_ASSIGNMENT_RE = re.compile(
    rf"(?i)(?P<prefix>[\"']?(?:{_SENSITIVE_KEY_PATTERN}|authorization)[\"']?\s*[:=]\s*)"
    rf"(?P<quote>[\"'])(?P<value>.*?)(?P=quote)"
)
_AUTHORIZATION_RE = re.compile(
    r"(?i)(\bauthorization\s*[:=]\s*)(?![\"'])"
    r"(?:(?P<scheme>[A-Za-z][A-Za-z0-9_-]*)\s+)?(?P<value>[^\r\n]*)"
)
_BEARER_TOKEN_RE = re.compile(r"(?i)\bbearer\s+[a-z0-9._~+/=-]+")
_PRIVATE_KEY_RE = re.compile(r"(?is)-----BEGIN [^-]+-----.*?-----END [^-]+-----")
_TOKEN_VALUE_RES = (
    re.compile(r"(?i)\b(?:sk|pk|ghp|github_pat|xox[baprs])[-_][A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b"),
)
# Discord webhook URLs carry the channel secret in the path
# (/api/webhooks/<id>/<token>); a requests exception repr can embed the full
# URL, so the token segment is redacted like any other credential.
_WEBHOOK_URL_RE = re.compile(
    r"(?i)(https?://(?:canary\.|ptb\.)?discord(?:app)?\.com/api/webhooks/\d+/)"
    r"[^\s/?#\"']+"
)

_loggers: dict[str, logging.Logger] = {}
_LOGGERS_LOCK = threading.RLock()
_console_stream_name = "stdout"


def _is_sensitive_key(key: object) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", str(key).strip().lower())
    return any(marker in normalized for marker in _SENSITIVE_KEY_PARTS)


def _redact_authorization(match: re.Match[str]) -> str:
    prefix = match.group(1)
    scheme = match.group("scheme")
    value = match.group("value")
    if scheme and scheme.lower() == "bearer":
        parts = value.split(maxsplit=1)
        token = parts[0] if parts else ""
        suffix = value[len(token) :]
        return f"{prefix}{scheme} {_REDACTED}{suffix}"
    return f"{prefix}{scheme + ' ' if scheme else ''}{_REDACTED}"


def redact_text(value: object) -> str:
    try:
        raw = str(value)
    except Exception:
        return "[Unserializable]"
    redacted = _SENSITIVE_QUOTED_ASSIGNMENT_RE.sub(
        lambda match: (
            f"{match.group('prefix')}{match.group('quote')}"
            f"{_REDACTED}{match.group('quote')}"
        ),
        raw,
    )
    redacted = _AUTHORIZATION_RE.sub(_redact_authorization, redacted)
    redacted = _BEARER_TOKEN_RE.sub("Bearer [Filtered]", redacted)
    redacted = _SENSITIVE_QUERY_RE.sub(r"\1[Filtered]", redacted)
    redacted = _SENSITIVE_ASSIGNMENT_RE.sub(r"\1[Filtered]", redacted)
    redacted = _PRIVATE_KEY_RE.sub("[Filtered private key]", redacted)
    redacted = _WEBHOOK_URL_RE.sub(r"\1[Filtered]", redacted)
    for pattern in _TOKEN_VALUE_RES:
        redacted = pattern.sub("[Filtered]", redacted)
    return redacted


def redact_value(value: Any) -> Any:
    return _redact_value(value, set())


def _redact_value(value: Any, seen: set[int]) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, Mapping):
        identity = id(value)
        if identity in seen:
            return _REDACTED
        seen.add(identity)
        try:
            redacted: dict[Any, Any] = {}
            for key, child in value.items():
                if _is_sensitive_key(key):
                    redacted[key] = _REDACTED
                    continue
                if (
                    isinstance(child, str)
                    and _SENSITIVE_VALUE_RE.search(child)
                    and not any(separator in child for separator in ("=", ":", "?"))
                ):
                    redacted[key] = _REDACTED
                else:
                    redacted[key] = _redact_value(child, seen)
            return redacted
        finally:
            seen.remove(identity)
    if isinstance(value, list):
        identity = id(value)
        if identity in seen:
            return _REDACTED
        seen.add(identity)
        try:
            return [_redact_value(child, seen) for child in value]
        finally:
            seen.remove(identity)
    if isinstance(value, tuple):
        identity = id(value)
        if identity in seen:
            return _REDACTED
        seen.add(identity)
        try:
            return tuple(_redact_value(child, seen) for child in value)
        finally:
            seen.remove(identity)
    if isinstance(value, set):
        identity = id(value)
        if identity in seen:
            return _REDACTED
        seen.add(identity)
        try:
            return {_redact_value(child, seen) for child in value}
        finally:
            seen.remove(identity)
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, (bytes, bytearray)):
        return redact_text(bytes(value).decode("utf-8", errors="replace"))
    return redact_text(value)


class JsonFormatter(logging.Formatter):
    """Formats log records as structured JSON."""

    def __init__(self, service: str = ""):
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        timestamp = datetime.fromtimestamp(record.created, tz=timezone.utc).strftime(
            LOG_TIMESTAMP_FORMAT
        )
        module_name = record.name or record.module or "<unknown>"
        function_name = record.funcName or "<unknown>"
        line_number = record.lineno if isinstance(record.lineno, int) else 0
        entry = {
            "timestamp": timestamp,
            "level": record.levelname,
            "module": module_name,
            "function": function_name,
            "line": line_number,
            "message": redact_text(record.getMessage()),
        }
        data = getattr(record, "data", None)
        if data is not None:
            entry["data"] = redact_value(data)
        if record.exc_info and record.exc_info[0] is not None:
            entry["exception"] = redact_text(self.formatException(record.exc_info))
        return json.dumps(entry, default=str)


class _LazyRotatingFileHandler(RotatingFileHandler):
    """A ``RotatingFileHandler`` that creates its directory and file on first write.

    ``get_logger`` runs at module import time in most services, so opening the
    log file there makes importing a module do disk I/O - which is what kept a
    bare ``import live_runner.daemon`` (or ``--help`` before #310's CLI split)
    from being side-effect free. ``delay=True`` already defers the ``open``;
    this adds the ``mkdir`` to the same moment so the directory appears exactly
    when the first record does. ``delay`` is forced to ``True`` inside
    ``__init__`` and is not caller-configurable: an eager open here would
    reintroduce the import-time I/O this class exists to remove (passing
    ``delay`` at all raises ``TypeError`` on the duplicate keyword).

    If ``_open`` fails (``LOG_DIR`` is a file or unwritable) the handler warns
    once on stderr, drops records for a cool-down window, then retries the
    open - at most one retry (and one fresh warning) per
    ``_FAILURE_RETRY_COOLDOWN_SECONDS``, so a transient failure recovers on its own while
    a permanent one cannot spam a traceback per record. The logger's console
    ``StreamHandler`` is unaffected throughout and keeps emitting.
    """

    # One minute balances stderr/traceback spam against audit-trail gaps; the
    # console StreamHandler keeps emitting every record during the window.
    # Governs both the ``_open`` retry window and the ``handleError``
    # write-failure warning window.
    _FAILURE_RETRY_COOLDOWN_SECONDS = 60.0

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        # ``delay`` is forced: without it RotatingFileHandler opens the file
        # in __init__, restoring the import-time disk I/O this class removes.
        # The only caller (``get_logger``) passes every option by keyword; a
        # hypothetical caller passing ``delay`` positionally now fails loudly
        # with a duplicate-keyword TypeError instead of silently opening
        # eagerly, and the post-init assertion below catches any stdlib drift.
        kwargs["delay"] = True
        super().__init__(*args, **kwargs)
        if not getattr(self, "delay", False):
            # The forced ``kwargs["delay"] = True`` should always land; if a
            # stdlib change stops honouring it the handler would open the
            # file eagerly, so fail loudly here instead.
            raise RuntimeError(
                "_LazyRotatingFileHandler failed to force delay=True "
                f"(got delay={getattr(self, 'delay', 'missing')!r})"
            )
        self._warned_open = False
        self._warned_emit = False
        self._open_failed = False
        self._open_failed_at = 0.0
        # ``-inf`` so the first failure is never mistaken for an in-window
        # repeat when a test injects a clock starting at 0.
        self._emit_failed_at = float("-inf")
        self._dropped = 0
        self._dropped_emit = 0
        self._had_open_failure = False
        self._had_emit_failure = False
        self._dropped_total = 0
        self._consecutive_open_failures = 0

    def _warn_once(self, message: str, *, flag: str) -> None:
        # stderr bypasses the logging system: a logger here could recurse back
        # into this same handler; a dead stderr must not crash the money path.
        if not getattr(self, flag):
            setattr(self, flag, True)
            with contextlib.suppress(OSError):
                sys.stderr.write(message)

    def _open(self):
        try:
            Path(self.baseFilename).parent.mkdir(parents=True, exist_ok=True)
            stream = super()._open()
        except OSError as exc:
            # LOG_DIR pointing at a file or an unwritable path must not fail
            # silently at first emit.
            self._open_failed = True
            self._open_failed_at = _monotonic_clock()
            self._had_open_failure = True
            self._consecutive_open_failures += 1
            dropped = self._dropped
            self._dropped = 0
            suffix = (
                f" ({dropped} records dropped, {self._dropped_total} total)"
                if dropped
                else ""
            )
            # After many consecutive failed windows the outage is persistent,
            # not transient: say so loudly so log monitoring does not have to
            # diff per-minute stderr lines to notice the audit trail is gone.
            if self._consecutive_open_failures >= 10:
                suffix += (
                    f" (PERSISTENT: {self._consecutive_open_failures} "
                    "consecutive failed windows)"
                )
            # ``_open`` retries at most once per cool-down window, so resetting
            # the shared once-flag here cannot spam - and it keeps an emit-side
            # (write) warning from masking this distinct open failure. This is
            # the mirror of the reset in ``handleError``: each failure mode
            # clears the flag at its own window boundary so neither masks the
            # other's first warning; each mode owns its flag, so a boundary
            # in one mode can never mask or re-arm the other's warning.
            self._warned_open = False
            self._warn_once(
                f"cannot open log file {self.baseFilename}: {exc}{suffix}\n",
                flag="_warned_open",
            )
            raise
        self._consecutive_open_failures = 0
        if self._had_open_failure:
            # Recovery after an outage: report how many records the cool-down
            # windows dropped so the gap in the audit trail is visible - both
            # the open-failure drops and any write-failure drops counted by
            # ``handleError``. Reset ``_warned_open`` afterwards: the recovery
            # ``_warn_once`` just set the flag, and without the reset the NEXT
            # outage's first window would drop records silently for a whole
            # cool-down.
            self._had_open_failure = False
            dropped_open = self._dropped
            dropped_write = self._dropped_emit
            self._dropped = 0
            self._dropped_emit = 0
            total = dropped_open + dropped_write
            if total:
                breakdown = []
                if dropped_open:
                    breakdown.append(f"{dropped_open} while the file could not be opened")
                if dropped_write:
                    breakdown.append(f"{dropped_write} to write failures")
                self._warn_once(
                    f"log file {self.baseFilename} recovered; {total} records "
                    f"were dropped during the outage ({'; '.join(breakdown)})\n",
                    flag="_warned_open",
                )
            self._warned_open = False
        return stream

    def emit(self, record: logging.LogRecord) -> None:
        # ``delay=True`` retries ``_open`` on every record while ``stream`` is
        # None; once it has failed, drop records for a cool-down window and
        # then allow one retry, so a transient failure recovers while a
        # permanent one produces at most one warning+traceback per window.
        if self._open_failed:
            # Clamp the window: a zero/negative cool-down would retry (and
            # re-warn) on every record.
            window = max(float(self._FAILURE_RETRY_COOLDOWN_SECONDS), 1.0)
            if _monotonic_clock() - self._open_failed_at < window:
                self._dropped += 1
                self._dropped_total += 1
                return
            self._open_failed = False
            # Open-mode window boundary: re-arm only ``_warned_open``; the
            # write mode's ``_warned_emit`` is owned by ``handleError``.
            self._warned_open = False
        if self.stream is None:
            # Open here so a failure is reported by _open's once-per-window
            # stderr warning instead of propagating through handleError as a
            # traceback on top of it. Handler.handle holds the per-handler
            # lock, so this state is only mutated under it.
            try:
                self.stream = self._open()
            except OSError:
                self._dropped += 1
                self._dropped_total += 1
                return
            if self._had_emit_failure:
                # Write-failure recovery (handleError dropped the dead stream):
                # report the drops the cool-down windows accumulated, mirroring
                # _open's open-failure recovery report. ``_warned_emit`` is
                # still True from the failure warning - reset it BEFORE
                # ``_warn_once`` or the recovery message is suppressed.
                self._had_emit_failure = False
                dropped = self._dropped_emit
                self._dropped_emit = 0
                self._warned_emit = False
                if dropped:
                    self._warn_once(
                        f"log file {self.baseFilename} recovered; "
                        f"{dropped} records were dropped to write failures\n",
                        flag="_warned_emit",
                    )
        super().emit(record)

    def handleError(self, record: logging.LogRecord) -> None:
        # Write, flush and rollover failures on an already-open stream reach
        # here through StreamHandler/RotatingFileHandler.emit; without this
        # override each one prints a traceback per record
        # (``logging.raiseExceptions``), bypassing the cool-down policy
        # ``_open`` failures get. Apply the same once-per-window stderr
        # warning and drop accounting instead. Open failures never reach this
        # path (``emit`` returns before ``super().emit``). The once-flag is
        # per-mode (``_warned_open``/``_warned_emit``) and each mode resets
        # only its own at its window boundary, so neither mode can mask or
        # re-arm the other's warning; the drop counters are per-mode too.
        now = _monotonic_clock()
        window = max(float(self._FAILURE_RETRY_COOLDOWN_SECONDS), 1.0)
        if now - self._emit_failed_at < window:
            self._dropped_emit += 1
            self._dropped_total += 1
            return
        self._emit_failed_at = now
        # Write-mode window boundary: re-arm only ``_warned_emit``; the open
        # mode's ``_warned_open`` is owned by ``_open``/``emit``.
        self._warned_emit = False
        self._had_emit_failure = True
        dropped = self._dropped_emit
        self._dropped_emit = 1
        self._dropped_total += 1
        # Drop the dead stream so the next ``emit`` re-opens through ``_open``
        # once the cool-down window elapses - without this a transient write
        # failure (disk full, then recovered) would leave the file handler
        # dead for the rest of the process.
        self.stream = None
        exc = sys.exc_info()[1]
        suffix = (
            f" ({dropped} records dropped, {self._dropped_total} total)"
            if dropped
            else ""
        )
        self._warn_once(
            f"cannot write log file {self.baseFilename}: {exc}{suffix}\n",
            flag="_warned_emit",
        )


def get_logger(service: str) -> logging.Logger:
    """
    Create or return a logger for the given service.

    Each service gets:
    - A RotatingFileHandler writing JSON to ~/logs/<service>.log
    - A StreamHandler writing JSON to stdout (stderr after
      route_console_logs_to_stderr())
    """
    # RLock: ``get_alert_handler``/alert helpers may reenter ``get_logger``
    # for the alerts service on the same thread.
    with _LOGGERS_LOCK:
        if service in _loggers:
            return _loggers[service]

        logger = logging.getLogger(f"trading.{service}")
        logger.propagate = False

        level = getattr(logging, LOG_LEVEL, logging.INFO)
        formatter = JsonFormatter()
        added: list[logging.Handler] = []
        try:
            # File handler with rotation; the file itself is created on the
            # first emitted record (see _LazyRotatingFileHandler), not at
            # import time. ``delay`` is forced inside the handler's ``__init__``.
            file_handler = _LazyRotatingFileHandler(
                LOG_DIR / f"{service}.log",
                maxBytes=MAX_BYTES,
                backupCount=BACKUP_COUNT,
                encoding="utf-8",
            )
            file_handler.setFormatter(formatter)
            file_handler.setLevel(level)
            logger.addHandler(file_handler)
            added.append(file_handler)

            # Console handler (stdout, or stderr after route_console_logs_to_stderr())
            stream_handler = logging.StreamHandler(stream=getattr(sys, _console_stream_name))
            stream_handler.setFormatter(formatter)
            stream_handler.setLevel(level)
            stream_handler._trading_console = True  # type: ignore[attr-defined]
            logger.addHandler(stream_handler)
            added.append(stream_handler)

            # Ops alert sink (shared/alerts.py): installed per-process by the
            # entry point that wants alerting (today only the live daemon).
            # Lazy import keeps this module free of an alerts -> logging ->
            # alerts cycle.
            from shared.alerts import get_alert_handler

            alert_handler = get_alert_handler()
            if alert_handler is not None:
                if alert_handler not in logger.handlers:
                    logger.addHandler(alert_handler)
                    added.append(alert_handler)
                # LOG_LEVEL now lives on the output handlers above, so
                # `data.alert` markers below it still reach the sink; file and
                # console output is unchanged.
                logger.setLevel(logging.DEBUG)
            else:
                logger.setLevel(level)
        except Exception:
            # A failure mid-construction (e.g. the lazy alerts import) must
            # not leave handlers attached to the shared ``logging.Logger``:
            # ``_loggers`` was never populated, so a retry would otherwise
            # stack duplicate file/console/alert handlers on it.
            for handler in added:
                with contextlib.suppress(Exception):
                    logger.removeHandler(handler)
            raise

        _loggers[service] = logger
        return logger


def ensure_log_dir() -> None:
    """Create ``LOG_DIR`` (and parents) at the runtime boundary.

    ``get_logger`` defers file creation to the first emitted record (G28),
    which also deferred the old import-time ``mkdir`` - and with it the
    fail-fast on a bad ``LOG_DIR``. Entry points call this via
    ``initialize_runtime`` so misconfiguration still surfaces at startup,
    before any trading logic runs, instead of silently dropping the first
    records inside the open-retry cool-down.
    """
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    # ``mkdir(exist_ok=True)`` passes on an existing-but-unwritable directory
    # (read-only mount, wrong owner); probe writability so the fail-fast
    # covers that case too instead of surfacing only as dropped records.
    probe = LOG_DIR / f".ensure_log_dir_probe_{os.getpid()}"
    try:
        probe.touch()
    finally:
        with contextlib.suppress(OSError):
            probe.unlink()


def managed_service_loggers() -> list[logging.Logger]:
    """Loggers created through :func:`get_logger`, for shared.alerts install/close."""
    with _LOGGERS_LOCK:
        return list(_loggers.values())


def route_console_logs_to_stderr() -> None:
    """Send the console log handlers to stderr, for CLIs whose stdout is data.

    Affects loggers that already exist and any created afterwards. File logging
    is untouched. Call it before the CLI prints its result document.
    """
    global _console_stream_name
    _console_stream_name = "stderr"
    # ``_loggers`` is mutated under ``_LOGGERS_LOCK`` by ``get_logger``; take
    # the same lock so a concurrent first-call cannot resize the dict mid-loop.
    with _LOGGERS_LOCK:
        for logger in _loggers.values():
            for handler in logger.handlers:
                if getattr(handler, "_trading_console", False):
                    handler.setStream(sys.stderr)
