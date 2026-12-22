"""Regression tests for scripts/ci/check_mt5_reference_drift.py (#730).

The check walks every ``strategies/*/mt5/`` that has a sibling ``reference/``
dir and fails when a tracked source's sha256 is not in
``reference/source_hashes.json``. All cases run against a scratch directory,
never the committed strategies.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

from tests.conftest import sandboxed_env

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "check_mt5_reference_drift.py"


def _make_strategy(root: Path, slug: str, mq5_bytes: bytes) -> Path:
    """Create ``strategies/<slug>/mt5/<slug>.mq5`` and return the mt5 dir."""
    mt5_dir = root / "strategies" / slug / "mt5"
    mt5_dir.mkdir(parents=True)
    (mt5_dir / f"{slug}.mq5").write_bytes(mq5_bytes)
    return mt5_dir


def _write_manifest(reference_dir: Path, sources: dict) -> None:
    reference_dir.mkdir(parents=True)
    manifest = {"strategy": reference_dir.parent.name, "sources": sources}
    (reference_dir / "source_hashes.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8"
    )


def _run(root: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root)],
        env=sandboxed_env(),
        capture_output=True,
        text=True,
    )


def _hash(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def test_matching_hash_passes(tmp_path: Path) -> None:
    mq5 = b"// probe EA\ninput int Period = 14;\n"
    _make_strategy(tmp_path, "alpha", mq5)
    reference_dir = tmp_path / "strategies" / "alpha" / "reference"
    _write_manifest(
        reference_dir,
        {"mt5/alpha.mq5": {"sha256": _hash(mq5), "note": "probe"}},
    )
    result = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "no drift" in result.stdout


def test_mismatching_hash_fails_names_both_hashes(tmp_path: Path) -> None:
    mq5 = b"// probe EA\ninput int Period = 14;\n"
    _make_strategy(tmp_path, "alpha", mq5)
    reference_dir = tmp_path / "strategies" / "alpha" / "reference"
    _write_manifest(
        reference_dir,
        {"mt5/alpha.mq5": {"sha256": "0000" * 16, "note": "stale"}},
    )
    result = _run(tmp_path)
    assert result.returncode == 1, result.stderr
    text = result.stdout + result.stderr
    assert "strategies/alpha" in text
    assert "mt5/alpha.mq5 changed since its hash was recorded" in text
    assert "0000" * 16 in text  # recorded
    assert _hash(mq5) in text  # current


def test_changed_include_file_fails(tmp_path: Path) -> None:
    """An EA's own ``.mqh`` changes its behaviour like the ``.mq5`` does."""
    mq5 = b"// probe EA\n"
    mt5_dir = _make_strategy(tmp_path, "alpha", mq5)
    (mt5_dir / "common.mqh").write_bytes(b"// changed\n")
    _write_manifest(
        tmp_path / "strategies" / "alpha" / "reference",
        {
            "mt5/alpha.mq5": {"sha256": _hash(mq5)},
            "mt5/common.mqh": {"sha256": _hash(b"// original\n")},
        },
    )
    result = _run(tmp_path)
    assert result.returncode == 1, result.stderr
    assert "mt5/common.mqh changed since its hash was recorded" in result.stderr
    assert "mt5/alpha.mq5 changed" not in result.stderr


def test_missing_manifest_fails(tmp_path: Path) -> None:
    mq5 = b"// probe EA\n"
    _make_strategy(tmp_path, "alpha", mq5)
    # reference/ dir exists but no source_hashes.json
    (tmp_path / "strategies" / "alpha" / "reference").mkdir(parents=True)
    result = _run(tmp_path)
    assert result.returncode == 1, result.stderr
    text = result.stdout + result.stderr
    assert "source_hashes.json is missing" in text


def test_unreferenced_mq5_fails(tmp_path: Path) -> None:
    mq5 = b"// probe EA\n"
    _make_strategy(tmp_path, "alpha", mq5)
    reference_dir = tmp_path / "strategies" / "alpha" / "reference"
    # manifest tracks a different source that does not exist
    _write_manifest(
        reference_dir,
        {"mt5/other.mq5": {"sha256": _hash(b"// other\n"), "note": "stale"}},
    )
    result = _run(tmp_path)
    assert result.returncode == 1, result.stderr
    text = result.stdout + result.stderr
    assert "- strategies/alpha/mt5/alpha.mq5 is not referenced by" in text
    assert "no entry for mt5/alpha.mq5" in text


def test_a_recorded_source_that_is_gone_fails(tmp_path: Path) -> None:
    """Dropping an include changes the EA although no remaining file changed."""
    mq5 = b"// probe EA\n"
    mt5_dir = _make_strategy(tmp_path, "alpha", mq5)
    _write_manifest(
        tmp_path / "strategies" / "alpha" / "reference",
        {
            "mt5/alpha.mq5": {"sha256": _hash(mq5)},
            "mt5/common.mqh": {"sha256": _hash(b"// include\n")},
        },
    )
    result = _run(tmp_path)
    assert result.returncode == 1, result.stdout
    assert "mt5/common.mqh is gone" in result.stderr
    assert "mt5/alpha.mq5 is gone" not in result.stderr

    (mt5_dir / "alpha.mq5").unlink()
    result = _run(tmp_path)
    assert result.returncode == 1, result.stdout
    assert "mt5/alpha.mq5 is gone" in result.stderr

    # git keeps no empty directory: deleting or renaming ``mt5/`` looks like this.
    mt5_dir.rmdir()
    result = _run(tmp_path)
    assert result.returncode == 1, result.stdout
    assert "mt5/alpha.mq5 is gone" in result.stderr


def test_the_failure_says_what_to_do_without_an_mt5_report(tmp_path: Path) -> None:
    """A port whose only reference comes from Python has nothing to regenerate in MT5."""
    _make_strategy(tmp_path, "alpha", b"// changed\n")
    _write_manifest(
        tmp_path / "strategies" / "alpha" / "reference",
        {"mt5/alpha.mq5": {"sha256": _hash(b"// original\n")}},
    )
    result = _run(tmp_path)
    assert result.returncode == 1, result.stdout
    assert "Without an MT5 report, check parity with the EA again" in result.stderr


def test_windows_line_endings_are_no_change(tmp_path: Path) -> None:
    """Git on Windows can check the same commit out with CRLF."""
    _make_strategy(tmp_path, "alpha", b"// probe EA\r\ninput int Period = 14;\r\n")
    _write_manifest(
        tmp_path / "strategies" / "alpha" / "reference",
        {"mt5/alpha.mq5": {"sha256": _hash(b"// probe EA\ninput int Period = 14;\n")}},
    )
    result = _run(tmp_path)
    assert result.returncode == 0, result.stderr


def test_strategy_without_reference_is_skipped(tmp_path: Path) -> None:
    """strategies/<slug>/mt5/ with no sibling reference/ is not checked."""
    _make_strategy(tmp_path, "alpha", b"// probe EA\n")
    result = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "no drift" in result.stdout


def test_root_without_strategies_fails(tmp_path: Path) -> None:
    result = _run(tmp_path)
    assert result.returncode == 1
    assert "nothing was checked" in result.stderr


def test_default_root_is_the_repository_of_the_script(tmp_path: Path) -> None:
    """CI calls the script without ``--root``."""
    script = tmp_path / "scripts" / "ci" / SCRIPT.name
    script.parent.mkdir(parents=True)
    shutil.copy(SCRIPT, script)
    _make_strategy(tmp_path, "alpha", b"// probe EA\n")
    _write_manifest(
        tmp_path / "strategies" / "alpha" / "reference",
        {"mt5/alpha.mq5": {"sha256": "0" * 64}},
    )
    result = subprocess.run(
        [sys.executable, str(script)],
        env=sandboxed_env(),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1, result.stdout
    assert "mt5/alpha.mq5 changed" in result.stderr
