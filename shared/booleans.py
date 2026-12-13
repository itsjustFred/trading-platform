"""The one strict boolean parser for money-path config values (G08).

``CTRADER_DEMO``, ``ALPACA_PAPER`` and a deployment's ``allow_short`` decide
whether the platform trades real money or sells short, so a typo'd value has to
raise rather than fall back. Every reader of such a value - the live runner,
the data downloaders - parses it here.
"""

from __future__ import annotations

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
