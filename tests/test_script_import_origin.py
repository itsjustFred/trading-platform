"""Every script in `scripts/` must import `shared` from the checkout it lives in.

Running a script puts `scripts/` on `sys.path[0]`, **not the repo root**, so `import shared` does
not find the checkout the file lives in. It falls through to the installed package, which the
editable install points at a *different* tree. Measured on 2026-10-04: the two were genuinely
different revisions, and the installed one carried a **shorter migration set** - through it,
`init_db()` did not add `services.last_attempt_at` and did not create `live_control_audit`. So the
documented invocation of a script whose entire job is to migrate data applied *an older schema than
the code believes* and then reported success.

So each script refuses instead, naming both paths. Refused rather than silently corrected: quietly
importing a different tree than the one you are editing *is* the hazard, not the fix. The correct
invocation is ``python -m scripts.<name>`` from the repo root, which puts the repo root on the path.

The roster check below is the load-bearing one. The behavioural cases can only exercise a script
someone remembers to name, so a script added tomorrow without the guard would pass all of them.

The installed tree is resolved at run time, not hardcoded: it differs per machine, and a literal
would keep passing after the venv changed. When the two trees are the same - a fresh venv installed
from this checkout - there is nothing to refuse, so the behavioural cases skip instead of pretending
to prove something.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from tests.conftest import sandboxed_env

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
GUARD_START = "# --- import-origin guard ---"
GUARD_END = "# --- end import-origin guard ---"


def _guarded_script_names() -> list[str]:
    return sorted(p.stem for p in _scripts_importing_shared())


def _run_guarded_script(
    *args: str, direct: bool, env_extra: dict[str, str] | None = None, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    """Run one guarded script either directly (`python scripts/x.py`) or as a module.

    `direct` is the whole variable under test: a direct run has `scripts/` on `sys.path[0]` and
    must be refused; a module run has the repo root and must proceed.
    """
    name = "recalculate_backtest_stats"
    argv = (
        [sys.executable, str(SCRIPTS_DIR / f"{name}.py"), *args]
        if direct
        else [sys.executable, "-m", f"scripts.{name}", *args]
    )
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        cwd=str(cwd or REPO_ROOT),
        env=sandboxed_env(**(env_extra or {})),
        timeout=600,
    )


def _divergent_site(tmp_path: Path) -> Path:
    """A directory that answers `import shared` with a *copy* of this checkout's tree.

    Prepended to `PYTHONPATH`, it makes the divergence real on a machine where the editable
    install points at the checkout itself - which is the case the behavioural tests otherwise
    have to skip. The copy is what makes the guard's answer meaningful rather than incidental:
    the guard compares resolved paths, so a second copy at a different path must be refused.
    """
    site = tmp_path / "divergent_site"
    site.mkdir()
    copy = site / "shared"
    copy.mkdir()
    for source in (REPO_ROOT / "shared").glob("*.py"):
        (copy / source.name).write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    # ``shared.db`` is a subpackage: a faithful copy needs its modules too, or
    # ``import shared.db.core`` fails inside the divergent tree for a reason
    # that has nothing to do with the origin guard.
    db_copy = copy / "db"
    db_copy.mkdir()
    for source in (REPO_ROOT / "shared" / "db").glob("*.py"):
        (db_copy / source.name).write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    (site / "shared" / "__init__.py").write_text(
        '"""A different tree that still answers `import shared`."""\n', encoding="utf-8"
    )
    return site



def _probe_env(data_dir: Path) -> dict[str, str]:
    """The sandboxed environment, pointed at ``data_dir``.

    ``sandboxed_env()`` drops ``BASE_URL`` and ``PERMA_ALLOW_LIVE_VIEWER_WRITES``
    rather than blanking them (an empty value is still a value the viewer client
    may act on), along with everything else the suite's allowlist excludes.
    """
    return sandboxed_env(
        DATA_DIR=str(data_dir),
        TRADING_DATA_DIR=str(data_dir),
        LOG_DIR=str(data_dir / "logs"),
    )


def _installed_shared_tree() -> Path | None:
    """Where `import shared` resolves when the repo root is *not* on `sys.path`.

    Run from a directory that is neither the repo root nor `scripts/`, which is exactly the
    situation a directly-invoked script is in.
    """
    with tempfile.TemporaryDirectory() as neutral:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import pathlib, shared; "
                "print(pathlib.Path(next(iter(shared.__path__))).resolve())",
            ],
            capture_output=True,
            text=True,
            cwd=neutral,
            env=_probe_env(Path(neutral)),
            timeout=120,
        )
    if result.returncode != 0:
        return None
    return Path(result.stdout.strip())


INSTALLED_TREE = _installed_shared_tree()
DIVERGENT_TREE = INSTALLED_TREE is not None and INSTALLED_TREE != REPO_ROOT / "shared"

needs_divergent_tree = pytest.mark.skipif(
    not DIVERGENT_TREE,
    reason=(
        "the installed `shared` resolves to this checkout, so there is no wrong tree to refuse"
        + ("" if INSTALLED_TREE is None else f" (resolved: {INSTALLED_TREE})")
    ),
)


def _scripts_importing_shared() -> list[Path]:
    return sorted(
        p for p in SCRIPTS_DIR.glob("*.py")
        if re.search(r"^(?:from|import) shared\b", p.read_text(encoding="utf-8"), re.M)
    )


def _run(argv: list[str], data_dir: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        env=_probe_env(data_dir),
        timeout=600,
    )


def test_every_script_importing_shared_carries_the_guard() -> None:
    """The roster check, and the one that matters over months rather than seconds.

    The behavioural cases can only exercise a script someone remembers to name. A new script that
    imports `shared` and forgets the guard would pass every one of them, and would then quietly
    apply the installed tree's migration set. So each script is checked for the guard, and for it
    being positioned **before** the first `shared` import - a guard below the import it is meant
    to verify has already lost.
    """
    scripts = _scripts_importing_shared()
    assert scripts, (
        "no script imports `shared` any more, so this file is testing nothing. If the scripts "
        "moved, the import-origin problem moved with them and this file should say where."
    )
    missing, misplaced = [], []
    for script in scripts:
        text = script.read_text(encoding="utf-8")
        if GUARD_START not in text:
            missing.append(script.name)
            continue
        # Search for the first `shared` import **outside the guard block**. The guard itself
        # contains `import shared as _shared_package`, so searching the whole file matches the
        # guard's own line and the check is satisfied by the very thing it is meant to test.
        # That made it self-satisfying, and a guard moved below the imports survived - found by
        # mutation, not by reading.
        # If the guard sits below every `shared` import, nothing matches in what follows it. That is
        # the whole test, and it is why searching only *after* the guard is the correct direction:
        # anything found there is, by construction, imported after the guard has already run.
        _, after_guard = text.split(GUARD_START, 1)[1].split(GUARD_END, 1)
        if not re.search(r"^(?:from|import) shared\b", after_guard, re.M):
            misplaced.append(f"{script.name} (no `shared` import after the guard)")
    assert not missing, (
        "these scripts import `shared` with no import-origin guard, so run directly they will "
        f"silently use the installed package instead of this checkout: {missing}"
    )
    assert not misplaced, (
        f"the guard sits below the first `shared` import, so it runs too late: {misplaced}"
    )


def test_the_guard_compares_against_the_scripts_own_checkout() -> None:
    """Not a hardcoded path.

    A guard comparing against a literal would keep passing after the repo moved, which is the same
    failure as the wiring test that located its guard by bare substring: it stops tracking the thing
    it is protecting.

    The derivation used to sit inline in every script; it now lives once in
    ``scripts/import_origin.py`` - the guarantee is unchanged, only its address - so this asserts
    against the module that carries it. The scripts still hold the marker and the call.
    """
    helper = SCRIPTS_DIR / "import_origin.py"
    assert helper.is_file(), f"the shared guard module is missing: {helper}"
    expected = 'Path(__file__).resolve().parent.parent / "shared"'
    assert expected in helper.read_text(encoding="utf-8"), (
        "the guard no longer derives the expected tree from its own location; a literal would "
        "keep passing after the repo moved"
    )
    for script in _scripts_importing_shared():
        text = script.read_text(encoding="utf-8")
        block = text[text.index(GUARD_START):text.index(GUARD_END)]
        assert "import import_origin" in block, (
            f"{script.name}: the guard block no longer reaches the shared guard module, so it has "
            "been reduced to a marker with nothing behind it"
        )


def _tree_digests(root: Path) -> dict[str, str]:
    """sha256 of every ``*.py`` under ``root``, keyed by path relative to it."""
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*.py"))
    }


@needs_divergent_tree
def test_the_two_trees_really_do_differ() -> None:
    """Otherwise the guard is guarding nothing.

    If the two checkouts are ever brought into line, the behavioural refusal below will start
    failing for the wrong reason - refusing something that is no longer wrong. Better to say so
    loudly than to keep asserting a difference that has been fixed.
    """
    assert INSTALLED_TREE is not None
    repo_digests = _tree_digests(REPO_ROOT / "shared")
    installed_digests = _tree_digests(INSTALLED_TREE)
    if repo_digests != installed_digests:
        return  # any difference - file set or contents - proves the trees differ
    pytest.skip(
        "the checkout and the installed package now hold identical shared/ trees "
        f"({len(repo_digests)} files). The guard is still correct, but it is no "
        "longer preventing a difference - worth knowing before treating a refusal "
        "as a live problem."
    )


@needs_divergent_tree
def test_running_a_script_directly_is_refused(tmp_path: Path) -> None:
    """The behaviour, end to end, with the real exit code.

    Run directly - `python scripts/x.py` - which is how these scripts used to be documented. The
    refusal must be a real non-zero exit, not a warning: a script that carries on after warning is
    exactly the hazard.
    """
    assert INSTALLED_TREE is not None
    result = _run([sys.executable, "scripts/recalculate_backtest_stats.py", "--dry-run"], tmp_path)
    assert result.returncode != 0, (
        f"running the script directly was allowed to proceed (rc={result.returncode}); it would "
        "apply the installed tree's migration set\n" + result.stdout + result.stderr
    )
    assert "refusing to run" in result.stderr, result.stderr
    # Both paths must be named, so the reader can tell which tree they got without guessing.
    assert str(REPO_ROOT / "shared") in result.stderr, result.stderr
    assert str(INSTALLED_TREE) in result.stderr, result.stderr
    # And it must not have pretended to do the work.
    assert "updated=" not in result.stdout, result.stdout


@needs_divergent_tree
def test_the_refusal_covers_more_than_the_one_script(tmp_path: Path) -> None:
    """A second script, to show the guard is the mechanism and not a one-file special case.

    The static roster check cannot see whether the block is reachable; this can.
    """
    result = _run([sys.executable, "scripts/backtest_to_validation_ref.py", "--help"], tmp_path)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "refusing to run" in result.stderr, result.stderr


def test_the_documented_invocation_still_works(tmp_path: Path) -> None:
    """The control: the fix must not make the scripts unrunnable.

    `python -m scripts.<name>` from the repo root puts the repo root on `sys.path`, so it resolves
    the intended tree and must proceed. A guard that only ever refuses is not a fix.
    """
    # Initialise the probe database first, with a real (non-dry) run. A dry run against an empty
    # data directory legitimately exits 2, because `init_db` builds the schema - that is the
    # separate dry-run check doing its job, and conflating the two would have had this control
    # assert the wrong thing.
    init = _run(
        [sys.executable, "-m", "scripts.recalculate_backtest_stats", "--skip-json"], tmp_path
    )
    assert init.returncode == 0, init.stdout + init.stderr

    result = _run(
        [sys.executable, "-m", "scripts.recalculate_backtest_stats", "--dry-run"], tmp_path
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "refusing to run" not in result.stderr, result.stderr
    assert "Dry run: yes" in result.stdout, result.stdout


def test_a_direct_run_is_refused_even_when_the_installed_tree_is_this_checkout(
    tmp_path: Path,
) -> None:
    """The refusal, forced on a machine where the two trees otherwise coincide.

    Every `needs_divergent_tree` case skips here, because this venv's editable install points at the
    checkout. That means the *behaviour* - the exit code, the two named trees, the call to the
    shared guard module - went unexercised on exactly the machine the PR was written on, and the
    extraction of the guard into `scripts/import_origin.py` could have broken it while the suite
    stayed green. `PYTHONPATH` supplies a second `shared` tree so the divergence is real and the
    refusal is observable regardless of how the environment happens to be installed.
    """
    site = _divergent_site(tmp_path)
    env_extra = {"PYTHONPATH": os.pathsep.join([str(site), os.environ.get("PYTHONPATH", "")])}

    refused = _run_guarded_script("--dry-run", direct=True, env_extra=env_extra, cwd=tmp_path)
    assert refused.returncode != 0, (
        "running the script directly was allowed to proceed while a foreign `shared` was on the "
        "path; it would apply that tree's migration set\n" + refused.stdout + refused.stderr
    )
    assert "refusing to run" in refused.stderr, refused.stderr
    assert str(REPO_ROOT / "shared") in refused.stderr, refused.stderr
    assert str(site / "shared") in refused.stderr, refused.stderr
    # And it must not have pretended to do the work.
    assert "updated=" not in refused.stdout, refused.stdout

    # The control: the same environment, run the documented way *from the repo root*, must proceed.
    # From the repo root `sys.path[0]` is the repo root, so `shared` resolves here even with the
    # foreign tree on `PYTHONPATH`. A guard that refuses whatever the invocation is not a fix.
    module = _run_guarded_script("--help", direct=False, env_extra=env_extra, cwd=REPO_ROOT)
    assert module.returncode == 0, module.stdout + module.stderr
    assert "refusing to run" not in module.stderr, module.stderr


#: Runs every named script as ``python scripts/<name>.py --help`` would, each in its own
#: fork of one interpreter. Starting an interpreter per script spent nearly all of its time
#: importing the same third-party libraries again; here they are loaded once, before the
#: first fork. ``shared`` and the guard module must not be: every script has to resolve
#: those itself, so the runner refuses to start once one of them is loaded.
_ROSTER_RUNNER = """
import importlib, os, runpy, sys, traceback

scripts_dir, output_dir, *names = sys.argv[1:]
for library in ("aiohttp", "pandas", "pyarrow.parquet", "pydantic", "scipy.optimize",
                "sqlmodel", "yaml", "yfinance"):
    try:
        importlib.import_module(library)
    except ImportError:
        pass  # only a preload: a script that needs it reports it itself
early = sorted(m for m in sys.modules if m.split(".")[0] in {"shared", "scripts", "import_origin"})
if early:
    sys.exit(f"loaded before any script ran: {early}")
sys.path[0] = scripts_dir  # what a direct run puts there; `-c` left ''

for name in names:
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            log = os.open(os.path.join(output_dir, name + ".stderr"), os.O_CREAT | os.O_WRONLY)
            os.dup2(log, 2)
            path = os.path.join(scripts_dir, name + ".py")
            sys.argv = [path, "--help"]
            try:
                runpy.run_path(path, run_name="__main__")
                code = 0
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else int(exc.code is not None)
            except BaseException:
                traceback.print_exc()
            sys.stderr.flush()
        finally:
            os._exit(code)
    _, status = os.waitpid(pid, 0)
    with open(os.path.join(output_dir, name + ".rc"), "w", encoding="utf-8") as result:
        result.write(str(os.waitstatus_to_exitcode(status)))
"""


def test_every_guarded_script_reaches_the_shared_guard_module(tmp_path: Path) -> None:
    """The roster, executed rather than read: each script refuses a foreign `shared` itself.

    The static check above only sees that the marker and the call text are present. This runs all
    ten, so a script whose guard was pasted back incorrectly - a typo in the import, the call
    dropped, the wrong helper name - fails here instead of in production.
    """
    site = _divergent_site(tmp_path)
    names = _guarded_script_names()
    output_dir = tmp_path / "roster"
    output_dir.mkdir()
    # The divergent site goes first on the child's PYTHONPATH, ahead of the
    # sandbox's own entries: that is the tree the child must refuse, and it has
    # to win the resolution for the refusal to mean anything.
    runner = subprocess.run(
        [sys.executable, "-c", _ROSTER_RUNNER, str(SCRIPTS_DIR), str(output_dir), *names],
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
        env=sandboxed_env(PYTHONPATH=str(site)),
        timeout=120,  # below pytest's own limit, so a stuck fork fails here by name
    )
    assert runner.returncode == 0, runner.stdout + runner.stderr
    offenders = []
    for name in names:
        returncode = int((output_dir / f"{name}.rc").read_text(encoding="utf-8"))
        stderr = (output_dir / f"{name}.stderr").read_text(encoding="utf-8")
        if "refusing to run" not in stderr or returncode == 0:
            offenders.append(f"{name} (rc={returncode})")
    assert not offenders, (
        "these scripts import `shared` but did not refuse a foreign tree when run directly, so "
        f"their guard is not wired to scripts/import_origin.py: {offenders}"
    )
