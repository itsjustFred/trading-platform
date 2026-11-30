"""Accounts-env resolution, loading, expansion values and secret redaction.

One module owns every rule for the ``.accounts.env`` credential file so all
readers resolve it identically:

- **Path resolution.** A path the caller named is used verbatim; with none,
  the caller's default wins (every caller passes this module's constant,
  looked up at call time). There is deliberately no ``TP_ACCOUNTS_ENV``-style
  environment override: an env var honoured by only some readers gave two
  components different views of the accounts file.
- **File-first precedence.** ``.accounts.env`` wins over ``os.environ``; the
  process environment only fills keys the file does not define. Refreshed
  credentials are persisted to the file, so the file must stay the source of
  truth — otherwise a stale process-env copy would shadow the fresh value.
- **``${VAR}`` expansion.** File values are interpolated by ``dotenv``
  (``${VAR}`` only, against earlier file keys and the process environment);
  ``$VAR`` without braces stays literal. Config-side ``$VAR``/``${VAR}``
  expansion of the deployment YAML lives in ``live_runner.config_parser`` and
  consumes the mapping :func:`load` returns.
- **Secret redaction.** :func:`redact` rewrites resolved values back to their
  ``${KEY}`` reference so operator-facing output (preflight JSON, logs,
  crash documents) never prints a credential.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from shared.logging import get_logger

logger = get_logger("live-runner")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ACCOUNTS_ENV = PROJECT_ROOT / ".accounts.env"


def resolve_path(named: Path | str | None = None, *, default: Path | str) -> Path:
    """The accounts-env file to use for a caller whose default is ``default``.

    Resolved at call time, NOT frozen as a default *argument*. ``def f(path=DEFAULT_ACCOUNTS_ENV)``
    binds the value when the module is imported: every later redirect of the constant is invisible
    to that signature, and the call reads the original file anyway. That is how the test suite came
    to read the checkout's real credential file from a signature nobody touched.

    A path the caller named is used verbatim (it is the caller's own configuration); with none,
    ``default`` - which every caller passes as its module constant, looked up at call time - wins.
    ``default`` stays REQUIRED on purpose: an optional fallback to this module's constant would let
    a new caller silently resolve the project file instead of its own configured one. There is
    deliberately no environment override: an env var honoured by only some readers gave two
    components different views of the accounts file, and the readers that missed it (the viewer,
    deployment-save validation, the smoke scripts) kept trading against the project file.
    """
    if named is not None:
        return Path(named)
    return Path(default)


TRUE_BOOL_TOKENS = frozenset({"1", "true", "yes", "y", "on"})
FALSE_BOOL_TOKENS = frozenset({"0", "false", "no", "n", "off"})


def parse_bool_env(name: str, value: str | None, *, default: bool) -> bool:
    """Strictly parse a boolean config value.

    Missing value -> default. Recognized true/false tokens (case-insensitive,
    stripped) parse accordingly. Anything else raises so a malformed value can
    never implicitly select live trading or disable a safety behaviour.

    ``default`` stays a REQUIRED keyword-only argument on purpose. An optional
    one with a ``True`` fallback would let a caller that forgets it silently opt
    a deployment into short selling (``allow_short`` is ``False`` when
    unconfigured), and no test would notice: every call site passes it
    explicitly, so a signature change keeps the suite green. Pre-mortem finding
    on PR #457.
    """
    if value is None:
        return default
    token = value.strip().lower()
    if token in TRUE_BOOL_TOKENS:
        return True
    if token in FALSE_BOOL_TOKENS:
        return False
    valid = ", ".join(sorted(TRUE_BOOL_TOKENS | FALSE_BOOL_TOKENS))
    raise ValueError(f"Invalid boolean value for {name}: {value!r}. Valid values are: {valid}.")


def load(path: Path | str, *, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Load `.accounts.env` and overlay the process environment file-first.

    The file wins for every key it defines; the environment only fills keys
    the file does not define. A present-but-empty file value stays empty (it
    is still "defined" by the file and must not be shadowed). File values are
    ``${VAR}``-interpolated by the dotenv parse; environment values are copied
    verbatim (stripped).
    """
    return overlay(read_file(path), environ)


def overlay(
    file_values: Mapping[str, str],
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Overlay *environ* (default ``os.environ``) under already-read file values.

    Split out so a caller that needs both the file-only view and the overlaid
    view reads the file once and derives the second from the first.
    """
    env_source = os.environ if environ is None else environ
    values = dict(file_values)
    for key, value in env_source.items():
        if key in values:
            continue
        if isinstance(value, str):
            values[key] = value.strip()
    return values


def read_file(path: Path | str, *, strict: bool = False) -> dict[str, str]:
    """Values `.accounts.env` defines, stripped. No process-environment fill.

    A file that does not exist is an empty result; one that exists but cannot
    be read warns and is also an empty result, so the caller decides what a
    missing key means. ``strict=True`` propagates the ``OSError`` instead -
    for operator-facing one-shot readers (the smoke scripts) that must fail
    fast rather than trade on a degraded view.
    """
    values: dict[str, str] = {}
    try:
        loaded = dotenv_values(path)
    except FileNotFoundError:
        # No file is the normal single-machine setup: env-only credentials.
        loaded = {}
    except OSError as exc:
        if strict:
            raise
        # A file that exists but cannot be read is a config error. Discovery
        # decides from this result which accounts exist, so a silent empty
        # result would look like "no accounts configured" instead of a
        # filesystem problem.
        logger.warning(
            "Could not read accounts env file; continuing with process env only",
            extra={"data": {"accounts_env": str(path), "error": str(exc)}},
        )
        loaded = {}
    for key, value in loaded.items():
        if key and isinstance(value, str):
            values[key] = value.strip()
    return values


def resolve_env_value(
    accounts_env_values: Mapping[str, str] | None,
    key: str,
    default: str = "",
) -> str:
    """Resolve one key file-first (C1: credential-precedence source of truth).

    A key DEFINED in `.accounts.env` wins even when its value is empty
    (present-but-empty stays empty); `os.environ` only fills keys ABSENT
    from the file. This closes the `values.get(k) or os.environ.get(k)`
    hole where a stale process-env value shadowed a fresh (possibly
    intentionally blanked) file value.
    """
    if accounts_env_values is not None and key in accounts_env_values:
        value = accounts_env_values[key]
        return value.strip() if isinstance(value, str) else default
    return str(os.environ.get(key, default)).strip()


def mtime(path: Path | str) -> int | None:
    try:
        return Path(path).stat().st_mtime_ns
    except OSError:
        return None


# ─── Secret redaction ────────────────────────────────────────────────────────

# A resolved value this short is treated as a non-secret: redacting it would mangle
# unrelated words in the message far more often than it would protect anything.
_MIN_REDACTABLE_VALUE_LENGTH = 3


class LookupRecorder(Mapping[str, str]):
    """Expansion view that remembers every key the config looked up.

    Expansion looks up exactly the keys the parsed config references, so the
    recorded set is the redaction set. Recording lookups instead of re-scanning
    the raw text is exact: a hex-escaped reference in a quoted YAML scalar
    expands to a reference the raw text never spells, and a comment can name a
    key that never expands.
    """

    def __init__(self, values: Mapping[str, str]) -> None:
        self._values = values
        self.looked_up: set[str] = set()

    def __getitem__(self, key: str) -> str:
        self.looked_up.add(key)
        return self._values[key]

    def get(self, key: str, default: Any = None) -> Any:
        self.looked_up.add(key)
        return self._values.get(key, default)

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)


def redaction_values(
    *,
    env_values: Mapping[str, str],
    expansion_env: Mapping[str, str],
    referenced: Iterable[str] | None,
) -> dict[str, str]:
    """Values a config error message must never print, keyed by their name.

    That is every accounts-file value plus the expansion value of each key the
    config referenced (``referenced``, recorded during expansion). Process-env
    keys the config never names are left out: they cannot reach the message
    through the config, and redacting the whole environment would mangle
    unrelated text. ``referenced=None`` means the config text is unknown (it
    could not be read), so every expansion value counts as referenced.
    """
    values = dict(env_values)
    if referenced is None:
        values.update(expansion_env)
        return values
    for key in referenced:
        if key in expansion_env:
            values[key] = expansion_env[key]
    return values


def redact(text: str, values: Mapping[str, str]) -> str:
    """Rewrite each redactable value in *text* back to its ``${KEY}`` reference.

    A value is matched both raw and in its ``repr`` form (the text between the
    quotes), because exception text often quotes a value with ``!r``, which
    escapes backslashes and quotes. One pass over a longest-first alternation: a
    value that prefixes a longer redacted value cannot cut it short, and inserted
    references are never rescanned.
    """
    by_value: dict[str, str] = {}
    for key, value in values.items():
        for form in (value, repr(value)[1:-1]):
            if len(form) >= _MIN_REDACTABLE_VALUE_LENGTH:
                by_value.setdefault(form, key)
    if not by_value:
        return text
    pattern = re.compile(
        "|".join(re.escape(value) for value in sorted(by_value, key=len, reverse=True))
    )
    return pattern.sub(lambda match: f"${{{by_value[match.group(0)]}}}", text)
