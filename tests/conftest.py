from __future__ import annotations

import atexit
import contextlib
import importlib
import importlib.util
import ipaddress
import json
import logging
import os
import secrets
import shutil
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping
from functools import lru_cache
from pathlib import Path
from types import ModuleType

import dotenv
import pytest
from sqlmodel import SQLModel

# NOTE: no ``shared.*`` imports at module level. Importing one here resolves
# ``shared.constants.DATA_DIR`` from the inherited environment before the
# session sandbox variables below are set, which pins every xdist worker to
# the controller's session database.

PROJECT_ROOT = Path(__file__).resolve().parents[1]
REPO_DATA_DIR = (PROJECT_ROOT / "data").resolve()
REPO_LOG_DIR = (PROJECT_ROOT / "logs").resolve()
REPO_ACCOUNTS_ENV = (PROJECT_ROOT / ".accounts.env").resolve()
REPO_ENV_FILE = (PROJECT_ROOT / ".env").resolve()

# What the suite must observe read-only. ``logs/`` belongs beside ``data/`` because a run that
# writes the live-runner log puts fabricated order events into the log read during a live
# incident, which is the same failure mode as writing the live database: a green run that lied.
WATCHED_REPO_DIRS = (REPO_DATA_DIR, REPO_LOG_DIR)
_REPO_SECRET_FILES = frozenset({REPO_ACCOUNTS_ENV, REPO_ENV_FILE})
_SECRET_FILE_NAMES = frozenset({REPO_ACCOUNTS_ENV.name, REPO_ENV_FILE.name})
_SECRET_FILE_NAMES_FOLDED = frozenset(name.casefold() for name in _SECRET_FILE_NAMES)
_REPO_SECRET_FILES_FOLDED = frozenset(str(path).casefold() for path in _REPO_SECRET_FILES)
# NTFS and a default APFS volume resolve a differently-cased name to the same file, so the
# comparisons in ``_repo_secret_path`` fold case there; on a case-sensitive file system ``.ENV``
# is a different file and the exact match is both correct and cheaper.
_CASE_INSENSITIVE_FS = os.name == "nt" or sys.platform == "darwin"


def _main_checkout_root() -> Path | None:
    """The main checkout a worktree's runs would use, or ``None``.

    A worktree's ``.git`` is a file pointing into the main checkout's
    ``.git/worktrees/<name>``; the ``commondir`` file there names the shared
    ``.git`` — whose parent is the main checkout root (#514). ``None`` on a
    plain checkout (``.git`` is a directory) or when resolution fails.
    """
    git_pointer = PROJECT_ROOT / ".git"
    try:
        git_file = git_pointer.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not git_file.startswith("gitdir:"):
        return None
    gitdir = Path(git_file.split(":", 1)[1].strip())
    if not gitdir.is_absolute():
        gitdir = (PROJECT_ROOT / gitdir).resolve()
    try:
        commondir_file = gitdir / "commondir"
        if commondir_file.exists():
            common_git = (gitdir / commondir_file.read_text(encoding="utf-8").strip()).resolve()
        else:
            common_git = gitdir.parent.parent
    except OSError:
        return None
    return common_git.parent


def _checkout_env_file() -> Path:
    """The ``.env`` whose DATA_DIR this checkout's runs would use.

    A worktree has no ``.env`` of its own: the main checkout's ``.env``
    configures the ``DATA_DIR`` a run there would resolve (#514).
    """
    if REPO_ENV_FILE.exists():
        return REPO_ENV_FILE
    main_root = _main_checkout_root()
    candidate = main_root / ".env" if main_root is not None else None
    if candidate is not None and candidate.exists():
        return candidate
    if (PROJECT_ROOT / ".git").is_file():
        # A worktree whose main checkout could not be resolved: warn rather
        # than silently protect only ``repo/data`` — but do not fail the
        # session, because ``_real_data_dirs`` still guards the main
        # checkout's default ``data/`` dir (#514 pre-mortem).
        logging.getLogger(__name__).warning(
            "could not resolve the main checkout for the real-DATA_DIR guard; "
            "only %s and the default data dir are protected",
            REPO_DATA_DIR,
        )
    return REPO_ENV_FILE


def _dotenv_value(env_file: Path, key: str) -> str | None:
    """Best-effort read of one key from an ``.env`` file.

    Delegates to ``python-dotenv`` — already imported at module top, before
    the audit hook exists — so quoting and ``${VAR}`` expansion resolve the
    same way ``shared.constants``' own ``load_dotenv`` resolves them; a
    hand-rolled parser would silently miss a configured ``DATA_DIR`` and
    leave the real store unguarded (#514 pre-mortem).
    """
    try:
        value = dotenv.dotenv_values(env_file).get(key)
    except OSError:
        return None
    return str(value) if value else None


def _expand_user(raw: str) -> Path:
    """Expand a leading ``~`` against the account's home, not ``$HOME``.

    ``$HOME`` is sandboxed before a sandboxed child imports this module, so the
    plain ``expanduser`` would resolve the host's ``DATA_DIR=~/data`` inside the
    child's own sandbox - the guard would protect the sandbox and leave the real
    store unguarded (#559). ``pwd`` names the account's real home on posix;
    where it is unavailable the environment answer is the only one there is.
    """
    if raw == "~" or raw.startswith("~/"):
        try:
            import pwd

            home = pwd.getpwuid(os.getuid()).pw_dir
        except (ImportError, KeyError, OSError, AttributeError):
            home = ""
        if home:
            return Path(home + raw[1:])
    return Path(raw).expanduser()


def _real_data_dirs() -> frozenset[Path]:
    """Every DATA_DIR a checkout run could resolve to outside the sandbox.

    The configured value is authoritative (``shared.constants._resolve_data_dir``
    uses it verbatim); unset means ``<repo>/data``. In a worktree the "repo"
    is the *main* checkout — its ``data/`` is protected even when no ``.env``
    resolves, so an unconfigured host store is covered too (#514 pre-mortem).
    """
    main_root = _main_checkout_root()
    env_file = _checkout_env_file()
    raw = _dotenv_value(env_file, "DATA_DIR") or _dotenv_value(env_file, "TRADING_DATA_DIR")
    roots = {REPO_DATA_DIR}
    if main_root is not None and main_root != PROJECT_ROOT:
        try:
            roots.add((main_root / "data").resolve())
        except OSError:
            roots.add((main_root / "data").absolute())
    if raw:
        configured = _expand_user(raw)
        if not configured.is_absolute():
            configured = (main_root or PROJECT_ROOT) / configured
        try:
            roots.add(configured.resolve())
        except OSError:
            roots.add(configured.absolute())
    return frozenset(roots)


_REAL_DATA_DIRS = _real_data_dirs()


def _path_within(root: Path, candidate: Path) -> bool:
    try:
        candidate.relative_to(root)
    except ValueError:
        return False
    return True


def _protected_real_data_dir(resolved: Path) -> Path | None:
    """``resolved`` back if a protected root guards it, or ``None``.

    A root that merely *contains* the checkout (a host whose DATA_DIR holds the
    agent worktrees) protects real data below it, but it must not make the
    checkout read as real data: the suite legitimately writes its own files
    there - pytest's cache directory sits at the checkout's top, so the top
    itself is a target too - and every run in such a worktree would fail
    falsely. One root is therefore exempt for the checkout and everything
    inside it when the root is a *strict ancestor* of the checkout. A checkout
    outside every DATA_DIR protects nothing of its own either, so both
    locations behave the same. A root equal to the checkout, a root configured
    inside it and the checkout's own ``data/`` stay protected, and each root is
    judged on its own: a path another root protects is still refused.

    Both arguments are resolved, so a link in the checkout that points at real
    data is refused like the path it names.
    """
    for root in _REAL_DATA_DIRS:
        if not _path_within(root, resolved):
            continue
        if root == PROJECT_ROOT or not _path_within(root, PROJECT_ROOT):
            return resolved
        if _path_within(PROJECT_ROOT, resolved):
            continue
        return resolved
    return None


def _real_data_dir_violation(
    raw_path: object, dir_fd: object = None
) -> Path | None:
    """The protected real DATA_DIR ``raw_path`` names for a write, or ``None``.

    ``dir_fd`` is the audit event's file-descriptor argument: a relative path
    carrying one resolves against that directory, NOT the process cwd —
    ``shutil.rmtree`` unlinks children exactly that way, and resolving "data"
    against a repo-root cwd would refuse the suite's own sandbox teardown
    (#514).
    """
    if isinstance(raw_path, int):
        # An fd, not a path: ``os.ftruncate``/``os.chown``/``os.utime`` and
        # the fd forms of the path APIs report the descriptor. Resolve it
        # through /proc so a mutation through an already-open handle into
        # the real DATA_DIR is refused the same way (#514 pre-mortem).
        try:
            target = os.readlink(f"/proc/self/fd/{raw_path}")
        except OSError:
            return None
        if not target.startswith("/"):
            # A pipe, socket or anon_inode descriptor's link text is
            # ``pipe:[123]``, not a path. Resolving it would invent a file
            # under the cwd - which is inside the checkout, and so inside a
            # DATA_DIR that contains the worktrees.
            return None
        return _protected_real_data_dir(Path(target).resolve())
    if raw_path is None:
        return None
    try:
        if isinstance(raw_path, bytes):
            raw_path = os.fsdecode(raw_path)
        candidate = Path(os.fspath(raw_path))
    except (TypeError, ValueError):
        return None
    if not candidate.is_absolute() and isinstance(dir_fd, int) and dir_fd >= 0:
        try:
            base = Path(os.readlink(f"/proc/self/fd/{dir_fd}"))
        except OSError:
            return None
        candidate = base / candidate
    try:
        resolved = candidate.resolve()
    except OSError:
        resolved = candidate.absolute()
    return _protected_real_data_dir(resolved)


_REAL_DATA_DIR_VIOLATIONS: list[str] = []


def real_data_dir_violations() -> tuple[str, ...]:
    """Every refused write into a real DATA_DIR this session saw."""
    return tuple(_REAL_DATA_DIR_VIOLATIONS)

# The suite must never write into the repo's ``data/``: in the main checkout that is the live
# platform's database, catalog and market data. Every process (the xdist controller and each
# worker imports this file) gets its own throwaway sandbox, forced rather than ``setdefault`` so
# an exported DATA_DIR pointing at production cannot leak in either. Both directories are set
# before any ``shared`` import, because ``shared.constants`` resolves DATA_DIR and LOG_DIR from
# the environment at import time and the platform writes through both.
#
# A subprocess a test starts is the one process that must NOT create a session of its own:
# ``sandboxed_env()`` marks it (``TP_TEST_CHILD_SANDBOX``) and names the parent's session
# directory (``TP_TEST_SESSION_ROOT``), so the child shares the sandbox instead of building a
# second one - and never deletes the parent's on its way out, which an ``atexit`` rmtree of a
# directory the parent is still using would do.
# The marker a sandboxed child carries, and the one value it may hold. One spelling shared by
# the builder (``sandboxed_env``), the reader (the child branch below), the generated shim and
# the teardown guard: two spellings would mean a sharing child nobody records or guards.
CHILD_SANDBOX_ENV_VAR = "TP_TEST_CHILD_SANDBOX"
CHILD_SANDBOX_FLAG_VALUE = "1"
#: The rest of the handoff a sandboxed child carries, and the nonce that proves the handoff came
#: from ``sandboxed_env()``: the nonce is written into the session directory the parent hands
#: over, so a caller can spell the marker variables but cannot produce a matching nonce for a
#: directory it does not own.
CHILD_SESSION_ROOT_ENV_VAR = "TP_TEST_SESSION_ROOT"
CHILD_REPO_ROOT_ENV_VAR = "TP_TEST_REPO_ROOT"
CHILD_NONCE_ENV_VAR = "TP_TEST_CHILD_NONCE"
CHILD_NONCE_FILE_NAME = "child-nonce"
#: The host's real DATA_DIRs, resolved by the parent before the child's HOME was
#: sandboxed, handed to the child so its write guard protects the same roots
#: (#559). Recomputing them in the child would expand ``DATA_DIR=~/data``
#: against the sandbox HOME and guard the sandbox instead of the real store.
REAL_DATA_DIRS_ENV_VAR = "TP_TEST_REAL_DATA_DIRS"
#: The names ``sandboxed_env()`` applied as overrides for one child, so the child's own sweeps
#: keep what the parent chose for it - and, because the marker must be genuine, a caller cannot
#: use the name to push a variable past the top level's sweeps.
CHILD_ENV_OVERRIDES_ENV_VAR = "TP_TEST_CHILD_ENV"
#: The explicit opt-in ``sandboxed_env(allow_unguarded_child=True)`` writes for
#: a child that must run a script the guards cannot load - the workflow-step
#: system-``python3`` scripts. Set, the shim warns once on stderr and lets that
#: one child run with no audit hook, no ``.env`` redirect and no network guard;
#: it drops the variable on entry, so no grandchild inherits the pass. Unset,
#: every child whose guard import fails exits 70 (#597).
CHILD_ALLOW_UNGUARDED_ENV_VAR = "TP_TEST_CHILD_ALLOW_UNGUARDED"
#: Where an opted-in (unguarded) child's GitHub API calls go unless the test names a stub:
#: the discard port on loopback, so a stray call is refused locally, never sent.
UNGUARDED_CHILD_GITHUB_API_URL = "http://127.0.0.1:9"
CHILD_ALLOW_UNGUARDED_FLAG_VALUE = "1"
CHILD_MARKER_ENV_VARS = frozenset(
    {
        CHILD_SANDBOX_ENV_VAR,
        CHILD_SESSION_ROOT_ENV_VAR,
        CHILD_REPO_ROOT_ENV_VAR,
        CHILD_NONCE_ENV_VAR,
        REAL_DATA_DIRS_ENV_VAR,
        CHILD_ENV_OVERRIDES_ENV_VAR,
    }
)

def _register_parent_only_session_cleanup() -> None:
    """Register the session directory's removal - in the parent branch only.

    A child that shares this sandbox (``sandboxed_env()``'s default) owns no lifetime of its
    own: the session directory is removed here, so such a child must be finished before the
    pytest process exits. A child that has to outlive the session is the sandbox's one case
    that has no owner, and the tests that leave one running must not exist - the watchdog and
    lock holders are all waited on or killed (and the tracking fixture fails one that is not).

    The parent branch is what makes that true: a child that reached the registration would
    delete the directory the parent still owns, silently, because the removal ignores errors.
    The assertion lives inside the function, so moving the call out of the parent branch fails
    here rather than in a leak.
    """
    assert _owns_session_root(), (
        "only the process that created the session directory registers its removal; a child "
        "that removes a directory it shares deletes the parent's sandbox out from under it"
    )
    atexit.register(shutil.rmtree, _SESSION_ROOT, ignore_errors=True)


def _owns_session_root() -> bool:
    """Whether this process created ``_SESSION_ROOT`` (its ``mkdtemp`` branch) and so may remove it.

    An explicit record rather than ``not _CHILD_PROCESS``: that flag is also reset for a forged
    marker, and the removal must follow who created the directory, not how the branch was
    picked (#650).
    """
    return _SESSION_ROOT_IS_MINE


def _child_markers_are_genuine(environ: Mapping[str, str]) -> bool:
    """Whether this process was started by ``sandboxed_env()`` and not by a forged env.

    The marker names are ordinary strings a caller can export; the nonce is not. The parent
    writes one into the session directory it hands a child and passes the same value in the
    environment, so the pair is only true together inside a process ``sandboxed_env()`` built.
    """
    session_root = environ.get(CHILD_SESSION_ROOT_ENV_VAR)
    nonce = environ.get(CHILD_NONCE_ENV_VAR)
    if not session_root or not nonce:
        return False
    try:
        recorded = (
            Path(session_root, CHILD_NONCE_FILE_NAME).read_text(encoding="utf-8").strip()
        )
    except (OSError, ValueError):
        return False
    return recorded == nonce


_CHILD_PROCESS = os.environ.get(CHILD_SANDBOX_ENV_VAR) == CHILD_SANDBOX_FLAG_VALUE
# The nonce this process's sandbox was built with: the parent generates one and writes it into
# the session root; a child inherits it through the environment and reads the same file back.
_CHILD_NONCE = "" if _CHILD_PROCESS else secrets.token_hex(16)
if _CHILD_PROCESS and not _child_markers_are_genuine(os.environ):
    # A forged marker: this is a top-level run whose caller spelled the variables. Adopting the
    # named session directory would take the child branch, where the data roots are only filled
    # in, so it runs as a parent instead - its own session, its own forced data roots.
    _CHILD_PROCESS = False
if _CHILD_PROCESS:
    # The marker and the session directory are written in one act by sandboxed_env(), so a
    # child that carries one without the other is a desync inside this module - and taking
    # the wrong branch for it means the session directory a parent still owns gets removed,
    # or a sharing child builds a second sandbox nobody cleans. Fail loudly instead.
    if not os.environ.get("TP_TEST_SESSION_ROOT"):
        raise AssertionError(
            "a child was marked as sandbox-sharing ("
            + CHILD_SANDBOX_ENV_VAR
            + ") without being named a session directory (TP_TEST_SESSION_ROOT): both are "
            "written together by sandboxed_env() in tests/conftest.py"
        )
    _SESSION_ROOT = Path(os.environ["TP_TEST_SESSION_ROOT"]).resolve()
    _SESSION_ROOT_IS_MINE = False
else:
    _SESSION_ROOT = Path(tempfile.mkdtemp(prefix="tp-pytest-session-")).resolve()
    _SESSION_ROOT_IS_MINE = True
    # A child that shares this sandbox (sandboxed_env()'s default) owns no lifetime of its own:
    # the session directory is removed here, so such a child must be finished before the pytest
    # process exits. A child that has to outlive the session is the sandbox's one case that has
    # no owner, and the tests that leave one running must not exist - the watchdog and lock
    # holders are all waited on or killed.
    #
    _register_parent_only_session_cleanup()
# A sandboxed child's real DATA_DIRs are the parent's, resolved before the child's HOME (and
# its view of ``~``) was sandboxed: recomputing them here would expand the host's
# ``DATA_DIR=~/data`` against the sandbox HOME, guard the child's own sandbox and leave the
# real store unguarded (#559). The handoff is trusted only with genuine markers - a caller
# can spell the variable, but not the nonce that proves ``sandboxed_env()`` built this env.
if _child_markers_are_genuine(os.environ):
    _handed_data_dirs = os.environ.get(REAL_DATA_DIRS_ENV_VAR)
    if _handed_data_dirs:
        # Union, not replace: the variable is environment a test can edit after
        # sandboxed_env() returned, so a narrowed handoff must not be able to
        # drop roots this process resolved for itself (#563). The encoding is
        # JSON, not os.pathsep: a root may itself contain the separator.
        # The value must decode to a non-empty list of path strings:
        # json.loads also accepts a bare string or an object, and iterating
        # one would turn the real roots into garbage and leave the real store
        # unguarded silently; an empty list claims the parent resolved no
        # roots at all, which sandboxed_env() can never write.
        # This runs inside the child's sitecustomize, where Python's site module
        # only prints an exception and starts the child anyway - unguarded. So a
        # malformed handoff exits the child outright instead of raising - and
        # the report is best-effort, because a closed stderr must not be the
        # thing that re-opens the guard.
        try:
            _handed_roots = json.loads(_handed_data_dirs)
        except Exception as _exc:
            _handed_roots = _exc
        if (
            not isinstance(_handed_roots, list)
            or not _handed_roots
            or not all(isinstance(entry, str) and entry for entry in _handed_roots)
        ):
            try:
                sys.stderr.write(
                    f"{REAL_DATA_DIRS_ENV_VAR} must be the JSON list of path "
                    f"strings sandboxed_env() writes, got "
                    f"{type(_handed_roots).__name__}; refusing to run this "
                    "child with its data-dir guard unknown\n"
                )
                sys.stderr.flush()
            except Exception:
                pass
            if _owns_session_root():
                # os._exit skips atexit, so the session directory this process
                # just created would leak (#597). A sharing child's
                # _SESSION_ROOT is the parent's and must stay.
                shutil.rmtree(_SESSION_ROOT, ignore_errors=True)
            os._exit(70)
        _REAL_DATA_DIRS = _REAL_DATA_DIRS | frozenset(
            Path(entry) for entry in _handed_roots
        )
TEST_DATA_DIR = _SESSION_ROOT / "data"
TEST_LOG_DIR = _SESSION_ROOT / "logs"
# Where a caller that names no accounts-env file resolves to. It deliberately does not exist: a
# test that needs credentials writes its own under ``tmp_path``, and a file that existed here
# would be the same leak one directory further away from the checkout.
ISOLATED_ACCOUNTS_ENV = _SESSION_ROOT / ".accounts.env"
# The substitute for the checkout's real ``.env``. ``shared.constants`` and ``viewer.main`` both
# load it at import time, before any test can intervene, so the load is redirected here rather
# than prevented: the call still happens, the content is the empty session file.
ISOLATED_DOTENV_FILE = _SESSION_ROOT / ".env"
# A stale TP_ACCOUNTS_ENV names a real credential file. Production no longer reads it, but it is
# scrubbed anyway: a variable that points at the checkout's secrets has no business being set for
# a test, and keeping it out means a reintroduced reader cannot be fed by the shell.
ACCOUNTS_ENV_ENV_VAR = "TP_ACCOUNTS_ENV"


def _child_override_names(environ: Mapping[str, str]) -> frozenset[str]:
    """The variable names a parent recorded as chosen for the child that inherited *environ*.

    One reader for the list, shared by the allowlist sweep, the credential sweep and
    ``sandboxed_env`` itself (which extends it): the format is the contract, and two readers
    of one format are two places for it to drift.
    """
    if not _child_markers_are_genuine(environ):
        return frozenset()
    recorded = environ.get(CHILD_ENV_OVERRIDES_ENV_VAR, "")
    return frozenset(name for name in recorded.split(",") if name)
# Exported broker, Discord, Sentry and database configuration is as much a leak as the files
# above: ``load_accounts_env_values`` overlays ``os.environ`` under the accounts file, so a real
# ``ALPACA_API_KEY`` in the shell would make a test pass for a reason CI cannot reproduce.
_EXTERNAL_ENV_NAMES = {ACCOUNTS_ENV_ENV_VAR, "DATABASE_URL"}
# Every broker, chat and monitoring family the platform integrates with. A new integration
# adds its prefix here (and a name to the credential test) in the same change that reads it:
# a var this tuple does not know survives the sweep and reaches tests, where a test could
# then pass against a real account.
_EXTERNAL_ENV_NAMESPACES = ("ALPACA_", "CTRADER_", "DISCORD_", "SENTRY_")
_EXTERNAL_ENV_MARKERS = (
    "API_KEY",
    "SECRET",
    "TOKEN",
    "PASSWORD",
    "PRIVATE_KEY",
    "ACCESS_KEY",
    "DSN",
)


def _is_external_credential_env(name: str) -> bool:
    return (
        name in _EXTERNAL_ENV_NAMES
        or name.startswith(_EXTERNAL_ENV_NAMESPACES)
        or any(marker in name for marker in _EXTERNAL_ENV_MARKERS)
    )


def _is_secret_shaped_name(name: str) -> bool:
    """Whether *name* spells a secret itself - a key, a token, a password, a DSN.

    A namespace prefix (``ALPACA_``, ``SENTRY_``) means the credential sweep clears that
    broker's whole configuration, but not every name in the family is a secret:
    ``SENTRY_ENABLED`` is a switch and ``ALPACA_INTRADAY_START`` a date. The override gate
    asks this narrower question, so a deliberate fixture value in such a family does not have
    to argue its way through.
    """
    return name in _EXTERNAL_ENV_NAMES or any(marker in name for marker in _EXTERNAL_ENV_MARKERS)


def _clear_external_credential_env() -> None:
    """Drop the caller's credential-shaped variables, keeping the ones a parent named.

    A parent that handed a child a variable it chose (``sandboxed_env`` records those names
    in ``TP_TEST_CHILD_ENV``) is not the developer the sweep exists to keep out: a dummy
    ``SENTRY_RELEASE``, a ``NVIDIA_API_KEY`` the redaction test plants or a ``JFOREX_JARS``
    fixture path is exactly what that child is meant to see.
    """
    inherited = _child_override_names(os.environ)
    for name in [name for name in os.environ if _is_external_credential_env(name)]:
        if name in inherited:
            continue
        os.environ.pop(name, None)


_clear_external_credential_env()
for _session_dir in (TEST_DATA_DIR, TEST_LOG_DIR):
    _session_dir.mkdir(parents=True, exist_ok=True)
if not _CHILD_PROCESS:
    # The parent owns the substitute .env; a child reads the same file through the
    # redirect and must not rewrite it while the parent is still running.
    ISOLATED_DOTENV_FILE.write_text("", encoding="utf-8")

# A child process gets its directories from ``sandboxed_env()`` (the parent's
# session root, or the directory the naming test chose), so here they are filled
# in rather than forced: forcing them would overwrite the value the test meant the
# child to see.
if _CHILD_PROCESS:
    os.environ.setdefault("DATA_DIR", str(TEST_DATA_DIR))
    os.environ.setdefault("TRADING_DATA_DIR", str(TEST_DATA_DIR))
else:
    os.environ["DATA_DIR"] = str(TEST_DATA_DIR)
    os.environ["TRADING_DATA_DIR"] = str(TEST_DATA_DIR)
# A developer's shell or .env must never turn the test suite into an alert
# source: the ops alert sink reads OPS_ALERT_WEBHOOK_URL from the environment.
# Set it blank rather than popping it: shared.constants load_dotenv() fills in
# missing variables from .env, but never overrides one that is already set, and
# create_sink_from_env treats blank as disabled.
os.environ["OPS_ALERT_WEBHOOK_URL"] = ""
# Same reasoning for the alert filters: a developer's environment must not
# change which records the suite's alert-sink tests see.
os.environ["OPS_ALERT_MIN_LEVEL"] = ""
os.environ["OPS_ALERT_EVENTS"] = ""
os.environ["OPS_ALERT_IGNORE"] = ""
os.environ["OPS_ALERT_FILL_DEVIATION_BPS"] = ""
if _CHILD_PROCESS:
    os.environ.setdefault("LOG_DIR", str(TEST_LOG_DIR))
else:
    os.environ["LOG_DIR"] = str(TEST_LOG_DIR)
# Removed rather than redirected: an exported TP_ACCOUNTS_ENV names a real credential file, and
# nothing in the suite may read one. Removing it leaves exactly one redirect in play - the roster
# of module constants below - so a test that patches a module default still changes what the code
# reads.
os.environ.pop(ACCOUNTS_ENV_ENV_VAR, None)


# --- the environment the suite keeps of its caller's ------------------------------------------- #

# A denylist of credential-shaped names was the first cut of this guard, and it leaves the rest of
# the caller's environment in place: a base URL pointing at the live broker, a PYTHONPATH that
# shadows a package, a HOME that reads the developer's own configuration, a TZ that moves a date
# boundary. None of that is the suite's business, so the environment is cleared down to an
# explicit allowlist instead - in the pytest process and in every child a test starts.
#
# What survives is the minimum the suite and its children need to run:
#   * PATH, TMP*, PATHEXT, COMSPEC, SystemRoot, windir and
#     NoDefaultCurrentDirectoryInExePath: the interpreter and the tools a test spawns must still
#     start, on every supported platform.
#   * locale and TZ: the platform reads them; a test needing another zone sets it itself.
#   * PYTHON*: the interpreter's own switches, plus the PYTHONPATH sandboxed_env() rebuilds.
#   * PYTEST_XDIST*: an xdist worker's own identity, set by the controller before this import.
#   * CI, GITHUB_*, RUNNER_TEMP: the CI job's context, which the workflows and the
#     workflow-simulation tests read (``GITHUB_REPOSITORY``, ``GITHUB_SHA``, the runner's own
#     paths). A credential-shaped name in that context - ``GITHUB_TOKEN`` - cannot come back
#     through the prefix: the builder drops it, the child's sweep drops it, and
#     ``test_a_child_never_sees_a_credential_variable_the_sweep_removed`` pins both.
#   * the documented opt-ins (TP_TEST_OHLCV_DIR, TP_INTEGRATION_BASE_URL, TRADING_PRODUCTION_DB,
#     DIFFERENTIAL_REAL_SLICE_CSV, REQUIRE_REAL_DATA_SLICE, PLAYWRIGHT_BROWSERS_PATH): each names
#     a path or flag a maintainer chose deliberately, and each test that reads one skips cleanly
#     when it is unset.
# HOME is not on the list: it is pointed at the session sandbox instead, so a test (or a child)
# never reads the caller's home directory. Anything else a feature reads from the environment
# arrives here for the first time as a silent skip - so a new variable is added to this list
# (with its reason) or pinned by a named test that fails without it, never left to be
# discovered by a reader that quietly saw nothing.
#
# The sandbox's own variables (DATA_DIR, LOG_DIR, the
# OPS_ALERT_* filters) are, because the sweep runs after they were forced: they hold this
# process's values by then, and a child that inherited them from sandboxed_env() must keep them
# - together with the names sandboxed_env() itself lists in TP_TEST_CHILD_ENV (see
# :func:`sandboxed_env`).
_SANDBOX_ENV_ALLOWLIST = frozenset(
    {
        "CI",
        "COMSPEC",
        "DATA_DIR",
        "DIFFERENTIAL_REAL_SLICE_CSV",
        "FAIL_ON_MISSING_DATA",
        "LANG",
        "LANGUAGE",
        "LOG_DIR",
        "NoDefaultCurrentDirectoryInExePath",
        "OPS_ALERT_EVENTS",
        "OPS_ALERT_FILL_DEVIATION_BPS",
        "OPS_ALERT_IGNORE",
        "OPS_ALERT_MIN_LEVEL",
        "OPS_ALERT_WEBHOOK_URL",
        "PATHEXT",
        "PATH",
        "PLAYWRIGHT_BROWSERS_PATH",
        "REQUIRE_REAL_DATA_SLICE",
        "RUNNER_TEMP",
        "SystemRoot",
        "TEMP",
        "TMP",
        "TMPDIR",
        "TP_INTEGRATION_BASE_URL",
        "TP_TEST_OHLCV_DIR",
        "TRADING_DATA_DIR",
        "TRADING_PRODUCTION_DB",
        "TZ",
        "windir",
    }
)
#: True prefixes - only these may be matched with ``startswith``, because a prefix is what
#: carries a family of names into the suite.
_SANDBOX_ENV_ALLOWLIST_PREFIXES = ("LC_", "PYTEST_XDIST")
#: Exact names the suite keeps. ``PYTHONHOME``/``PYTHONEXECUTABLE`` change which interpreter a
#: child runs, so the broad ``PYTHON`` prefix is not used: the suite's own switches are named
#: instead (the golden run sets each of them per child, and a child that needs another one
#: names it as an override). The CI job's context is named for the same reason a prefix is
#: not: a prefix would re-admit a renamed token with it (a ``GITHUB_PAT`` spells like a
#: credential to nobody), and these are exactly the variables the workflow-simulation tests
#: and the workflow steps read.
_SANDBOX_ENV_ALLOWLIST_NAMES = frozenset(
    {
        "PYTHONPATH",
        "PYTHONDONTWRITEBYTECODE",
        "PYTHONHASHSEED",
        "PYTHONIOENCODING",
        "PYTHONNOUSERSITE",
        "PYTHONPYCACHEPREFIX",
        "PYTHONUTF8",
        # The CI job's context: a token-shaped name in it is dropped by the sweep and again
        # by the builder (see the credential-variable child pin in test_suite_isolation).
        "GITHUB_REPOSITORY",
        "GITHUB_SHA",
        "GITHUB_REF",
        "GITHUB_ENV",
        "GITHUB_OUTPUT",
        "GITHUB_STEP_SUMMARY",
        "GITHUB_EVENT_NAME",
        "GITHUB_EVENT_PATH",
    }
)
# Where a sandboxed HOME points: inside the session sandbox, never the caller's home.
SANDBOX_HOME = _SESSION_ROOT / "home"



def _is_allowlisted_env(name: str) -> bool:
    """Whether *name* is part of the environment the suite may observe."""
    if (
        name in _SANDBOX_ENV_ALLOWLIST
        or name in _SANDBOX_ENV_ALLOWLIST_NAMES
        or name.startswith(_SANDBOX_ENV_ALLOWLIST_PREFIXES)
    ):
        return True
    if _CHILD_PROCESS and name in CHILD_MARKER_ENV_VARS:
        # A child keeps its own handoff: a process it starts with the inherited environment is
        # the next generation of the same sandbox, and it is guarded by the marker rather than
        # by a fresh build. The parent never allows these names, so a caller cannot use them to
        # reach a top-level run.
        return True
    if name == CHILD_ENV_OVERRIDES_ENV_VAR:
        return _child_markers_are_genuine(os.environ)
    return _child_markers_are_genuine(os.environ) and name in _child_override_names(os.environ)


def _enforce_env_allowlist() -> None:
    """Clear the caller's environment down to the allowlist.

    Runs in every process that imports this file, xdist workers included: an
    xdist worker inherits the controller's already-swept environment, so sweeping
    again changes nothing but HOME, while an environment variable *inherited
    further down* (a child of a worker, through a shell script) must not be able
    to silence the sweep - a process that merely carries ``PYTEST_XDIST_WORKER``
    is not a worker, and treating it like one would hand every descendant the
    unswept environment. The identity variables xdist's bootstrap installs are
    on the allowlist (``PYTEST_XDIST*``), so they survive it either way.
    """
    for name in [name for name in os.environ if not _is_allowlisted_env(name)]:
        os.environ.pop(name, None)
    # HOME points into the session sandbox, unless the parent named one for this child: a
    # test that hands its child a HOME of its own - a config-step probe, a fixture tree -
    # means it, and a sweep that clobbered it would fail that test for the wrong reason.
    inherited = _child_override_names(os.environ)
    if "HOME" not in inherited:
        os.environ["HOME"] = str(SANDBOX_HOME)
    if "USERPROFILE" not in inherited:
        if os.name == "nt":
            os.environ["USERPROFILE"] = str(SANDBOX_HOME)
        else:
            os.environ.pop("USERPROFILE", None)


_enforce_env_allowlist()
SANDBOX_HOME.mkdir(parents=True, exist_ok=True)
# Holds the ``sitecustomize`` a sandboxed child imports at startup - inside the session sandbox,
# so the suite leaves nothing behind in the checkout and a child cannot pick a different one.
CHILD_SANDBOX_SHIM_DIR = _SESSION_ROOT / "child-sandbox"


def sandboxed_env(
    *,
    shares_sandbox: bool = True,
    allow_unguarded_child: bool = False,
    credential_override_reason: str = "",
    **overrides: str,
) -> dict[str, str]:
    """The environment a subprocess a test starts must be handed.

    A child inherits this process's environment but none of its guards: the audit
    hook, the ``load_dotenv`` redirect and the patched ``*ACCOUNTS_ENV*`` constants
    all live in this process's memory, so a plain ``subprocess.run(...)`` hands the
    child the caller's whole environment and the child loads the checkout's real
    ``.env`` and resolves the real ``.accounts.env`` path when it imports a
    platform module.

    The returned mapping is the allowlisted environment plus the sandbox's own
    forced values, with *overrides* (``sandboxed_env(DATA_DIR=str(child_dir))``)
    applied last, and with a ``sitecustomize`` first on PYTHONPATH: Python imports
    it before any ``-c``/``-m`` code runs, it imports this conftest, and that
    installs the suite's guards inside the child as well. A ``PYTHONPATH``
    override is prepended rather than replaced, so a test that deliberately puts
    another tree on the path (the import-origin probe) keeps that shadowing while
    the shim stays in front of it.

    If the shim cannot import this conftest, the child exits 70 rather than
    run unguarded - for every interpreter, pytest or not: a sandboxed system
    ``python3`` has no pytest but can still import ``dotenv`` and the repo
    code that reads ``.env``, so interpreter capability was never the safety
    property (#597). ``allow_unguarded_child=True`` is the explicit opt-in
    for a test that deliberately runs such system-python scripts: the shim
    then warns once on stderr and lets the child run with NO audit hook, NO
    ``.env`` redirect and NO network guard, so the opting test must not let
    that child import repo code that reads ``.env`` or reach the network. The
    opt-in covers that one process only: the shim drops the variable on entry,
    so a grandchild it starts is guarded - and exits 70 - like any other.
    Only the keyword writes the flag (naming it as an override is refused), it is
    refused with ``shares_sandbox=False`` (no shim reads it there), the call
    sites are pinned in ``tests/test_suite_isolation.py``, and the child's
    ``GITHUB_API_URL`` defaults to a dead local port (#650).

    ``shares_sandbox=False`` is for a child that runs the repo's own suite as a
    pytest process: such a child loads this conftest through pytest, and sharing
    the parent's session directory would give it the parent's session instead of
    its own - so it gets the swept environment and sets up its own sandbox, the
    way a standalone run does.

    Lifetime: a child that shares the sandbox is owned by this pytest process.
    The session directory is removed when that process exits, so such a child must
    be finished before then - started, driven and joined (or killed) inside the
    test that started it; ``_shared_sandbox_children_are_finished`` fails the test
    that leaves one running. ``TP_TEST_CHILD_SANDBOX`` is spelled exactly ``"1"``:
    it is this module's own marker, and any other truthy spelling would read as a
    parent and send the child down the wrong branch.
    """
    if allow_unguarded_child and not shares_sandbox:
        # Only the shim reads the opt-in, and a self-sandboxing child does not get the shim
        # on its PYTHONPATH: the flag would be a silent no-op that reads like a decision.
        raise AssertionError(
            "sandboxed_env(allow_unguarded_child=True) with shares_sandbox=False: the opt-in "
            "is read only by the sandbox shim, which a self-sandboxing child does not load"
        )
    if CHILD_ALLOW_UNGUARDED_ENV_VAR in overrides:
        # Spelled as an override, the flag gets around the keyword - and the audited
        # call-site pin in tests/test_suite_isolation.py, which looks for the keyword.
        raise AssertionError(
            f"{CHILD_ALLOW_UNGUARDED_ENV_VAR} is set only by "
            "sandboxed_env(allow_unguarded_child=True), never as an override"
        )
    # A credential-shaped name is dropped here as well as swept in the child: an allowlist
    # prefix (``GITHUB_``) would otherwise re-admit one set after the import-time sweep - a
    # test's own ``monkeypatch.setenv``, or a tool that exported it later. An override the
    # parent named deliberately (the redaction tests plant a dummy key) is applied below.
    env = {
        name: value
        for name, value in os.environ.items()
        if _is_allowlisted_env(name) and not _is_external_credential_env(name)
    }
    env["DATA_DIR"] = os.environ["DATA_DIR"]
    env["TRADING_DATA_DIR"] = os.environ["TRADING_DATA_DIR"]
    env["LOG_DIR"] = os.environ["LOG_DIR"]
    # The opt-in is written only by the keyword below. Inside a genuine child a name in the
    # inherited override list is re-admitted from os.environ, so the flag (and its name in
    # that list) is dropped here rather than handed on to a grandchild (#690 review).
    env.pop(CHILD_ALLOW_UNGUARDED_ENV_VAR, None)
    if CHILD_ENV_OVERRIDES_ENV_VAR in env:
        env[CHILD_ENV_OVERRIDES_ENV_VAR] = ",".join(
            name
            for name in env[CHILD_ENV_OVERRIDES_ENV_VAR].split(",")
            if name and name != CHILD_ALLOW_UNGUARDED_ENV_VAR
        )
    env["OPS_ALERT_WEBHOOK_URL"] = ""
    env["OPS_ALERT_MIN_LEVEL"] = ""
    env["OPS_ALERT_EVENTS"] = ""
    env["OPS_ALERT_IGNORE"] = ""
    env["OPS_ALERT_FILL_DEVIATION_BPS"] = ""
    env.pop(ACCOUNTS_ENV_ENV_VAR, None)
    env["HOME"] = str(SANDBOX_HOME)
    if os.name == "nt":
        env["USERPROFILE"] = str(SANDBOX_HOME)
    else:
        env.pop("USERPROFILE", None)
    caller_pythonpath = overrides.pop("PYTHONPATH", None)
    # The real-DATA_DIR handoff is derived state like the nonce, never a choice
    # the naming test gets to make: an override here could only weaken the
    # child's guard, so it is dropped rather than honoured.
    overrides.pop(REAL_DATA_DIRS_ENV_VAR, None)
    pythonpath: list[str] = []
    if shares_sandbox:
        # The shim goes first, always: ``sitecustomize`` is the first one Python finds on
        # sys.path, and a caller-provided one (a fixture tree, or a stray file in a tree a
        # test happens to pass) must not be able to pre-empt the guard this child starts with.
        pythonpath.append(str(CHILD_SANDBOX_SHIM_DIR))
    if caller_pythonpath:
        # The caller's own path next, so it still shadows the checkout's packages - the
        # import-origin probe depends on that - but not the shim.
        pythonpath.extend(part for part in caller_pythonpath.split(os.pathsep) if part)
    pythonpath.append(str(PROJECT_ROOT))
    env["PYTHONPATH"] = os.pathsep.join(pythonpath)
    env.update(overrides)
    planted = sorted(name for name in overrides if _is_secret_shaped_name(name))
    if planted and not credential_override_reason.strip():
        # A credential-shaped value named for a child is the shape a leaked real credential
        # would take, so it is allowed only with the reason it is a fixture - the same bargain
        # the documented-exception marker makes in the static scan, and a reviewer reads the
        # reason against the value.
        raise AssertionError(
            f"sandboxed_env() was asked to hand a child a credential-shaped variable "
            f"({', '.join(planted)}): pass credential_override_reason= saying why that value "
            "is a fixture and not a real credential"
        )
    # Named, not just applied: a sharing child imports this file through the shim and a
    # self-sandboxing one through pytest, and both sweeps must keep the variables the
    # naming test meant the child to see. A child that starts its own child adds to the
    # list rather than replacing it.
    if overrides:
        inherited = [
            name for name in _child_override_names(env) if name != CHILD_ALLOW_UNGUARDED_ENV_VAR
        ]
        env[CHILD_ENV_OVERRIDES_ENV_VAR] = ",".join(sorted(dict.fromkeys([*inherited, *overrides])))
    # The provenance every child of this session carries: the nonce, the session directory it
    # was built for and the repo it was built from. A self-sandboxing child (one that runs the
    # repo's own suite, and loads this file through pytest again) is still a child of this
    # session - it inherits the recorded overrides, and it is not a caller-forged top level.
    env[CHILD_SESSION_ROOT_ENV_VAR] = str(_SESSION_ROOT)
    env[CHILD_REPO_ROOT_ENV_VAR] = str(PROJECT_ROOT)
    env[CHILD_NONCE_ENV_VAR] = _CHILD_NONCE
    # The real DATA_DIRs as *this* process resolved them - in a child, the set it
    # adopted from its own parent, so the roots propagate unchanged down the tree.
    # JSON, not os.pathsep: a root path may itself contain the separator (#563).
    # Sorted, so the encoding is deterministic; consumers still treat it as a set.
    env[REAL_DATA_DIRS_ENV_VAR] = json.dumps(sorted(str(root) for root in _REAL_DATA_DIRS))
    if allow_unguarded_child:
        # The shim pops it at startup and keeps the value in memory, so the opt-in
        # covers the one process this call hands the environment to and no
        # grandchild inherits it; it is not allowlisted either, so a child's own
        # sandboxed_env() cannot pick it back up.
        env[CHILD_ALLOW_UNGUARDED_ENV_VAR] = CHILD_ALLOW_UNGUARDED_FLAG_VALUE
        # The child runs with no network guard, and a helper with no GITHUB_API_URL falls
        # back to the real api.github.com (.github/scripts/post_comment.py::_request); aim it at a
        # dead local port unless the test named its own stub (#650).
        if "GITHUB_API_URL" not in overrides:
            env["GITHUB_API_URL"] = UNGUARDED_CHILD_GITHUB_API_URL
    if shares_sandbox:
        # The sharing flag is what makes the child inherit this session's directories instead
        # of building its own. The xdist identity belongs to the worker xdist started, never
        # to a child of it: a plain child that carried it would look like a worker to anything
        # that checks, and it has no meaning in a process execnet did not start.
        for name in [name for name in env if name.startswith("PYTEST_XDIST")]:
            env.pop(name, None)
        env[CHILD_SANDBOX_ENV_VAR] = CHILD_SANDBOX_FLAG_VALUE
    return env


def _write_child_sandbox_shim() -> None:
    """Write the ``sitecustomize`` every sandboxed child imports at startup.

    Importing this conftest is what gives the child the suite's guards: the audit
    hook that refuses the checkout's secret files and the network, the
    ``load_dotenv`` redirect, and - under the child flag - the lazy
    accounts-env isolation below instead of the suite's eager one. A child that
    starts without this environment (one a test forgot to hand it to) is exactly
    the leak ``tests/test_subprocess_env_contract.py`` fails on.

    If that import fails, the shim fails closed for EVERY child (#597): a
    sandboxed system-``python3`` child has no pytest but can still import
    ``dotenv`` and the repo code that reads ``.env``, so interpreter
    capability is not the safety property - it exits 70. The one exception
    is a test that opted in through ``sandboxed_env(allow_unguarded_child=True)``:
    the shim warns once on stderr and lets that child run with no audit
    hook, no ``.env`` redirect and no network guard.
    """
    # Only the parent writes it (see the call site): every child starts from the same bytes,
    # and a child rewriting the file another child is about to import is a race for no gain -
    # a half-written guard is a child with no guard.
    assert not _CHILD_PROCESS, (
        "only the parent writes the child shim: a child rewriting it would race another "
        "child importing it, and a half-written shim is an unguarded child"
    )
    CHILD_SANDBOX_SHIM_DIR.mkdir(parents=True, exist_ok=True)
    # The nonce a child's marker is only genuine with: written here, named in the environment
    # the child inherits, and read back by the child's own import of this file. A caller can
    # spell the marker variables; it cannot produce this for a directory it does not own.
    (_SESSION_ROOT / CHILD_NONCE_FILE_NAME).write_text(_CHILD_NONCE + "\n", encoding="utf-8")
    # The files this shim loads into a child, by repo-relative path: a guard that sweeps the
    # repo for hooks or credentials excludes the suite's own modules when - and only when -
    # this child of the sandbox loaded them, which is what the daemon exit-hook guard does.
    (_SESSION_ROOT / "sandbox-shim-loaded-files").write_text(
        "tests/conftest.py\n", encoding="utf-8"
    )
    (CHILD_SANDBOX_SHIM_DIR / "sitecustomize.py").write_text(
        "import importlib.util\n"
        "import os\n"
        "import sys\n"
        "\n"
        'if os.environ.get("'
        + CHILD_SANDBOX_ENV_VAR
        + '") == "'
        + CHILD_SANDBOX_FLAG_VALUE
        + '":\n'
        "    _shim = os.path.dirname(os.path.abspath(__file__))\n"
        "    # The opt-in covers only the process the test started: read it once and\n"
        "    # drop it, so no grandchild inherits an unguarded pass (#597).\n"
        "    _allow_unguarded = os.environ.pop('"
        + CHILD_ALLOW_UNGUARDED_ENV_VAR
        + "', None) == '"
        + CHILD_ALLOW_UNGUARDED_FLAG_VALUE
        + "'\n"
        "    try:\n"
        "        _repo = os.environ['TP_TEST_REPO_ROOT']\n"
        "        _path = os.path.join(_repo, 'tests/conftest.py')\n"
        "        _spec = importlib.util.spec_from_file_location('tp_test_conftest', _path)\n"
        "        _module = importlib.util.module_from_spec(_spec)\n"
        "        sys.modules['tp_test_conftest'] = _module\n"
        "        sys.modules['tests.conftest'] = _module\n"
        "        _spec.loader.exec_module(_module)\n"
        "    except BaseException as _guard_error:  # SystemExit too: never run unguarded\n"
        "        # The module was registered before exec_module ran, so a guard that\n"
        "        # died partway would otherwise stay importable as a half-initialised\n"
        "        # tests.conftest for the rest of the child's life.\n"
        "        sys.modules.pop('tp_test_conftest', None)\n"
        "        sys.modules.pop('tests.conftest', None)\n"
        "        # sitecustomize only prints an exception and the child runs anyway,\n"
        "        # so the fail-closed decision is made here (#597). EVERY sandboxed\n"
        "        # child whose guard cannot load exits 70: a system-python child has\n"
        "        # no pytest but can still import dotenv and the repo code that reads\n"
        "        # `.env`, so interpreter capability is not the safety property. The one\n"
        "        # exception is a test that opted in - "
        + CHILD_ALLOW_UNGUARDED_ENV_VAR
        + " == '"
        + CHILD_ALLOW_UNGUARDED_FLAG_VALUE
        + "', written by\n"
        "        # sandboxed_env(allow_unguarded_child=True) - which gets a warning\n"
        "        # and runs with no audit hook, no `.env` redirect and no network guard.\n"
        "        _unguarded = _allow_unguarded\n"
        "        _message = (\n"
        "            'tests/conftest.py failed to load in a sandboxed child '\n"
        "            f'({_guard_error!r}); '\n"
        "        )\n"
        "        if _unguarded:\n"
        "            _message += (\n"
        "                'child runs UNGUARDED: sandboxed_env('\n"
        "                'allow_unguarded_child=True) was set for it - no audit '\n"
        "                'hook, no `.env` redirect, no network guard'\n"
        "            )\n"
        "        else:\n"
        "            _message += 'refusing to run unguarded'\n"
        "        try:\n"
        "            sys.stderr.write(_message + '\\n')\n"
        "            sys.stderr.flush()\n"
        "        except Exception:\n"
        "            pass\n"
        "        if not _unguarded:\n"
        "            os._exit(70)\n"
        "    else:\n"
        "        # A caller-provided sitecustomize runs after the guard, never before it:\n"
        "        # this file is first on the child's PYTHONPATH so a stray one cannot\n"
        "        # pre-empt the audit hook, the .env redirect or the accounts-env guard.\n"
        "        # The first caller entry that holds one gets it run here, which is the\n"
        "        # one Python itself would have imported.\n"
        "        for _entry in os.environ.get('PYTHONPATH', '').split(os.pathsep):\n"
        "            if _entry in (_shim, _repo):\n"
        "                continue\n"
        "            _candidate = os.path.join(_entry, 'sitecustomize.py')\n"
        "            if os.path.isfile(_candidate):\n"
        "                _spec = importlib.util.spec_from_file_location(\n"
        "                    'caller_sitecustomize', _candidate\n"
        "                )\n"
        "                _module = importlib.util.module_from_spec(_spec)\n"
        "                sys.modules['caller_sitecustomize'] = _module\n"
        "                _spec.loader.exec_module(_module)\n"
        "                break\n",
        encoding="utf-8",
    )


if not _CHILD_PROCESS:
    # Only the parent writes it: every child starts from the same bytes, and a child
    # rewriting the file another child is about to import is a race for no gain.
    _write_child_sandbox_shim()



class SuiteHermeticityViolation(RuntimeError):
    """A test reached outside its sandbox.

    Raised inside an audit hook, so it surfaces as an ordinary exception in the offending
    frame. A ``RuntimeError`` subclass rather than an ``OSError`` on purpose: the failure must
    not be mistakable for the network error the call would have produced, and broad
    ``except Exception`` handlers in the code under test swallow it - which is why every
    violation is also recorded and fails the session at
    :func:`pytest_sessionfinish`.
    """


_REPO_SECRET_OPENS: list[str] = []
_NETWORK_VIOLATIONS: list[str] = []

# The node id of the test currently in its setup/call/teardown window, or ``None``
# for collection, session hooks and work a leaked thread does between tests. The
# audit hook runs on whichever thread made the socket call, so a violation is
# attributed to the test *running* on this thread only implicitly: a background
# thread spawned by a test fires while some other test (or no test) is current.
# The thread name is recorded alongside so a leaked worker stands out.
_CURRENT_TEST_NODEID: str | None = None

# Hits on the Dukascopy network-edge stubs (``_no_dukascopy_sdk_network``).
# Recorded and failed at session end like ``_NETWORK_VIOLATIONS``: the stub
# already turned what would have been a hermeticity violation into an ordinary
# downloader error, so without this handoff a swallowed stub hit would fail
# nothing. A test that exercises a stub on purpose consumes its own hits (see
# ``_consume_stub_hits`` in tests/test_suite_isolation.py).
_DUKASCOPY_STUB_HITS: list[str] = []


def dukascopy_stub_hits() -> tuple[str, ...]:
    """Every blocked Dukascopy network-edge call this session saw."""
    return tuple(_DUKASCOPY_STUB_HITS)


def _test_phase_label() -> str:
    if _CURRENT_TEST_NODEID is None:
        return "no test running"
    return f"test {_CURRENT_TEST_NODEID}"


def repo_secret_opens() -> tuple[str, ...]:
    """Every attempt this session made to open the checkout's real ``.accounts.env`` / ``.env``.

    An attempt is refused before the system call, so this is the backstop for the case where the
    refusal is swallowed by an ``except Exception`` in the code under test.
    """
    return tuple(_REPO_SECRET_OPENS)


def network_violations() -> tuple[str, ...]:
    """Every non-localhost socket operation refused this session."""
    return tuple(_NETWORK_VIOLATIONS)


def _is_secret_file_name(name: str) -> bool:
    """Whether ``name`` spells a secret file's name, folding case where the FS does."""
    if _CASE_INSENSITIVE_FS:
        return name.casefold() in _SECRET_FILE_NAMES_FOLDED
    return name in _SECRET_FILE_NAMES


def _repo_secret_path(raw_path: object) -> Path | None:
    """The checkout's real secret file ``raw_path`` names, or ``None``.

    The path is resolved before the name is compared, so a symlink to a secret file is caught by its
    target and not by the name someone gave the link. ``open`` is the hottest audit event in the
    process, so the resolve - a ``realpath`` that stats every component - runs only when it can
    change the answer: the resolved name differs from the given one only when the final component
    is a symlink, and a match is only possible when that name (given or resolved) is a secret file
    name. A plain file named anything else cannot resolve to a secret, so it returns ``None``
    after one ``lstat`` instead of a full resolution. Nothing is cached: a cache keyed on the path
    alone would hand back the previous answer for a path that is a symlink now, and the cwd a
    relative path resolves against can change inside a session.
    """
    if isinstance(raw_path, int) or raw_path is None:
        return None
    try:
        if isinstance(raw_path, bytes):
            raw_path = os.fsdecode(raw_path)
        candidate = Path(os.fspath(raw_path))
    except (TypeError, ValueError):
        return None
    if not _is_secret_file_name(candidate.name) and not os.path.islink(candidate):
        return None
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    # Both spellings of the name: a symlink keeps its own, its target keeps the real one.
    if not _is_secret_file_name(candidate.name) and not _is_secret_file_name(resolved.name):
        return None
    if _CASE_INSENSITIVE_FS:
        # ``Path`` equality stays case-sensitive on posix even where the file system is not.
        return resolved if str(resolved).casefold() in _REPO_SECRET_FILES_FOLDED else None
    return resolved if resolved in _REPO_SECRET_FILES else None


def _is_local_host(host: object) -> bool:
    """Whether ``host`` names this machine.

    ``None`` is the wildcard lookup (a bind, or "any" address), never a remote name.
    """
    if host is None:
        return True
    if isinstance(host, bytes):
        # The socket calls accept a name either way round, and a name stays a name when decoded.
        host = os.fsdecode(host)
    if not isinstance(host, str):
        return False
    candidate = host.strip("[]").strip().lower()
    if candidate in ("", "localhost", "0.0.0.0", "::"):
        return True
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        # A name that is not an IP literal stays unproven, and an unproven host is not local.
        return False


def _refuse_remote_host(host: object, action: str) -> None:
    if _is_local_host(host):
        return
    _NETWORK_VIOLATIONS.append(
        f"{action} {host!r} during {_test_phase_label()} "
        f"(thread {threading.current_thread().name})"
    )
    raise SuiteHermeticityViolation(
        f"the suite refused a {action} to {host!r}: tests must not reach the network. "
        "Point them at a fixture, a stub transport or localhost."
    )


_WRITE_OPEN_FLAGS = (
    os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
)


def _open_for_write(args: tuple) -> bool:
    """Whether an ``open`` audit event carries a write-capable mode.

    ``open()`` passes the mode string (``"r"``, ``"wb"``, ...) with the int
    flags alongside; ``os.open`` passes ``None`` for the mode and carries the
    flags alone.
    """
    mode = args[1] if len(args) > 1 else None
    if isinstance(mode, str) and any(flag in mode for flag in "wax+"):
        return True
    for candidate in args[1:3]:
        if isinstance(candidate, int) and candidate & _WRITE_OPEN_FLAGS:
            return True
    return False


def _refuse_real_data_dir_write(
    raw_path: object, action: str, dir_fd: object = None
) -> None:
    target = _real_data_dir_violation(raw_path, dir_fd)
    if target is None:
        return
    _REAL_DATA_DIR_VIOLATIONS.append(
        f"{action} {target} during {_test_phase_label()} "
        f"(thread {threading.current_thread().name})"
    )
    raise SuiteHermeticityViolation(
        f"the suite refused to {action} inside the real DATA_DIR {target}: "
        "tests must write under their sandboxed DATA_DIR (tmp_path), never "
        "the host's market data or catalog (#514)."
    )


def _audit_hook(event: str, args: tuple) -> None:
    """Record the two leaks that are invisible in a green run, and stop the network one.

    Installed at import time of this file, which is before collection: that is what makes it cover
    the import-time readers too (a module that discovers over HTTP while being imported is
    collected, not run).
    """
    if event == "open":
        secret = _repo_secret_path(args[0] if args else None)
        if secret is not None:
            _REPO_SECRET_OPENS.append(str(secret))
            raise SuiteHermeticityViolation(
                f"the suite refused to open the checkout's real {secret.name}: tests must not read"
                " or write it. A test that needs credentials writes its own under tmp_path."
            )
        if _open_for_write(args):
            _refuse_real_data_dir_write(args[0] if args else None, "write")
        return
    if event in ("os.rename", "os.replace", "os.link", "os.symlink"):
        # Audit shape: (src, dst, src_dir_fd, dst_dir_fd); -1 means "no fd".
        # Both ends matter: moving a file out of the real DATA_DIR is a
        # mutation of it just as moving one in is.
        for index, fd_index in ((0, 2), (1, 3)):
            _refuse_real_data_dir_write(
                args[index] if len(args) > index else None,
                event.removeprefix("os."),
                args[fd_index] if len(args) > fd_index else None,
            )
        return
    if event in ("os.remove", "os.unlink", "os.rmdir"):
        # Audit shape: (path, dir_fd).
        _refuse_real_data_dir_write(
            args[0] if args else None,
            event.removeprefix("os."),
            args[1] if len(args) > 1 else None,
        )
        return
    if event in ("os.mkdir", "os.chmod"):
        # Audit shape: (path, mode, dir_fd).
        _refuse_real_data_dir_write(
            args[0] if args else None,
            event.removeprefix("os."),
            args[2] if len(args) > 2 else None,
        )
        return
    if event == "os.truncate":
        _refuse_real_data_dir_write(args[0] if args else None, "truncate")
        return
    if event in ("os.chown", "os.utime"):
        # First arg is a path or an fd; dir_fd, when the API takes one, is
        # the trailing int argument (#514 pre-mortem). ``os.ftruncate``
        # audits as ``os.truncate`` above, whose fd form lands here via the
        # int-path resolution in ``_real_data_dir_violation``.
        _refuse_real_data_dir_write(
            args[0] if args else None,
            event.removeprefix("os."),
            args[-1] if len(args) > 1 and isinstance(args[-1], int) else None,
        )
        return
    if event == "socket.connect":
        address = args[1] if len(args) > 1 else None
        if isinstance(address, (str, bytes)):
            return  # AF_UNIX path: no network
        host = address[0] if isinstance(address, (tuple, list)) and address else address
        _refuse_remote_host(host, "connect")
        return
    if event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"):
        _refuse_remote_host(args[0] if args else None, "name lookup")
        return
    if event == "socket.getnameinfo":
        address = args[0] if args else None
        if isinstance(address, (str, bytes)):
            return  # AF_UNIX path
        host = address[0] if isinstance(address, (tuple, list)) and address else address
        _refuse_remote_host(host, "reverse name lookup")
        return
    if event in ("socket.sendto", "socket.sendmsg"):
        address = args[1] if len(args) > 1 else None
        if isinstance(address, (str, bytes)):
            return  # AF_UNIX path
        host = address[0] if isinstance(address, (tuple, list)) and address else address
        _refuse_remote_host(host, "send")


sys.addaudithook(_audit_hook)


# ``shared.constants`` and ``viewer.main`` load the checkout's real ``.env`` at import time, so
# the load is redirected to the empty session file. This has to be installed *before* the roster
# below is imported: importing it pulls in ``shared.constants``, which would otherwise load the
# real file before the redirect exists.
_real_load_dotenv = dotenv.load_dotenv


def _redirected_load_dotenv(path=None, stream=None, *args, **kwargs):
    """``dotenv.load_dotenv`` with the checkout's ``.env`` redirected to the session file.

    The path is read from either calling convention - ``load_dotenv(p)`` and
    ``load_dotenv(dotenv_path=p)`` are the same call, and a redirect that only saw the first would
    let the second load the real file. A caller that supplies a stream reads from it, so the file
    is not discovered for one - and ``stream=None`` is not a stream. A caller that names neither
    is resolved through the library's own discovery, which walks up from this file and would find
    the checkout's.
    """
    named = kwargs.pop("dotenv_path", None)
    target = path if path is not None else named
    if stream is None and target is None:
        try:
            discovered = dotenv.find_dotenv(usecwd=False)
        except Exception:  # pragma: no cover - discovery is best effort
            discovered = ""
        target = discovered or None
    # One expression of the path, forwarded once: a positional and a keyword copy of the same
    # argument is how a redirect ends up applied to one of them and not the other.
    if _repo_secret_path(target) == REPO_ENV_FILE:
        target = ISOLATED_DOTENV_FILE
    return _real_load_dotenv(target, stream, *args, **kwargs)


dotenv.load_dotenv = _redirected_load_dotenv


# ``DEFAULT_ACCOUNTS_ENV`` is the path of the checkout's real credential file, and it is a module
# constant in several modules plus a name imported from them in more. A copy in a test binds the
# value the module held at import time, so every copy is pointed at the session sandbox here,
# before collection: patching one module's attribute leaves the others reading the real file.
_ACCOUNTS_ENV_DEFINERS: tuple[tuple[str, str], ...] = (
    ("live_runner.accounts_env", "DEFAULT_ACCOUNTS_ENV"),
    ("live_runner.account_discovery", "DEFAULT_ACCOUNTS_ENV"),
    ("live_runner.ctrader_adapter", "DEFAULT_ACCOUNTS_ENV"),
    ("live_runner.daemon", "DEFAULT_ACCOUNTS_ENV"),
    ("scripts.live_smoke", "DEFAULT_ACCOUNTS_ENV"),
    ("live_runner.test_signal_trigger", "DEFAULT_ACCOUNTS_ENV"),
    ("live_runner.loss_breaker", "_ACCOUNTS_ENV"),
)
# These import the name from a module above, and the value they bind lands in function default
# arguments, which are frozen at import time. They are therefore imported *after* the definers
# have been patched: that is the only moment the frozen copy can be given the sandbox path.
_ACCOUNTS_ENV_IMPORTERS: tuple[tuple[str, str], ...] = (
    ("live_runner.preflight", "DEFAULT_ACCOUNTS_ENV"),
    ("live_runner.brokers.ctrader", "DEFAULT_ACCOUNTS_ENV"),
)
ACCOUNTS_ENV_MODULES = _ACCOUNTS_ENV_DEFINERS + _ACCOUNTS_ENV_IMPORTERS


class _AfterExecLoader:
    """Delegate to a module loader and call back once the module has executed."""

    def __init__(self, loader: object, after_exec: Callable[[ModuleType], None]) -> None:
        self._loader = loader
        self._after_exec = after_exec

    def create_module(self, spec: object) -> object:
        return self._loader.create_module(spec)  # type: ignore[attr-defined]

    def exec_module(self, module: ModuleType) -> None:
        self._loader.exec_module(module)  # type: ignore[attr-defined]
        self._after_exec(module)

    def __getattr__(self, name: str) -> object:
        return getattr(self._loader, name)


class _AfterImportHook:
    """Call ``after_import`` with a module as soon as something imports it.

    ``after_import`` maps a module name to its callback. The callback runs before the
    importing statement continues, so whoever binds a name from the module binds what the
    callback left there.
    """

    def __init__(self, after_import: Mapping[str, Callable[[ModuleType], None]]) -> None:
        self._after_import = dict(after_import)
        self._resolving = threading.local()

    def find_spec(self, fullname: str, path: object = None, target: object = None) -> object:
        # Two hooks (or ``_ChildAccountsEnvFinder``) ask every other finder too, this one
        # included: without the flag they would call each other forever.
        callback = self._after_import.get(fullname)
        if callback is None or getattr(self._resolving, "active", False):
            return None
        self._resolving.active = True
        try:
            spec = importlib.util.find_spec(fullname)
        finally:
            self._resolving.active = False
        if spec is not None and spec.loader is not None:
            spec.loader = _AfterExecLoader(spec.loader, callback)  # type: ignore[assignment]
        return spec


class _ViewerMainImportHook(_AfterImportHook):
    """The hook that stubs the task resume; its own type so a test can tell it apart."""


def _install_bytecode_cache() -> None:
    """Reuse compiled platform modules and test files; see ``tests/bytecode_cache.py``."""
    try:
        import pwd

        # Not ``$HOME``, which is a throwaway directory by now, and not the checkout,
        # which can lie inside the protected DATA_DIR.
        home = pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError):  # Windows, or a container uid without a user entry
        return
    directory = Path(home) / ".cache" / "tp-test-bytecode"
    source = PROJECT_ROOT / "tests" / "bytecode_cache.py"
    # The isolation suite copies this conftest into bare trees; those run uncached.
    if _real_data_dir_violation(directory) is not None or not source.is_file():
        return
    # By path: a child can have another ``tests`` package first on its path.
    spec = importlib.util.spec_from_file_location("tp_test_bytecode_cache", source)
    assert spec is not None and spec.loader is not None
    bytecode_cache = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bytecode_cache)
    cache = bytecode_cache.BytecodeCache(directory)
    if not _CHILD_PROCESS:
        bytecode_cache.cache_rewritten_asserts(cache)

    def _cache_loaded_code(module: ModuleType) -> None:
        bytecode_cache.cache_platform_modules(module, cache)

    sys.meta_path.insert(0, _AfterImportHook({"shared.loaded_code": _cache_loaded_code}))


def _isolate_accounts_env() -> None:
    for module_name, attribute in ACCOUNTS_ENV_MODULES:
        module = importlib.import_module(module_name)
        if not hasattr(module, attribute):
            raise AssertionError(
                f"{module_name} no longer defines {attribute}; the accounts-env roster in "
                "tests/conftest.py is stale and the real .accounts.env would be read again"
            )
        setattr(module, attribute, ISOLATED_ACCOUNTS_ENV)


class _ChildAccountsEnvLoader:
    """Wrap one module loader so its accounts-env constants are patched after import.

    Everything but ``exec_module`` is delegated, through ``__getattr__`` for the parts this
    class does not name: ``python -m`` reads a loader's ``get_code``, and a wrapper that
    only spoke the import protocol would break every ``-m`` child.
    """

    def __init__(self, loader: object) -> None:
        self._loader = loader

    def create_module(self, spec: object) -> object:
        return self._loader.create_module(spec)  # type: ignore[attr-defined]

    def exec_module(self, module: object) -> None:
        self._loader.exec_module(module)  # type: ignore[attr-defined]
        for name, value in list(vars(module).items()):  # type: ignore[arg-type]
            if isinstance(value, (bool, int, float)):
                continue
            resolved = _repo_secret_path(value)
            if resolved == REPO_ACCOUNTS_ENV:
                setattr(module, name, ISOLATED_ACCOUNTS_ENV)
            elif resolved == REPO_ENV_FILE:
                setattr(module, name, ISOLATED_DOTENV_FILE)

    def __getattr__(self, name: str) -> object:
        return getattr(self._loader, name)


class _ChildAccountsEnvFinder:
    """Patch the accounts-env constants of every first-party module, lazily.

    A child cannot run the suite's eager isolation: importing the roster's eleven modules before
    the child's own code starts would make a ``--help`` probe as heavy as the daemon it is meant
    to avoid importing. Wrapping the loader instead patches each module as it finishes importing,
    in dependency order, so a module that binds the name from another one binds the patched value
    exactly like the suite's own sweep.

    The wrap is by file, not by package name: the accounts-env constant lives in ``live_runner``
    and ``scripts`` today, and a constant that appears in another first-party package tomorrow
    (``shared``, ``viewer``) must be patched the same way. Only modules whose file is inside this
    checkout are wrapped, so stdlib and site-packages imports keep their own loaders.
    """

    #: The checkout root, resolved. ``sandboxed_env()`` builds its PYTHONPATH from this
    #: spelling, so an ordinary child hits the fast path below; any other spelling a child
    #: imports through (a symlink, an editable install) is resolved by ``_is_repo_file``.
    _REPO_PREFIXES = (str(PROJECT_ROOT) + os.sep,)

    def _is_repo_file(self, origin: str) -> bool:
        """Whether *origin* is a file inside this checkout, by any spelling of the root.

        A child can reach the checkout through a path the prefixes do not match - a symlink,
        an editable install, a path with a redundant component - and an unwrapped module is a
        leak the audit hook only catches on open. The prefix check is the fast path for the
        ordinary spelling; anything else is resolved, which is a handful of stat calls per
        module the ordinary spelling never pays for.
        """
        if origin.startswith(self._REPO_PREFIXES):
            return True
        try:
            return Path(origin).resolve().is_relative_to(PROJECT_ROOT)
        except (OSError, ValueError):
            return False

    def find_spec(self, fullname: str, path: object = None, target: object = None) -> object:
        for finder in sys.meta_path:
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            spec = finder.find_spec(fullname, path, target)  # type: ignore[attr-defined]
            if spec is None:
                continue
            origin = getattr(spec, "origin", None)
            if (
                origin
                and spec.loader is not None
                and hasattr(spec.loader, "exec_module")
                and self._is_repo_file(str(origin))
            ):
                spec.loader = _ChildAccountsEnvLoader(spec.loader)
            return spec
        return None


def _install_child_accounts_env_guard() -> None:
    """Give a child the accounts-env isolation the suite applies to itself.

    The audit hook refuses the checkout's real ``.accounts.env`` in a child too, but refusing an
    open is a backstop: the child must resolve the *session sandbox* path in the first place, or a
    reader that never opens the file (a discovery that only lists what the path's parent holds)
    still looks at the checkout.
    """
    if not _CHILD_PROCESS:
        return
    finder = _ChildAccountsEnvFinder()
    if not any(existing is finder for existing in sys.meta_path):
        sys.meta_path.insert(0, finder)


if _CHILD_PROCESS:
    # A child imports this conftest from the shim, before its own code: the guard has to be in
    # place by then, and the eager roster would import eleven modules to do what the finder does
    # on the module the child actually needs.
    _install_child_accounts_env_guard()
    _install_bytecode_cache()
else:
    _install_bytecode_cache()
    _isolate_accounts_env()


def snapshot_tree(root: Path) -> dict[str, tuple[int, int]]:
    """``{relative path: (size, mtime_ns)}`` for every file and directory under ``root``."""
    snapshot: dict[str, tuple[int, int]] = {}
    if not root.exists():
        return snapshot
    for dirpath, dirnames, filenames in os.walk(root):
        for name in (*dirnames, *filenames):
            path = Path(dirpath) / name
            try:
                stat = path.lstat()
            except OSError:
                continue
            snapshot[path.relative_to(root).as_posix()] = (stat.st_size, stat.st_mtime_ns)
    return snapshot


def diff_snapshots(
    before: dict[str, tuple[int, int]], after: dict[str, tuple[int, int]]
) -> list[str]:
    changes = [f"created: {p}" for p in sorted(after.keys() - before.keys())]
    changes += [f"deleted: {p}" for p in sorted(before.keys() - after.keys())]
    modified = sorted(p for p in before.keys() & after.keys() if before[p] != after[p])
    changes += [f"modified: {p}" for p in modified]
    return changes


_REPO_TREES_BEFORE: dict[str, dict[str, tuple[int, int]]] = {}


def pytest_configure(config: pytest.Config) -> None:
    # G28 patch guard: install the session-level MonkeyPatch recorder before
    # any fixture runs - autouse fixtures execute in name order, so a
    # function-scoped fixture cannot guarantee it wraps theirs. Runs on xdist
    # workers too (each is its own process).
    from tests.live_patch_guard import session_guard

    session_guard()
    # Controller only: xdist workers would each snapshot a tree the others are racing against.
    if hasattr(config, "workerinput"):
        return
    global _REPO_TREES_BEFORE
    _REPO_TREES_BEFORE = {str(root): snapshot_tree(root) for root in WATCHED_REPO_DIRS}


def _fail_session(session: pytest.Session, message: str) -> None:
    print(message, file=sys.stderr)
    session.exitstatus = pytest.ExitCode.TESTS_FAILED


def _watched_repo_dirs_changed() -> list[str]:
    if not _REPO_TREES_BEFORE:
        # Nothing to compare against: this process is an xdist worker (it does not snapshot, because
        # its siblings are still writing the tree), or a direct call outside a run.
        return []
    changes: list[str] = []
    for root, before in _REPO_TREES_BEFORE.items():
        changes.extend(
            f"{root}: {change}" for change in diff_snapshots(before, snapshot_tree(Path(root)))
        )
    return changes


def _is_suite_module(module: object) -> bool:
    """Whether ``module`` lives under this repo's ``tests/`` tree.

    The suite's own modules legitimately hold the real path - they compare against it - so the
    sweep skips them. It is a guard for *production* readers: the audit hook is what stops a test
    from using the path.
    """
    source = getattr(module, "__file__", None)
    if not source:
        return False
    try:
        return Path(source).resolve().is_relative_to((PROJECT_ROOT / "tests").resolve())
    except (OSError, ValueError):
        return False


def _accounts_env_readers() -> list[str]:
    """Every imported module whose ``*ACCOUNTS_ENV*`` attribute is still the real file.

    Swept at session end, when ``sys.modules`` holds everything the run imported: a *new* module
    that resolves its own copy of the path is a leak the roster cannot know about, and it would
    otherwise stay invisible until the file's owner noticed a fake account in discovery.
    """
    offenders: list[str] = []
    for module_name, module in list(sys.modules.items()):
        if module is None:
            continue
        try:
            namespace = list(vars(module).items())
        except Exception:  # pragma: no cover - a module without a usable __dict__
            continue
        attributes = [
            (name, value)
            for name, value in namespace
            if "ACCOUNTS_ENV" in name and not isinstance(value, (bool, int, float))
        ]
        # Resolving a module's file is the slow part, so only do it for a module
        # that carries such a name at all.
        if not attributes or _is_suite_module(module):
            continue
        for name, value in attributes:
            try:
                candidate = Path(os.fspath(value))
            except (TypeError, ValueError):
                continue
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if resolved == REPO_ACCOUNTS_ENV:
                offenders.append(f"{module_name}.{name}")
    return offenders


# Violations an xdist worker recorded and handed to the controller through ``workeroutput``.
# A worker's own ``session.exitstatus`` is ignored by xdist, so without this handoff a swallowed
# violation on a worker would fail nothing.
_WORKER_VIOLATIONS: list[str] = []


def _hermeticity_failure_messages(session: pytest.Session) -> list[str]:
    """Every sandbox escape this process recorded, as session-failure messages."""
    failures: list[str] = []

    # The directory check runs in the controller only - an xdist worker would snapshot a tree its
    # siblings are still writing. The other guards run in every process, because a worker is a
    # separate process in which the tests really ran.
    if not hasattr(session.config, "workerinput"):
        changes = _watched_repo_dirs_changed()
        if changes:
            shown = "\n  ".join(changes[:25])
            more = f"\n  ... and {len(changes) - 25} more" if len(changes) > 25 else ""
            failures.append(
                "\n\nERROR: the repo directories the suite must leave alone changed during the test"
                f" session:\n  {shown}{more}"
                "\nTests must write under tmp_path / the session DATA_DIR / LOG_DIR only. This"
                " check cannot tell which process made the change: if a running viewer or daemon"
                " in this checkout wrote it, stop that process or run the suite from a separate"
                " checkout."
            )

    secret_opens = repo_secret_opens()
    if secret_opens:
        shown = "\n  ".join(dict.fromkeys(secret_opens))
        failures.append(
            "\n\nERROR: the test session tried to open the checkout's real credential"
            f" file(s):\n  {shown}"
            "\nconftest points every DEFAULT_ACCOUNTS_ENV at the session sandbox and redirects"
            " the .env load. Something named the file directly: a test that needs credentials must"
            " write its own under tmp_path. Each attempt also raised SuiteHermeticityViolation,"
            " which broad exception handlers can swallow."
        )

    readers = _accounts_env_readers()
    if readers:
        shown = "\n  ".join(dict.fromkeys(readers))
        failures.append(
            f"\n\nERROR: these modules still resolve the real {REPO_ACCOUNTS_ENV}:\n  {shown}"
            "\nAdd them to ACCOUNTS_ENV_MODULES in tests/conftest.py, or stop building the path."
        )

    network = network_violations()
    if network:
        shown = "\n  ".join(dict.fromkeys(network))
        failures.append(
            f"\n\nERROR: the test session attempted to reach the network:\n  {shown}"
            "\nTests must run against a fixture, a stub transport or localhost. The offending call"
            " also raised SuiteHermeticityViolation, which broad exception handlers can swallow."
        )

    data_dir_writes = real_data_dir_violations()
    if data_dir_writes:
        shown = "\n  ".join(dict.fromkeys(data_dir_writes))
        failures.append(
            f"\n\nERROR: the test session tried to write into a real DATA_DIR:\n  {shown}"
            "\nTests must write under their sandboxed DATA_DIR only — a stray catalog.json or"
            " parquet in the host's market-data tree corrupts the live platform's view of its"
            " own data (#514). Each attempt also raised SuiteHermeticityViolation, which broad"
            " exception handlers can swallow."
        )

    stub_hits = dukascopy_stub_hits()
    if stub_hits:
        shown = "\n  ".join(dict.fromkeys(stub_hits))
        failures.append(
            "\n\nERROR: the Dukascopy network-edge stubs blocked calls that would have"
            f" reached the network:\n  {shown}"
            "\nEach became an ordinary downloader error instead of a socket violation, so nothing"
            " else would have failed. A test reached a real download path: give it a fixture, a"
            " stub transport or localhost, or an explicit patch of the fetch edge. A test that"
            " exercises a stub on purpose must consume its own hits."
        )

    return failures


def pytest_sessionfinish(session: pytest.Session) -> None:
    """Fail the run loudly when the suite escaped its sandbox.

    Three independent guards, because each one fails silently on its own:

    * a watched repo directory (``data/``, then ``logs/``) changed;
    * the checkout's real ``.accounts.env`` or ``.env`` was opened;
    * a module still resolves an ``*ACCOUNTS_ENV*`` attribute to the real ``.accounts.env``;
    * a non-localhost socket operation was attempted (see ``_audit_hook``).

    Limits, by design: the window is ``pytest_configure`` to here, so writes after the session
    (atexit handlers, threads still running after the last test) are not seen. The directory check
    cannot attribute a change to the suite: any process writing ``data/`` during the run (e.g. a
    live viewer or daemon in the same checkout) fails it too. The remedy is to stop that process or
    run the suite elsewhere. Python subprocesses a test starts inherit the environment but not the
    audit hook, the ``load_dotenv`` redirect or the patched module constants, so a child that
    imports ``shared.constants`` loads the checkout's real ``.env`` again; tests that spawn
    children must pass them a sandboxed environment explicitly.

    Under xdist the picture splits: the directory check runs in the controller only (a worker
    would snapshot a tree its siblings are still writing), while the other guards run in every
    process because a worker is where the tests really ran. A worker's ``exitstatus`` is ignored
    by the controller, so the worker hands its findings to the controller through
    ``config.workeroutput`` and :func:`pytest_testnodedown` collects them there.
    """
    failures = _hermeticity_failure_messages(session)
    if hasattr(session.config, "workerinput"):
        workeroutput = getattr(session.config, "workeroutput", None)
        if isinstance(workeroutput, dict):
            workeroutput["tp_violations"] = failures
        for message in failures:
            print(message, file=sys.stderr)
        return
    for message in dict.fromkeys((*failures, *_WORKER_VIOLATIONS)):
        _fail_session(session, message)


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: object, error: object) -> None:
    """Collect the hermeticity violations an xdist worker could not fail the session with.

    ``optionalhook`` because ``pytest_testnodedown`` is an xdist hookspec: without the plugin
    (``-p no:xdist``, or a ``dev`` extra that was never installed) pluggy would otherwise reject
    the unknown hook and the whole run would die in plugin validation.
    """
    workeroutput = getattr(node, "workeroutput", None)
    if isinstance(workeroutput, dict):
        reported = workeroutput.get("tp_violations")
        if isinstance(reported, list):
            _WORKER_VIOLATIONS.extend(str(item) for item in reported)


def _requested_browser_name(item: pytest.Item) -> str:
    callspec = getattr(item, "callspec", None)
    if callspec is not None:
        browser_name = callspec.params.get("browser_name")
        if isinstance(browser_name, str) and browser_name:
            return browser_name

    configured = item.config.getoption("browser", default=None)
    if isinstance(configured, (list, tuple)):
        for candidate in configured:
            if isinstance(candidate, str) and candidate:
                return candidate
    if isinstance(configured, str) and configured:
        return configured
    return "chromium"


def _is_missing_browser_error(message: str) -> bool:
    normalized = message.lower()
    return (
        "executable doesn't exist" in normalized
        or ("browser" in normalized and "not found" in normalized)
    )


class _LiveDatabaseNamespace(ModuleType):
    """Read-only aggregate of the modules ``shared.database`` was split into.

    ``monkeypatch.setattr`` on this namespace would succeed but reach no
    production code, so writes raise instead of passing vacuously - patch the
    owning module directly.
    """

    def __setattr__(self, name: str, value: object) -> None:
        raise AssertionError(
            "the shared.database namespace is read-only; "
            "monkeypatch the owning module instead"
        )

    def __delattr__(self, name: str) -> None:
        raise AssertionError(
            "the shared.database namespace is read-only; "
            "monkeypatch the owning module instead"
        )


def _live_database_namespace() -> ModuleType:
    """Aggregate view of the modules the old ``shared.database`` was split into.

    Test helpers receive this as ``database``/``database_module`` and read the
    old module's surface; attribute lookup delegates to the owning module.
    ``monkeypatch.setattr`` on the namespace does NOT propagate to the owners -
    patch the owner module directly.
    """
    import live_runner.accounts_store as accounts_store
    import live_runner.control_state as control_state
    import live_runner.deployments_store as deployments_store
    import live_runner.ledger.store as ledger_store
    import shared.db.core as db_core
    import shared.db.live_models as live_models
    import shared.services_store as services_store

    module = _LiveDatabaseNamespace("shared.database")
    owners = (
        db_core,
        live_models,
        services_store,
        ledger_store,
        control_state,
        deployments_store,
        accounts_store,
    )

    def _getattr(name: str):
        for owner in owners:
            try:
                return getattr(owner, name)
            except AttributeError:
                continue
        raise AttributeError(
            f"module {module.__name__!r} has no attribute {name!r}"
        )

    ModuleType.__setattr__(module, "__getattr__", _getattr)
    return module


def _schema_template(tables: tuple[str, ...]) -> Path:
    """A closed SQLite file holding ``create_all`` of *tables* and no rows.

    Creating the schema is the same work with the same result for every test,
    so it is done once and the sandboxes start from a copy of the file. Keyed
    by the registered tables: a test that imports another model module first
    gets the schema that ``create_all`` would have given it.
    """
    from shared.db import core as _db_core

    if tables not in _SCHEMA_TEMPLATES:
        path = _SESSION_ROOT / f"schema-template-{os.getpid()}-{len(_SCHEMA_TEMPLATES)}.db"
        engine = _db_core.create_engine(f"sqlite:///{path.as_posix()}")
        _db_core.event.listen(engine, "connect", _db_core._configure_sqlite_connection)
        SQLModel.metadata.create_all(engine)
        # The last connection to close folds the WAL back into the file.
        engine.dispose()
        _SCHEMA_TEMPLATES[tables] = path
    return _SCHEMA_TEMPLATES[tables]


_SCHEMA_TEMPLATES: dict[tuple[str, ...], Path] = {}


def _make_sandbox_db(monkeypatch, tmp_path: Path, *, create_schema: bool):
    """Build a throwaway database sandbox and restore state after.

    The production engine URL is built from ``DB_PATH`` at import time, so the
    engine swap below is what actually isolates database access; patching
    ``DB_PATH`` alongside keeps any code that resolves paths from the module
    consistent, and ``DATA_DIR`` stays patched because ``init_db()`` mkdirs it
    and the artifact writers (``DATA_DIR / "backtests"``) must land in the
    sandbox too.
    """
    from shared.db import core as _db_core

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    db_path = data_dir / "backtests.db"
    if create_schema:
        shutil.copyfile(_schema_template(tuple(sorted(SQLModel.metadata.tables))), db_path)

    engine = _db_core.create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    _db_core.event.listen(engine, "connect", _db_core._configure_sqlite_connection)

    monkeypatch.setattr(_db_core, "ENGINE", engine)
    monkeypatch.setattr(_db_core, "DB_PATH", db_path)
    monkeypatch.setattr(_db_core, "DATA_DIR", data_dir)
    # False on purpose: tests (and production code paths) must still be able to
    # call init_db() and run _migrate_schema() — e.g. the per-deployment UNIQUE
    # index migrations in the store modules.
    monkeypatch.setattr(_db_core, "_DB_INITIALIZED", False)

    try:
        yield _live_database_namespace(), engine, data_dir
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def _no_external_credentials():
    """Keep a credential-shaped variable set without ``monkeypatch`` out of the next test."""
    _clear_external_credential_env()


@pytest.fixture(autouse=True)
def _no_dukascopy_sdk_network():
    """Keep tests off the Dukascopy ``.bi5`` datafeed fetch edge.

    Viewer download tasks run on background threads that can outlive the
    per-test monkeypatch window, so under a randomized order an accidental
    real fetch fires while an unrelated test - or no test - is current.
    Stubbing the edge itself turns that leak into an ordinary task failure
    inside the downloader, which its callers already handle - and every hit
    is recorded and fails the session at :func:`pytest_sessionfinish` like a
    network violation, so a stub hit can never pass silently. Tests that
    exercise the fetcher patch the same attribute themselves; a test-local
    ``monkeypatch.setattr`` wins for the duration of the test and this
    fixture's undo restores the real callable afterwards.
    """
    from data_tools.dukascopy import native as dukascopy_native

    async def _blocked_fetch_one(*args, **kwargs):
        _DUKASCOPY_STUB_HITS.append(
            f"dukascopy_native._fetch_one during {_test_phase_label()} "
            f"(thread {threading.current_thread().name})"
        )
        raise RuntimeError(
            "the suite must not fetch Dukascopy .bi5 files over the network; "
            "patch dukascopy_native._fetch_one or download_bi5_files"
        )

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(dukascopy_native, "_fetch_one", _blocked_fetch_one)
        yield


@pytest.fixture(autouse=True)
def _no_viewer_interrupted_task_resume():
    """Keep ``TestClient(app)`` lifespans from resuming persisted download tasks.

    The viewer lifespan marks queued/running ``BackgroundTaskRecord`` rows
    interrupted and ``_resume_interrupted_tasks`` re-dispatches them - including
    Dukascopy/JForex downloads that spawn ``run_download`` threads. Task records
    live in the session-shared DATA_DIR database, so a lifespan entered by one
    test resumes whatever an earlier test left behind, and the resumed worker
    threads then run real fetches while unrelated tests are current (the leak
    ``_no_dukascopy_sdk_network`` can only blunt, not prevent).

    Only the lifespan entry point is stubbed: tests that exercise resume call
    ``viewer.tasks.recovery.resume_interrupted_tasks`` directly and still see
    the real function. ``app.router.lifespan_context`` is what ``TestClient``
    runs on ``__enter__``, so wrapping it covers every ``with TestClient(app)``
    in the suite without touching production code. A test that has not imported
    ``viewer.main`` yet gets the wrap when it does, through
    :class:`_ViewerMainImportHook`: importing the whole viewer here would cost
    every one-file run several seconds, whether or not it touches the viewer.
    """
    undo: list[Callable[[], None]] = []
    wrapped: list[ModuleType] = []

    def _wrap_lifespan(viewer_main_module: ModuleType) -> None:
        wrapped.append(viewer_main_module)
        app = viewer_main_module.app
        original_lifespan = app.router.lifespan_context

        @contextlib.asynccontextmanager
        async def _lifespan_without_task_resume(lifespan_app):
            import viewer.tasks.recovery as recovery_module

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(
                    recovery_module, "resume_interrupted_tasks", lambda: None
                )
                async with original_lifespan(lifespan_app):
                    yield

        def _restore() -> None:
            app.router.lifespan_context = original_lifespan

        app.router.lifespan_context = _lifespan_without_task_resume
        undo.append(_restore)

    loaded = sys.modules.get("viewer.main")
    if loaded is not None:
        _wrap_lifespan(loaded)
    # Installed even when the module is loaded: a test may drop it from
    # ``sys.modules`` and import a fresh app, which needs the wrap as well.
    hook = _ViewerMainImportHook({"viewer.main": _wrap_lifespan})
    sys.meta_path.insert(0, hook)
    try:
        yield
    finally:
        # A test that replaced ``sys.meta_path`` may already have dropped it.
        with contextlib.suppress(ValueError):
            sys.meta_path.remove(hook)
        for restore in reversed(undo):
            restore()
        # ... and then its viewer import went past the hook: say so, because the
        # lifespan would have resumed real downloads without any other sign.
        current = sys.modules.get("viewer.main")
        if hasattr(current, "app") and not any(module is current for module in wrapped):
            pytest.fail("viewer.main was imported without the task-resume stub", pytrace=False)


@pytest.fixture
def isolated_db_sandbox(monkeypatch, tmp_path: Path):
    """Redirect the database stores at a throwaway SQLite database (pre-created
    schema). Yields ``(database_module, engine, data_dir)``."""
    yield from _make_sandbox_db(monkeypatch, tmp_path, create_schema=True)


@pytest.fixture
def isolated_db(isolated_db_sandbox):
    """Alias of :func:`isolated_db_sandbox`."""
    return isolated_db_sandbox


@pytest.fixture
def isolated_db_no_schema(monkeypatch, tmp_path: Path):
    """Sandbox without pre-created schema: for tests that exercise
    ``init_db()``'s migration path over a hand-built legacy layout."""
    yield from _make_sandbox_db(monkeypatch, tmp_path, create_schema=False)


def seed_live_deployments(
    database, deployment_ids, *, account_id: str = "fixture-account"
) -> None:
    """Create the parent rows that a fixture's synthetic signals point at.

    ``live_signals.deployment_id`` carries a foreign key, so a fixture writing a signal has to write
    its deployment first, exactly like production code does. One definition, because several modules
    write signals against synthetic ids and every one of them predates the constraint.
    """
    from shared.db import core as _db_core
    from shared.db.live_models import LiveAccountModel, LiveDeploymentModel

    _db_core.init_db()
    with _db_core.get_session() as session:
        if session.get(LiveAccountModel, account_id) is None:
            session.add(
                LiveAccountModel(id=account_id, broker="fixture", name=account_id)
            )
            session.flush()
        for deployment_id in deployment_ids:
            if session.get(LiveDeploymentModel, deployment_id) is None:
                session.add(
                    LiveDeploymentModel(
                        id=deployment_id,
                        strategy_name=f"fixture-{deployment_id}",
                        account_id=account_id,
                        symbols_json=[],
                        timeframe="1m",
                        status="PAUSED",
                    )
                )
        session.commit()


@contextlib.contextmanager
def _viewer_state_lock(lock, name: str):
    """Acquire a viewer state lock with a timeout so a leaked thread holding
    it fails the test loudly instead of hanging the whole suite."""
    if not lock.acquire(timeout=5):
        raise RuntimeError(
            f"viewer state reset timed out acquiring {name}: a thread leaked "
            "by an earlier test still holds the lock"
        )
    try:
        yield
    finally:
        lock.release()


def _join_viewer_task_threads(tasks: list, *, timeout: float = 2.0) -> None:
    """Signal and briefly join viewer worker threads a test left behind.

    Download/backtest/agent tasks run on daemon threads registered as
    ``task["thread"]``; a worker still alive at reset time would keep fetching
    or writing while later tests are current. ``stop_event`` asks the
    cooperative loops to exit, then each thread gets a short join - the threads
    are daemon, so one that ignores the signal cannot pin the interpreter, but
    joining forever would hang the suite instead.
    """
    for task in tasks:
        if not isinstance(task, dict):
            continue
        stop_event = task.get("stop_event")
        if stop_event is not None:
            stop_event.set()
    for task in tasks:
        if not isinstance(task, dict):
            continue
        thread = task.get("thread")
        if isinstance(thread, threading.Thread) and thread.is_alive():
            thread.join(timeout=timeout)


def _reset_viewer_runtime_state(viewer_main_module=None) -> None:
    """Clear viewer module state that must not cross test boundaries.

    The viewer keeps process-global caches for strategies, live accounts,
    backtest/portfolio metadata, data views and task hydration. Several of
    those caches are not keyed by the monkeypatched ``DATA_DIR`` /
    ``STRATEGIES_DIR`` a test is using, so a payload built against one
    fixture's tmp tree can otherwise be served to the next test for the
    cache TTL (this is the #236 strategy-list leak).
    """
    module = viewer_main_module or sys.modules.get("viewer.main")
    # The caches, locks and rebound scalars moved to viewer.state;
    # viewer.main no longer carries them, so reads and writes target the
    # state module directly.
    state_module = sys.modules.get("viewer.state")
    if state_module is None and module is not None:
        import viewer.state as state_module
    # ``viewer.core`` is the legacy module ``viewer.main`` wraps; a session
    # that imported only ``viewer.core`` still needs its OHLCV cache reset.
    legacy_module = (
        getattr(module, "legacy_viewer", None)
        if module is not None
        else None
    )
    if legacy_module is None:
        legacy_module = sys.modules.get("viewer.core")
    if module is None and legacy_module is None and state_module is None:
        return
    import viewer.http_helpers

    # Keyed on the module that holds the caches: a test can fill them without ever
    # importing ``viewer.main``.
    state_module = state_module or sys.modules.get("viewer.state")
    if state_module is not None:
        with _viewer_state_lock(state_module._STRATEGIES_CACHE_LOCK, "_STRATEGIES_CACHE_LOCK"):
            state_module._STRATEGIES_CACHE["payload"] = []
            state_module._STRATEGIES_CACHE["expires_at"] = 0.0
        with _viewer_state_lock(
            state_module._LIVE_ACCOUNTS_CACHE_LOCK, "_LIVE_ACCOUNTS_CACHE_LOCK"
        ):
            state_module._LIVE_ACCOUNTS_CACHE["expires_at"] = 0.0
            state_module._LIVE_ACCOUNTS_CACHE["payload"] = []
            state_module._LIVE_ACCOUNTS_CACHE["provider_marker"] = None
        with _viewer_state_lock(
            state_module._BACKTEST_META_CACHE_LOCK, "_BACKTEST_META_CACHE_LOCK"
        ):
            state_module._BACKTEST_META_CACHE.clear()
            state_module._BACKTEST_META_CACHE_SOURCE_MTIME_NS = 0
        with _viewer_state_lock(
            state_module._BACKTEST_EQUITY_PREVIEW_CACHE_LOCK,
            "_BACKTEST_EQUITY_PREVIEW_CACHE_LOCK",
        ):
            state_module._BACKTEST_EQUITY_PREVIEW_CACHE.clear()
            state_module._BACKTEST_EQUITY_PREVIEW_SOURCES.clear()
        with _viewer_state_lock(
            state_module._PORTFOLIO_META_CACHE_LOCK, "_PORTFOLIO_META_CACHE_LOCK"
        ):
            state_module._PORTFOLIO_META_CACHE.clear()
            state_module._PORTFOLIO_META_CACHE_WARMED = False
        with _viewer_state_lock(
            state_module._TASK_CACHE_HYDRATION_LOCK, "_TASK_CACHE_HYDRATION_LOCK"
        ):
            state_module._TASK_CACHE_HYDRATED = False
        with _viewer_state_lock(state_module._DATA_VIEWS_CACHE_LOCK, "_DATA_VIEWS_CACHE_LOCK"):
            viewer.http_helpers._invalidate_data_views_cache()
            state_module._DATA_VIEWS_PREWARM_DONE = False
        with _viewer_state_lock(
            state_module._COALESCED_CLEANUP_STATE_LOCK, "_COALESCED_CLEANUP_STATE_LOCK"
        ):
            state_module._COALESCED_CLEANUP_PENDING.clear()
            state_module._COALESCED_CLEANUP_ORDER.clear()
            state_module._COALESCED_CLEANUP_ATTEMPTS.clear()
            state_module._COALESCED_CLEANUP_EXHAUSTED.clear()
    if legacy_module is not None:
        # DATA_TASKS lives in viewer.core (viewer.main re-exports it), so it
        # is cleared here to cover sessions that never import viewer.main.
        with _viewer_state_lock(legacy_module.DATA_TASKS_LOCK, "DATA_TASKS_LOCK"):
            leftover_tasks = list(legacy_module.DATA_TASKS.values())
            legacy_module.DATA_TASKS.clear()
        _join_viewer_task_threads(leftover_tasks)
        with _viewer_state_lock(legacy_module._OHLCV_DF_CACHE_LOCK, "_OHLCV_DF_CACHE_LOCK"):
            legacy_module._OHLCV_DF_CACHE.clear()
    from data_tools import cache_manager

    cache_manager.invalidate_cache()


@pytest.fixture(autouse=True)
def _viewer_runtime_state_reset():
    """Keep viewer caches/task state isolated between tests."""
    _reset_viewer_runtime_state()
    yield
    _reset_viewer_runtime_state()


@pytest.fixture(scope="session")
def viewer_app():
    """The shared viewer FastAPI app, with caches reset before first use."""
    import viewer.main as viewer_main_module

    _reset_viewer_runtime_state(viewer_main_module)
    return viewer_main_module.app


@lru_cache(maxsize=None)
def _playwright_browser_launchable(browser_name: str) -> tuple[bool, str]:
    from playwright.sync_api import sync_playwright

    try:
        with sync_playwright() as playwright:
            browser_type = getattr(playwright, browser_name, None)
            if browser_type is None:
                return False, f"Unsupported Playwright browser: {browser_name}"
            browser = browser_type.launch(headless=True)
            browser.close()
            return True, ""
    except Exception as exc:  # plugin raises PlaywrightError, but keep message-based skip gating.
        return False, str(exc)


#: Every dir constant the viewer fixtures know how to redirect. The
#: per-module patch table below must cover exactly the live subset -
#: ``tests/test_live_patch_guard.py`` asserts that reconciliation.
VIEWER_DIR_NAMES = (
    "DATA_DIR",
    "BACKTESTS_DIR",
    "LOG_DIR",
    "LOGS_DIR",
    "TASK_LOGS_DIR",
    "OPTIMIZATIONS_DIR",
    "PORTFOLIOS_DIR",
)


def viewer_dir_patch_specs() -> tuple[tuple[ModuleType, tuple[str, ...]], ...]:
    """``(module, names)`` pairs the viewer dir fixtures patch.

    Dir constants are bound per-module after the S07 router split: shared
    ones live in ``viewer.http_helpers`` (read via ``_vh.<name>``), the
    optimizations router keeps its own ``OPTIMIZATIONS_DIR`` alias, and the
    legacy copies stay on ``viewer.core``. Patch exactly the names each
    module binds — a missing attribute must fail loudly, not be skipped.
    ``viewer.core`` gets no ``LOG_DIR`` patch: core reads it only at import
    to compute ``LOGS_DIR`` (``LOGS_DIR = LOG_DIR``), so ``LOGS_DIR`` is the
    live patch there.
    """
    import viewer.core as legacy_module
    import viewer.http_helpers
    import viewer.routers.optimizations

    return (
        (
            viewer.http_helpers,
            ("DATA_DIR", "BACKTESTS_DIR", "LOG_DIR", "TASK_LOGS_DIR", "PORTFOLIOS_DIR"),
        ),
        (viewer.routers.optimizations, ("OPTIMIZATIONS_DIR",)),
        (legacy_module, tuple(name for name in VIEWER_DIR_NAMES if name != "LOG_DIR")),
    )


def patch_viewer_dir_constants(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Patch every viewer dir constant on the module that binds it."""
    dir_values = {
        "DATA_DIR": tmp_path,
        "BACKTESTS_DIR": tmp_path / "backtests",
        "LOG_DIR": tmp_path / "logs",
        "LOGS_DIR": tmp_path / "logs",
        "TASK_LOGS_DIR": tmp_path / "logs" / "tasks",
        "OPTIMIZATIONS_DIR": tmp_path / "optimizations",
        "PORTFOLIOS_DIR": tmp_path / "portfolios",
    }
    for module, names in viewer_dir_patch_specs():
        for name in names:
            monkeypatch.setattr(module, name, dir_values[name])


#: The real thread class, for the test that runs a harmless command through a data task.
REAL_THREAD = threading.Thread


def refuse_real_data_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make a viewer data task a test did not replace fail the request that starts it.

    ``viewer.core._start_data_task`` runs its command on a daemon thread, so a test that
    forgets its thread double launches a real downloader that reaches the network and
    outlives the test. The refusal is raised in ``start()``, on the requesting thread, where
    the test sees it. A test that installs its own ``Thread`` replaces this one; one that
    wants the task to run a command of its own installs ``REAL_THREAD``.
    """

    class _NoDataTaskThread(REAL_THREAD):  # type: ignore[misc,valid-type]
        def __init__(self, *args: object, **kwargs: object) -> None:
            # Not ``super()``: ``Timer`` and ``_DummyThread`` call ``Thread.__init__`` on
            # objects that are no instance of this class.
            REAL_THREAD.__init__(self, *args, **kwargs)  # type: ignore[arg-type]
            target = kwargs.get("target") or (args[1] if len(args) > 1 else None)
            self._data_task = getattr(target, "__qualname__", "").startswith("_start_data_task.")

        def start(self) -> None:
            if self._data_task:
                raise AssertionError(
                    "the test would start a real viewer data task; replace "
                    "viewer.core.threading.Thread with a double"
                )
            super().start()

    monkeypatch.setattr(threading, "Thread", _NoDataTaskThread)


@pytest.fixture
def viewer_client(monkeypatch, tmp_path, viewer_app):
    """Shared viewer TestClient with DATA_DIR-scoped storage paths."""
    from fastapi.testclient import TestClient as _TestClient

    import shared.backtest_store
    import viewer.http_helpers
    import viewer.main as viewer_app_module

    patch_viewer_dir_constants(monkeypatch, tmp_path)

    monkeypatch.setattr(viewer.http_helpers, "load_backtest_result", lambda _backtest_id: None)
    monkeypatch.setattr(shared.backtest_store, "save_result_to_sqlite", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        viewer_app_module,
        "migrate_json_to_sqlite",
        lambda: {"migrated": 0, "failed": 0, "total": 0},
    )
    _reset_viewer_runtime_state(viewer_app_module)
    refuse_real_data_tasks(monkeypatch)
    return _TestClient(viewer_app)


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    global _CURRENT_TEST_NODEID
    _CURRENT_TEST_NODEID = item.nodeid
    # G28: start the patch guard's per-test collection before fixtures run.
    from tests.live_patch_guard import session_guard

    session_guard().begin_test()
    if item.get_closest_marker("e2e") is None:
        return

    launchable, error_message = _playwright_browser_launchable(_requested_browser_name(item))
    if launchable:
        return
    if _is_missing_browser_error(error_message):
        pytest.skip(
            "Playwright browser binaries not installed. "
            "Run: python -m playwright install firefox"
        )


#: The ``Popen`` children a test started that share this session's sandbox, so they own no
#: lifetime of their own: the session directory is removed when the pytest process exits, and a
#: child still writing through it would lose its data. Recorded per test, checked at teardown.
_SHARED_CHILDREN: list[object] = []


@pytest.fixture(autouse=True)
def _track_shared_sandbox_children():
    """Fail the test that leaves a sandbox-sharing child running.

    ``subprocess.run`` builds on ``Popen``, so wrapping the constructor records both shapes,
    and only the children whose environment carries the child marker - the ones that share
    the session directory the pytest process owns. A child still alive at teardown is killed
    and reported: left running it would write into a directory its parent is about to remove.

    Its own ``MonkeyPatch.context()`` rather than the ``monkeypatch`` fixture, and for the
    same reason as the fixtures above: an autouse fixture that requested it would
    instantiate the shared patch before every test's other fixtures and delay its undo
    until after them, which breaks fixtures that assert state restored by their own
    ``monkeypatch`` use.
    """
    import subprocess

    real_popen = subprocess.Popen

    #: ``env``'s position in Popen's signature, for a call that passes it positionally - the
    #: static scan makes ``env=`` the keyword form at every call site, so this is belt and
    #: braces rather than a shape the suite produces.
    _POPEN_ENV_POSITION = 10

    class _RecordingPopen(real_popen):  # type: ignore[misc,valid-type]
        """The real ``Popen`` that remembers the children that share the sandbox.

        A subclass rather than a wrapper: ``subprocess.run`` drives the returned object
        through the context-manager protocol, which a proxying wrapper would have to
        re-implement to be indistinguishable - and a wrapper that is not invisible breaks
        the very call it records.
        """

        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[call-arg]
            env = kwargs.get("env")
            if env is None and len(args) > _POPEN_ENV_POSITION:
                env = args[_POPEN_ENV_POSITION]
            getter = getattr(env, "get", None)
            if callable(getter) and getter(CHILD_SANDBOX_ENV_VAR) == CHILD_SANDBOX_FLAG_VALUE:
                _SHARED_CHILDREN.append(self)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(subprocess, "Popen", _RecordingPopen)
        yield
        # The recording is undone before the check runs, so a test that replaced Popen with
        # its own fake is not holding a wrapper the check would then trip over.
        patch.undo()
    finish_shared_sandbox_children()


def finish_shared_sandbox_children() -> None:
    """Kill every recorded child still running and fail the test that left one.

    Every leftover is killed before the failure is raised, so a test that fails this way does
    not also poison the next test's teardown with the same child. Exposed for a test to call
    directly: the teardown above is where the contract is enforced, and this is the same
    enforcement, called by a test that pins it.
    """
    import subprocess

    leftover = [child for child in _SHARED_CHILDREN if child.poll() is None]
    for child in leftover:
        child.kill()
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - an unkillable child
            pass  # SIGKILL was already sent; a process that survives it is the kernel's problem
    _SHARED_CHILDREN.clear()
    if leftover:
        pids = ", ".join(str(child.pid) for child in leftover)
        pytest.fail(
            f"the test left sandbox-sharing child process(es) running (pid {pids}); the "
            "session directory they write through is removed when this process exits"
        )


@pytest.hookimpl(trylast=True)
def pytest_runtest_teardown(item: pytest.Item, nextitem: pytest.Item | None) -> None:
    """Clear the attributed node id once the test's fixtures have torn down.

    ``trylast`` keeps the id set while fixture finalizers run, so a network
    attempt inside a ``yield`` fixture's teardown still names its test. A
    violation recorded after this point belongs to no test - the signature of
    a background thread a test leaked.
    """
    global _CURRENT_TEST_NODEID
    _CURRENT_TEST_NODEID = None
    # G28: evaluate the test's recorded live_runner patches now that fixture
    # teardown has run (trylast puts this after the runner's teardown).
    from tests.live_patch_guard import session_guard

    guard = session_guard()
    records = guard.end_test()
    if records:
        guard.report(records)


@pytest.fixture(autouse=True)
def _restore_console_log_streams():
    """Undo console-stream routing a test triggered (e.g. through a CLI ``main()``).

    ``shared.logging.route_console_logs_to_stderr()`` rebinds the console handlers
    of every cached logger to the ``sys.stderr`` in effect at the call. Under pytest
    that is a per-test capture stream which is closed afterwards, so a later test
    whose CLI reroutes again flushes a closed file (``ValueError: I/O operation on
    closed file``). Restore the routing global and each console handler's stream
    without flushing.
    """
    from shared import logging as shared_logging

    stream_name = shared_logging._console_stream_name
    saved = [
        (handler, handler.stream)
        for logger in list(shared_logging._loggers.values())
        for handler in logger.handlers
        if getattr(handler, "_trading_console", False)
    ]
    yield
    import sys

    shared_logging._console_stream_name = stream_name
    restored = {id(handler) for handler, _ in saved}
    for handler, stream in saved:
        handler.stream = stream
    # Loggers created during the test may be bound to its (now closed) capture
    # stream; point them at the real process stream, which never closes.
    real_stream = getattr(sys, f"__{stream_name}__")
    for logger in list(shared_logging._loggers.values()):
        for handler in logger.handlers:
            if getattr(handler, "_trading_console", False) and id(handler) not in restored:
                handler.stream = real_stream


@pytest.fixture(autouse=True)
def _isolate_loss_breaker_state():
    """Give every test a clean ``live_loss_breaker_state``.

    The loss breaker (#301) latches on purpose: a daily latch holds until the
    UTC rollover and a drawdown latch until an operator reset, so one test's
    tripped breaker would refuse every later entry on the same account scope
    inside the worker's shared database. Tests that exercise the breaker set
    up and assert its state inside a single test, so clearing before each one
    is isolation, not a weakened assertion. Deletes through the same engine
    ``get_session`` uses; ``init_db`` runs first so the tables exist, and a
    cleanup failure fails the test rather than silently leaking breaker
    state into the next one.
    """
    from sqlalchemy import text

    import live_runner.loss_breaker as loss_breaker
    from shared.db import core as _db_core

    # init_db first: the deletes below must hit real tables, and a failure
    # here is an isolation failure worth surfacing, not swallowing.
    _db_core.init_db()
    with _db_core.get_engine().begin() as conn:
        conn.execute(text("DELETE FROM live_loss_breaker_state"))
        # ``ledger_reconciliation_*`` audit rows also latch breaker behaviour
        # (deployment P&L fails closed) and, unlike the state table, nothing
        # else clears them between tests.
        conn.execute(
            text(
                "DELETE FROM live_control_audit "
                "WHERE action IN "
                "('ledger_reconciliation_required', 'ledger_reconciliation_resolved')"
            )
        )
    # Process-local breaker caches must not leak between tests either: a
    # latched unmeasurable-P&L alert or a cached pip value would silently
    # change a later test's behaviour.
    loss_breaker._PNL_UNMEASURABLE_ALERTED.clear()
    loss_breaker._PIP_VALUE_CACHE.clear()
    loss_breaker._PNL_UNMEASURABLE_PAGE_GAP.clear()
    yield


@pytest.fixture(autouse=True)
def _isolate_loss_breaker_accounts_env():
    """Keep the loss breaker's ``.accounts.env`` at the session sandbox path.

    The path itself is redirected for the whole session through
    ``ACCOUNTS_ENV_MODULES`` (``live_runner.loss_breaker._ACCOUNTS_ENV``), which
    resolves to a file that does not exist; this fixture only guarantees no test
    inherits a ``set_accounts_env_file`` override from an earlier one.

    ``refuse_entry_if_loss_breaker_tripped`` and the balance-poll observation
    resolve ``LOSS_BREAKER_*`` thresholds file-first through the repo's
    ``.accounts.env`` when no ``env_values`` mapping is passed. Without this
    isolation every daemon test that reaches ``prepare_order_with_risk`` would
    parse the live credentials file, and a ``LOSS_BREAKER_*`` typo there would
    fail unrelated tests - the same reason ``DATA_DIR`` is isolated above.
    Process-env ``LOSS_BREAKER_*`` variables still apply on top, matching
    production precedence.

    Uses its own ``MonkeyPatch`` rather than the ``monkeypatch`` fixture: an
    autouse fixture that requested it would instantiate it before every
    test's other fixtures and delay its undo until after them.
    """
    import live_runner.loss_breaker as loss_breaker

    with pytest.MonkeyPatch.context() as patch:
        # ``run_daemon`` may point the breaker at a configured accounts file;
        # tests must never inherit that override from an earlier test.
        patch.setattr(loss_breaker, "_ACCOUNTS_ENV_OVERRIDE", None)
        yield


@pytest.fixture(autouse=True)
def _isolate_daemon_runtime():
    """Give every test a fresh ``DaemonRuntime`` (G28).

    The daemon's mutable process state - the shutdown coordinators, the
    cTrader auth-block sets, the pending-cancel pass counts, the exit locks -
    lives on one ``DaemonRuntime`` installed process-wide. ``run_daemon``
    marks its coordinator requested on every exit path - that is the
    submission gate doing its job - and ``active_shutdown`` is restored to the
    process-wide ``shutdown`` afterwards. Without isolation a test that ran
    the daemon leaves the gate closed for every later test in the same process
    (and, under xdist, the same worker), so submissions that should reach the
    broker are refused with "daemon is shutting down" - and auth-block or
    pending-cancel state would leak between tests the same way.

    Uses its own ``MonkeyPatch`` rather than the ``monkeypatch`` fixture, for
    the same reason as ``_isolate_loss_breaker_accounts_env`` above.
    """
    import live_runner.runtime as runtime_module
    from live_runner.shutdown import ShutdownCoordinator

    fresh = runtime_module.DaemonRuntime(
        shutdown=ShutdownCoordinator(force_exit_fn=lambda code: pytest.fail("forced exit"))
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(runtime_module, "_RUNTIME", fresh)
        yield fresh
