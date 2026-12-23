"""Unit tests for the strategy data-gate in tests/strategies/conftest.py.

These cover the three silent-skip defects of Cleanup 17-B:

- M1: missing local data silently skips whole modules. A strict mode
      (``FAIL_ON_MISSING_DATA=1``) must be able to turn those skips into
      failures (Decision Record 2026-08-31: skip locally allowed, CI can
      opt into strict mode).
- M2: the coverage check unioned shard extents, so Jan-Mar + Dec shards
      satisfied an Apr-Nov request. Coverage is now verified by shard
      contiguity: sorted extents must chain without a hole across the
      requested window (so year-sharded datasets stay valid).
- M3: unreadable/corrupt parquet files were swallowed into "no coverage".
      Corruption must surface in the skip/failure reason.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import sandboxed_env


def _load_gate():
    spec = importlib.util.spec_from_file_location(
        "strategies_conftest_under_test",
        Path(__file__).resolve().parent / "strategies" / "conftest.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def gate(monkeypatch, tmp_path):
    # An exported TP_TEST_OHLCV_DIR (the local read-only opt-in) must not leak into
    # these tests: they build their own dataset under tmp_path. Tests of the opt-in
    # set it explicitly.
    monkeypatch.delenv("TP_TEST_OHLCV_DIR", raising=False)
    module = _load_gate()
    monkeypatch.setattr(module, "DATA_DIR", tmp_path)
    monkeypatch.setattr(module, "FAIL_ON_MISSING_DATA", False)
    return module


def _write_shard(
    data_root: Path,
    symbol: str = "US500",
    timeframe: str = "1h",
    start: str = "2025-01-01",
    end: str = "2025-01-02",
    *,
    segment: str = "",
    source: str = "test",
    corrupt: bool = False,
) -> Path:
    """One manifest-layout dataset file for ``symbol``/``timeframe``.

    ``segment`` writes an additional segment file of the same dataset (the
    store's shard mechanism); ``corrupt`` overwrites the parquet bytes after
    the manifest entry exists, so the gate must surface it as unreadable.
    """
    import pandas as pd

    from shared import ohlcv_store

    frame = pd.DataFrame(
        {
            "timestamp": pd.date_range(start, end, freq="1h", tz="UTC"),
            "open": 1.0,
            "high": 1.0,
            "low": 1.0,
            "close": 1.0,
            "volume": 1.0,
        }
    )
    path = ohlcv_store.write_frame(
        data_root, source, symbol, timeframe, frame,
        asset_class="equities", segment=segment,
    )
    if corrupt:
        path.write_bytes(b"not-a-parquet-file")
    return path


def test_strict_mode_fails_on_missing_dataset(gate, monkeypatch):
    monkeypatch.setattr(gate, "FAIL_ON_MISSING_DATA", True)

    with pytest.raises(pytest.fail.Exception) as excinfo:
        gate._require_ohlcv_coverage("US500", "1h", "2025-01-01", "2025-03-31")

    assert "missing OHLCV dataset" in str(excinfo.value)


def test_lenient_mode_skips_on_missing_dataset(gate):
    with pytest.raises(pytest.skip.Exception) as excinfo:
        gate._require_ohlcv_coverage("US500", "1h", "2025-01-01", "2025-03-31")

    assert "missing OHLCV dataset" in str(excinfo.value)


def test_lenient_mode_skips_on_insufficient_coverage(gate, tmp_path):
    _write_shard(tmp_path, "US500", "1h", "2025-01-01", "2025-02-15")

    with pytest.raises(pytest.skip.Exception) as excinfo:
        gate._require_ohlcv_coverage("US500", "1h", "2025-01-01", "2025-03-31")

    assert "insufficient OHLCV coverage" in str(excinfo.value)


def test_strict_mode_fails_on_insufficient_coverage(gate, monkeypatch, tmp_path):
    monkeypatch.setattr(gate, "FAIL_ON_MISSING_DATA", True)
    _write_shard(tmp_path, "US500", "1h", "2025-01-01", "2025-02-15")

    with pytest.raises(pytest.fail.Exception) as excinfo:
        gate._require_ohlcv_coverage("US500", "1h", "2025-01-01", "2025-03-31")

    assert "insufficient OHLCV coverage" in str(excinfo.value)


def test_coverage_check_does_not_union_shard_extents(gate, tmp_path):
    """M2: shards with a hole between them must not pass as 'covered'."""
    _write_shard(
        tmp_path, "US500", "1h", "2025-01-01", "2025-03-01", segment="shard-a"
    )
    _write_shard(
        tmp_path, "US500", "1h", "2025-12-01", "2025-12-31", segment="shard-b"
    )

    assert not gate._covers_requested_period(
        "US500", "1h", "2025-01-01", "2025-12-31"
    )


def test_contiguous_year_shards_cover_the_window(gate, tmp_path):
    """Year-sharded datasets are legitimate: sorted extents must chain."""
    _write_shard(
        tmp_path, "US500", "1h", "2024-01-01", "2025-01-01", segment="2024"
    )
    _write_shard(
        tmp_path, "US500", "1h", "2025-01-01", "2025-09-30", segment="2025"
    )

    gate._require_ohlcv_coverage("US500", "1h", "2024-01-01", "2025-06-30")


def test_gap_between_shards_is_reported_with_labels(gate, tmp_path):
    """A hole between shards is a coverage failure naming both shards."""
    _write_shard(
        tmp_path, "US500", "1h", "2025-01-01", "2025-03-01", segment="a"
    )
    _write_shard(
        tmp_path, "US500", "1h", "2025-09-01", "2025-12-31", segment="b"
    )

    with pytest.raises(pytest.skip.Exception) as excinfo:
        gate._require_ohlcv_coverage("US500", "1h", "2025-01-01", "2025-12-31")

    message = str(excinfo.value)
    assert "insufficient OHLCV coverage" in message
    assert "gap between" in message


def test_corrupt_parquet_is_surfaced_not_silently_ignored(gate, tmp_path):
    """M3: an unreadable file must be named in the reason, not dropped."""
    _write_shard(
        tmp_path, "US500", "1h", "2025-01-01", "2025-03-01",
        segment="broken", corrupt=True,
    )

    with pytest.raises(pytest.skip.Exception) as excinfo:
        gate._require_ohlcv_coverage("US500", "1h", "2025-01-01", "2025-03-31")

    message = str(excinfo.value)
    assert "unreadable" in message
    assert "broken" in message


def test_corrupt_parquet_fails_with_strict_mode(gate, monkeypatch, tmp_path):
    """A corrupt file next to a covering file is still a hard failure in strict mode."""
    _write_shard(
        tmp_path, "US500", "1h", "2025-01-01", "2025-03-01",
        segment="broken", corrupt=True,
    )
    _write_shard(
        tmp_path, "US500", "1h", "2025-01-01", "2025-03-31", segment="good"
    )

    monkeypatch.setattr(gate, "FAIL_ON_MISSING_DATA", True)
    with pytest.raises(pytest.fail.Exception) as excinfo:
        gate._require_ohlcv_coverage("US500", "1h", "2025-01-01", "2025-03-31")
    assert "unreadable" in str(excinfo.value)


def test_fully_covering_single_file_passes(gate, tmp_path):
    _write_shard(tmp_path, "US500", "1h", "2025-01-01", "2025-04-01")

    gate._require_ohlcv_coverage("US500", "1h", "2025-01-01", "2025-03-31")


def _config_without_terminalreporter() -> object:
    """A pytest.Config stand-in whose pluginmanager has no terminalreporter."""
    return type(
        "Config",
        (),
        {"pluginmanager": type("PM", (), {"get_plugin": lambda self, name: None})()},
    )()


def test_session_finish_summary_counts_data_skips(gate, tmp_path, capsys):
    """M1 visibility: the gate must report how many modules it skipped."""
    gate.record_data_skip("missing OHLCV dataset for US500/1h")
    gate.record_data_skip("missing OHLCV dataset for SPY/1d")

    gate.summarize_data_skips(config=_config_without_terminalreporter())

    output = capsys.readouterr().out
    assert "2" in output
    assert "missing OHLCV dataset" in output


def test_session_finish_summary_is_silent_without_skips(gate, capsys):
    gate.summarize_data_skips(config=_config_without_terminalreporter())

    assert capsys.readouterr().out == ""


def test_strict_mode_failures_are_not_counted_as_skips(gate, tmp_path, capsys):
    """A strict-mode gate failure must not be reported as a skip.

    The summary has to agree with the exit status: if it labelled a hard
    failure a "skip", an operator reading the CI log would triage a broken
    run as a data-limited one.
    """
    _write_shard(tmp_path, "US500", "1h", "2025-01-01", "2025-02-01")
    gate.FAIL_ON_MISSING_DATA = True

    with pytest.raises(gate.pytest.fail.Exception if hasattr(gate, "pytest") else Exception):
        gate._require_ohlcv_coverage("US500", "1h", "2025-01-01", "2025-12-31")

    assert gate._DATA_SKIP_REASONS == []
    assert len(gate._DATA_GATE_FAILURES) == 1
    assert "insufficient OHLCV coverage" in gate._DATA_GATE_FAILURES[0]

    gate.summarize_data_skips(config=_config_without_terminalreporter())

    output = capsys.readouterr().out
    assert "FAILED by the data gate" in output
    assert "skipped on missing" not in output


def test_ohlcv_root_defaults_to_the_suite_data_dir(gate, monkeypatch, tmp_path):
    monkeypatch.delenv("TP_TEST_OHLCV_DIR", raising=False)

    assert gate._ohlcv_root() == tmp_path / "ohlcv"


def test_ohlcv_opt_in_reads_a_local_dataset_outside_the_suite_data_dir(gate, monkeypatch, tmp_path):
    """The suite's DATA_DIR is a throwaway dir, so a developer's real datasets are invisible unless
    they name them explicitly with TP_TEST_OHLCV_DIR (read-only; the data-dir guard never sees
    it)."""
    local_datasets = tmp_path / "local-datasets"
    _write_shard(local_datasets, "EURUSD", "1h", "2024-01-01", "2024-01-02")
    monkeypatch.delenv("TP_TEST_OHLCV_DIR", raising=False)
    assert not gate._has_ohlcv_data("EURUSD", "1h")

    monkeypatch.setenv("TP_TEST_OHLCV_DIR", str(local_datasets))

    assert gate._ohlcv_root() == local_datasets
    assert gate._has_ohlcv_data("EURUSD", "1h")


def test_missing_dataset_message_names_the_opt_in(gate):
    with pytest.raises(pytest.skip.Exception) as excinfo:
        gate._require_ohlcv_coverage("US500", "1h", "2025-01-01", "2025-03-31")

    assert "TP_TEST_OHLCV_DIR" in str(excinfo.value)


def test_missing_dataset_message_names_the_requested_window(gate):
    """A skip must say which data window is missing, not just the symbol."""
    with pytest.raises(pytest.skip.Exception) as excinfo:
        gate._require_ohlcv_coverage("US500", "1h", "2025-04-01", "2025-06-30")

    message = str(excinfo.value)
    assert "US500/1h" in message
    assert "2025-04-01..2025-06-30" in message


def _pynecore_request(name: str = "test_pynecore_orb"):
    import types

    return types.SimpleNamespace(module=types.SimpleNamespace(__name__=name))


def test_pynecore_dependency_skip_fails_under_strict_mode(gate, monkeypatch):
    """The strict data job sets ``FAIL_ON_MISSING_DATA=1`` so no gated module
    can skip silently; a missing pynecore install must fail there too, not
    take the dependency-skip escape."""
    monkeypatch.setattr(gate.importlib.util, "find_spec", lambda _name: None)
    monkeypatch.setattr(gate, "FAIL_ON_MISSING_DATA", True)
    fixture = gate.skip_when_required_data_or_dependency_missing.__wrapped__
    # Catch skip as well: a skip raised inside this test would otherwise just
    # mark the test skipped, so a reverted fix would stay green in CI.
    with pytest.raises((pytest.fail.Exception, pytest.skip.Exception)) as excinfo:
        fixture(_pynecore_request())
    assert excinfo.type is pytest.fail.Exception, (
        "pynecore dependency skipped under FAIL_ON_MISSING_DATA=1"
    )
    assert "pynecore" in str(excinfo.value)


def test_pynecore_dependency_skip_still_skips_when_lenient(gate, monkeypatch):
    monkeypatch.setattr(gate.importlib.util, "find_spec", lambda _name: None)
    monkeypatch.setattr(gate, "FAIL_ON_MISSING_DATA", False)
    fixture = gate.skip_when_required_data_or_dependency_missing.__wrapped__
    request = _pynecore_request()
    with pytest.raises(pytest.skip.Exception, match="pynecore"):
        fixture(request)


def test_directory_conftest_gates_every_file_when_paths_are_mixed(tmp_path):
    """A directory's conftest fixtures must reach all of its files, in any argument order.

    pytest 9.1.0 and 9.1.1 lost them for ``tests/strategies/a.py tests/b.py
    tests/strategies/c.py`` (pytest #14635): the data gate silently did not run for the
    last file, which then errored on missing data instead of skipping.
    """
    suite = tmp_path / "tests"
    gated = suite / "gated"
    gated.mkdir(parents=True)
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (suite / "__init__.py").write_text("", encoding="utf-8")
    (gated / "conftest.py").write_text(
        "import pytest\n\n\n"
        "@pytest.fixture(autouse=True, scope='module')\n"
        "def gate():\n"
        "    pytest.skip('gate ran')\n",
        encoding="utf-8",
    )
    for name in ("test_first.py", "test_last.py"):
        (gated / name).write_text(
            "def test_needs_gate():\n    raise AssertionError('gate did not run')\n",
            encoding="utf-8",
        )
    (suite / "test_between.py").write_text("def test_plain():\n    pass\n", encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
            "tests/gated/test_first.py", "tests/test_between.py", "tests/gated/test_last.py",
        ],
        cwd=tmp_path,
        env=sandboxed_env(),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed, 2 skipped" in result.stdout
