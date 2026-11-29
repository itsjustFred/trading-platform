"""Serial-only guard for the broker fakes.

The fakes patch ``sys.modules`` and keep per-instance broker state; running
them under a parallel pytest runner would race. Refuse any worker request
here so a future CI speed-up cannot silently parallelise these contract
tests, whichever plugin or spelling asks for it.

Coverage, honestly stated: the guard inspects registered option names,
raw CLI args (which include environment- and ini-supplied options —
pytest expands both into ``config.args``), ini/``-o`` keys, and the
environment. It is vocabulary-based, not proof: a parallel runner whose
option, ini key and env var all avoid the suspect words would slip past.
That residual is accepted because pytest has no built-in parallelism —
activation always flows through one of those channels — and the
subprocess contract test pins the spellings CI could plausibly adopt.
Adopting a new parallel runner means extending the ``_SUSPECT_*``
vocabularies here in the same change; anything that escapes them is a
review-visible decision, not an accident.
"""

from __future__ import annotations

import os
import re

import pytest

# Any registered option whose name suggests parallelism counts, whatever
# plugin contributed it — enumerating spellings cannot keep up with new
# runners, but "worker"/"process"/"parallel"/"concurrency" in the name can.
_SUSPECT_OPTION = re.compile(
    r"worker|process|parallel|concurren|jobs?|fork|thread|shard|slot",
    re.IGNORECASE,
)
# Same idea for environment, kept narrow enough to survive a normal shell:
# PYTEST*-prefixed keys with a parallelism substring, any key naming XDIST,
# or a key carrying a parallelism word as a whole ``_``-separated segment
# (``PARALLEL``, ``CI_PARALLEL``, ``N_JOBS``, ``MY_WORKERS``). Segment
# matching catches prefixed spellings a bare-exact check misses, while
# ``CI_JOB_ID`` (JOB, not JOBS), ``NUMBER_OF_PROCESSORS`` (PROCESSORS) and
# ``OMP_NUM_THREADS`` stay safe — thread-count variables are too common
# in CI shells to treat as a pytest parallelism request.
_SUSPECT_ENV = re.compile(
    r"(?:^PYTEST.*(?:WORKER|PROCESS|PARALLEL|CONCURREN|JOB|FORK|THREAD|SHARD|SLOT))"
    r"|(?:^|[^A-Za-z0-9])XDIST(?:[^A-Za-z0-9]|$)"
    r"|(?:^|_)(?:WORKERS?|PROCESSES?|PARALLEL|CONCURREN\w*|JOBS|FORKS?|SHARDS?|SLOTS?)(?:_|$)",
    re.IGNORECASE,
)


# ``-n``/``-j`` short spellings must be the whole option token: ``-n2`` and
# ``-n=2`` ask for workers, but a hypothetical ``-name=...`` flag must not
# read as one.
_NJ_SHORT = re.compile(r"^-[nj](?:\d|=|$)")
# Ini values that mean "off" — a suspect-named key set to one of these is
# not a parallelism request.
_INI_FALSY = frozenset({"", "0", "false", "no", "off", "none"})


def _asks_for_workers(config: pytest.Config) -> bool:
    for name, value in vars(config.option).items():
        if _SUSPECT_OPTION.search(name) and value:
            return True
    # Raw args catch spellings no plugin registered: any dash-prefixed
    # token containing a parallelism substring counts, not just an
    # enumerated list. The keyword expression is free text — a value like
    # "-n fast" must not read as a worker request — so the arg equal to
    # that option's value is skipped, and only dash-prefixed args are
    # scanned so positional values cannot trip it either.
    keyword = getattr(config.option, "keyword", None)
    for arg in config.args:
        text = str(arg)
        if text == keyword or not text.startswith("-"):
            continue
        # Match the option name only: ``--timeout-method=thread`` carries
        # "thread" as a value, not a parallelism request.
        name = text.split("=", 1)[0]
        if _SUSPECT_OPTION.search(name) or _NJ_SHORT.match(text):
            return True
    # Ini keys and ``-o`` overrides are the other activation channel: a
    # plugin can enable parallelism without any CLI flag. ``_inicfg`` is
    # pytest-internal (the public ``inicfg`` proxy is deprecated); if a
    # pytest upgrade removes it the guard cannot inspect this channel, so
    # it fails closed rather than run unverified.
    entries = getattr(config, "_inicfg", None)
    if entries is None:
        return True
    if not isinstance(entries, dict):
        return True
    for key, entry in entries.items():
        if not _SUSPECT_OPTION.search(str(key)):
            continue
        value = getattr(entry, "value", entry)
        if str(value).strip().lower() not in _INI_FALSY:
            return True
    return False


def pytest_configure(config: pytest.Config) -> None:
    parallel_env = any(_SUSPECT_ENV.search(key) for key in os.environ)
    if parallel_env or _asks_for_workers(config):
        raise pytest.UsageError(
            "tests/fakes must run serially: the fakes patch sys.modules "
            "and keep per-instance broker state (see README.md)"
        )
