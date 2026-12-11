"""Characterization tests for the public ``viewer.tasks.recovery`` seam.

These pin the behaviour of the task-recovery spec parsing block that moved
out of ``viewer/main.py``: typed-spec parsing, executable-command scrubbing,
and request rebuilding. Collaborators resolve on ``viewer.http_helpers`` (and
``viewer.routers.backtests``) at call time, so tests patch those modules.
"""

from __future__ import annotations

import pytest

import shared.tasks_store as _tasks_store


def _data_spec(**overrides):
    spec = {
        "version": 1,
        "kind": "data",
        "operation": "download",
        "source": "yfinance",
        "symbols": ["AAPL"],
        "timeframes": ["1d"],
    }
    spec.update(overrides)
    return spec


def test_parse_recovery_spec_returns_typed_model():
    from viewer.tasks import recovery

    parsed = recovery.parse_recovery_spec({"task_spec": _data_spec()}, "data")

    assert parsed is not None
    assert parsed.kind == "data"
    assert parsed.operation == "download"
    assert parsed.source == "yfinance"


def test_parse_recovery_spec_rejects_missing_wrong_kind_and_executables():
    from viewer.tasks import recovery

    assert recovery.parse_recovery_spec({}, "data") is None
    assert recovery.parse_recovery_spec({"task_spec": _data_spec(kind="backtest")}, "data") is None
    assert (
        recovery.parse_recovery_spec(
            {"task_spec": _data_spec(parameters={"commandLine": "echo secret"})}, "data"
        )
        is None
    )
    assert (
        recovery.parse_recovery_spec(
            {"task_spec": _data_spec(parameters={"nested": {"argv": ["sh"]}})}, "data"
        )
        is None
    )


def test_backtest_request_from_recovery_spec_builds_typed_request():
    import viewer.http_helpers
    from viewer.tasks import recovery

    parsed = recovery.parse_recovery_spec(
        {
            "task_spec": {
                "version": 1,
                "kind": "backtest",
                "operation": "run",
                "parameters": {
                    "strategy": "demo",
                    "engine": "native",
                    "symbols": ["aapl"],
                    "timeframe": "1D",
                    "capital": 50000,
                },
            }
        },
        "backtest",
    )
    assert parsed is not None

    request = recovery.backtest_request_from_recovery_spec(parsed)

    assert isinstance(request, viewer.http_helpers.BacktestRunRequest)
    assert request.strategy == "demo"
    assert request.engine == "native"
    assert request.symbols == ["AAPL"]
    assert request.timeframe == "1d"
    assert request.capital == 50000


def test_parse_recovery_spec_rejects_bool_sizing_on_typed_path():
    from viewer.tasks import recovery

    spec = {
        "task_spec": {
            "version": 1,
            "kind": "backtest",
            "operation": "run",
            "parameters": {
                "strategy": "demo",
                "engine": "native",
                "symbols": ["AAPL"],
                "capital": True,
            },
        }
    }

    assert recovery.parse_recovery_spec(spec, "backtest") is None


@pytest.mark.parametrize("field", ["slippage_bps", "slippage_default_bps"])
def test_recovery_parameters_reject_bool_slippage(field):
    from viewer.tasks import recovery

    with pytest.raises(ValueError, match="bool is not a valid sizing value"):
        recovery.BacktestRecoveryParameters(
            strategy="demo", engine="native", symbols=["AAPL"], **{field: True}
        )


def test_download_request_rejects_bool_list_items():
    from viewer.tasks import recovery

    spec = _data_spec(symbols=[True])
    with pytest.raises(ValueError):
        recovery.download_request_from_recovery_spec(spec)


def test_backtest_request_rejects_non_finite_capital():
    from viewer.tasks import recovery

    for bad in (float("nan"), float("inf"), "not-a-number", 0.0, -1.0, True):
        with pytest.raises(ValueError):
            recovery.backtest_request_from_recovery_spec(
                {
                    "parameters": {
                        "strategy": "demo",
                        "engine": "native",
                        "symbols": ["AAPL"],
                        "capital": bad,
                    }
                }
            )


def test_backtest_request_from_recovery_spec_rejects_invalid_engine():
    from viewer.tasks import recovery

    with pytest.raises(ValueError):
        recovery.backtest_request_from_recovery_spec(
            {
                "parameters": {
                    "strategy": "demo",
                    "engine": "not-an-engine",
                    "symbols": ["AAPL"],
                }
            }
        )


def test_download_request_from_recovery_spec_rebuilds_lists():
    from viewer.tasks import recovery

    request = recovery.download_request_from_recovery_spec(_data_spec(timeframes=["1d", "5m"]))

    assert request.source == "yfinance"
    assert request.symbol_list == ["AAPL"]
    assert request.timeframe_list == ["1d", "5m"]
    assert request.symbols == "AAPL"
    assert request.timeframes == "1d,5m"


def test_download_request_from_recovery_spec_rejects_unknown_source():
    from viewer.tasks import recovery

    spec = _data_spec(source="not-a-source")
    with pytest.raises(ValueError):
        recovery.download_request_from_recovery_spec(spec)


def test_strip_executable_command_fields_removes_nested_keys():
    from viewer.tasks import recovery

    sanitized = recovery.strip_executable_command_fields(
        {
            "commandLine": "echo secret",
            "nested": {"argv": ["echo", "secret"], "safe": "value"},
            "items": [{"executable": "/bin/sh"}],
            "tuple": ({"shell": "sh"},),
        }
    )

    assert sanitized == {
        "nested": {"safe": "value"},
        "items": [{}],
        "tuple": ({},),
    }


def test_contains_executable_command_detects_nested_keys():
    from viewer.tasks import recovery

    assert recovery.contains_executable_command({"a": {"b": [{"cmd": "x"}]}}) is True
    assert recovery.contains_executable_command({"a": {"b": [{"commandLine": "x"}]}}) is True
    assert recovery.contains_executable_command({"a": {"b": [{"safe": "x"}]}}) is False
    assert recovery.is_executable_recovery_key("Command_Line") is True
    assert recovery.is_executable_recovery_key("safe") is False


def test_download_task_spec_round_trips_through_parser():
    import viewer.http_helpers
    from viewer.tasks import recovery

    prepared = viewer.http_helpers._PreparedDownloadRequest(
        source="yfinance",
        symbols="AAPL",
        timeframes="1d,5m",
        start="2026-01-01",
        end="2026-01-02",
        offer_side="bid",
        merge_tick=True,
        merge_s1=False,
        batch_size=10,
        pause_ms=1000,
        query_timeout_seconds=900,
        symbol_list=["AAPL"],
        timeframe_list=["1d", "5m"],
    )
    spec = recovery.download_task_spec(prepared)
    parsed = recovery.parse_recovery_spec({"task_spec": spec}, "data")
    assert parsed is not None

    recovered = recovery.download_request_from_recovery_spec(parsed)
    assert recovered.symbol_list == prepared.symbol_list
    assert recovered.timeframe_list == prepared.timeframe_list
    assert recovered.merge_tick is True
    assert "command" not in spec


def test_backtest_request_rejects_non_finite_sizing_fields():
    """NaN/inf sizing values must not reach a recovered backtest run."""
    from viewer.tasks import recovery

    for field in ("risk_per_trade_pct", "max_position_pct", "max_leverage"):
        for bad in (float("nan"), float("inf"), "not-a-number", True):
            with pytest.raises(ValueError):
                recovery.backtest_request_from_recovery_spec(
                    {
                        "parameters": {
                            "strategy": "demo",
                            "engine": "native",
                            "symbols": ["AAPL"],
                            field: bad,
                        }
                    }
                )


def test_recovery_executable_keys_match_database_scrubber():
    """The two executable-command key sets must stay identical."""
    from viewer.tasks import recovery

    assert recovery.RECOVERY_EXECUTABLE_KEYS == set(_tasks_store._EXECUTABLE_COMMAND_KEYS)


def test_mark_task_manual_required_strips_key_variants_from_task(monkeypatch):
    import threading

    import viewer.http_helpers
    from viewer.tasks import recovery

    persisted = []
    upserts = []
    task = {
        "status": "running",
        "commandLine": "echo secret",
        "progress": 10.0,
        "details": {"inner": {"commandLine": "echo nested"}},
    }
    monkeypatch.setattr(viewer.http_helpers, "DATA_TASKS_LOCK", threading.Lock())
    monkeypatch.setattr(viewer.http_helpers, "DATA_TASKS", {"t1": task})
    monkeypatch.setattr(
        viewer.http_helpers,
        "_persist_task_snapshot",
        lambda _task_id, snapshot: persisted.append(snapshot),
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "upsert_background_task_record",
        lambda **kwargs: upserts.append(kwargs),
    )
    monkeypatch.setattr(viewer.http_helpers, "_now_iso", lambda: "2026-01-01T00:00:00+00:00")
    monkeypatch.setattr(viewer.http_helpers, "redact_text", lambda text: text)
    monkeypatch.setattr(viewer.http_helpers, "_json_safe", lambda value: value)

    recovery.mark_task_manual_required(
        {"type": "data", "id": "t1"}, "t1", {"command": "echo secret"}, "bad spec"
    )

    assert "commandLine" not in task
    assert task["details"]["inner"] == {}
    assert task["status"] == "manual_required"
    assert persisted and "commandLine" not in persisted[0]
    assert persisted[0]["details"]["inner"] == {}
    assert upserts[0]["status"] == "manual_required"


def test_helpers_lookup_resolves_at_call_time(monkeypatch):
    """``_helpers()`` must re-resolve ``viewer.http_helpers`` per call.

    Recovery collaborators are looked up on ``viewer.http_helpers`` inside
    each call so monkeypatches on that module keep propagating.
    """
    import viewer.http_helpers
    from viewer.tasks import recovery

    monkeypatch.setattr(
        viewer.http_helpers, "_contains_executable_command", lambda _value: True
    )

    assert recovery.parse_recovery_spec({"task_spec": _data_spec()}, "data") is None


def test_executable_key_gate_reads_module_local_set():
    """Swapping ``viewer.http_helpers._RECOVERY_EXECUTABLE_KEYS`` must not widen the gate.

    ``is_executable_recovery_key`` deliberately reads the module-local set so
    the safety gate cannot be desynced through the ``viewer.http_helpers``
    alias. The swap uses direct assignment on purpose: the alias is dead by
    design (nothing reads it), so a ``monkeypatch.setattr`` would be flagged
    by ``tests/live_patch_guard.py`` - and the point of the test is that the
    patch cannot take effect either way.
    """
    import viewer.http_helpers
    from viewer.tasks import recovery

    original = viewer.http_helpers._RECOVERY_EXECUTABLE_KEYS
    viewer.http_helpers._RECOVERY_EXECUTABLE_KEYS = {"totallynewkey"}
    try:
        assert recovery.is_executable_recovery_key("command") is True
        assert recovery.is_executable_recovery_key("totally_new_key") is False
    finally:
        viewer.http_helpers._RECOVERY_EXECUTABLE_KEYS = original


def test_executable_key_gate_follows_owner_set(monkeypatch):
    """The gate reads ``viewer.tasks.recovery.RECOVERY_EXECUTABLE_KEYS``.

    Companion to the decoy swap above: patching the owner set through a
    guarded ``monkeypatch.setattr`` does move the gate, so the safety check
    keeps a live mutator under ``tests/live_patch_guard.py`` coverage.
    """
    from viewer.tasks import recovery

    monkeypatch.setattr(recovery, "RECOVERY_EXECUTABLE_KEYS", {"totallynewkey"})

    assert recovery.is_executable_recovery_key("totallynewkey") is True
    assert recovery.is_executable_recovery_key("command") is False


def test_every_helpers_lookup_resolves_on_http_helpers():
    """Every ``_helpers().<name>`` lookup must resolve on ``viewer.http_helpers``.

    ``recovery`` resolves its collaborators lazily through ``_helpers()``;
    ``viewer.http_helpers`` carries the aliases. If a lookup names a
    collaborator that does not exist there, the failure only surfaces on the
    recovery path at runtime.
    """
    import re
    from pathlib import Path

    import viewer.http_helpers as http_helpers
    from viewer.tasks import recovery

    source = Path(recovery.__file__).read_text()
    looked_up = set(re.findall(r"_helpers\(\)\.(_?[A-Za-z]\w*)", source))

    missing = sorted(name for name in looked_up if not hasattr(http_helpers, name))
    assert missing == []


@pytest.mark.parametrize(
    "costs",
    [
        {"fees": {"rate": 0.001, "flat_per_trade": 0.5}, "slippage": "bps", "slippage_bps": 5.0},
        {"fees": {"rate": 0.001}, "slippage": "spread", "slippage_default_bps": 2.0},
    ],
)
def test_backtest_recovery_spec_round_trips_cost_fields(costs):
    """#635: a recovered/restarted backtest keeps its explicit cost fields."""
    from viewer.tasks import recovery

    spec = {
        "version": 1,
        "kind": "backtest",
        "operation": "run",
        "parameters": {"strategy": "demo", "symbols": ["AAPL"], **costs},
    }
    parsed = recovery.parse_recovery_spec({"task_spec": spec}, "backtest")
    assert parsed is not None
    request = recovery.backtest_request_from_recovery_spec(parsed)
    for key in ("fees", "slippage", "slippage_bps", "slippage_default_bps"):
        assert getattr(request, key) == costs.get(key)


def test_backtest_recovery_spec_without_cost_fields_has_none():
    from viewer.tasks import recovery

    parsed = recovery.parse_recovery_spec(
        {
            "task_spec": {
                "version": 1,
                "kind": "backtest",
                "operation": "run",
                "parameters": {"strategy": "demo", "symbols": ["AAPL"]},
            }
        },
        "backtest",
    )
    assert parsed is not None
    request = recovery.backtest_request_from_recovery_spec(parsed)
    assert request.fees is None
    assert request.slippage is None
    assert request.slippage_bps is None
    assert request.slippage_default_bps is None


@pytest.mark.parametrize("field", ["slippage_bps", "slippage_default_bps"])
@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1.0, True, "x"])
def test_backtest_request_rejects_invalid_cost_fields(field, bad):
    from viewer.tasks import recovery

    with pytest.raises(ValueError):
        recovery.backtest_request_from_recovery_spec(
            {
                "parameters": {
                    "strategy": "demo",
                    "engine": "native",
                    "symbols": ["AAPL"],
                    field: bad,
                }
            }
        )
