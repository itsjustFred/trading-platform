"""Tests for the live internal strategy runner (issue #348).

Fake bar feeds + fake adapters only: nothing here touches a broker, the
network, or the repo's ``data/`` directory.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pytest

from live_runner.internal_strategy_runner import (
    InternalStrategyRunner,
    internal_runner_untradeable_reason,
)
from risk.models import TradeSignal
from runner.engines.base import BacktestConfig, resolve_strategy_parameters
from runner.run_request import EngineRunRequest, build_backtest_config
from shared.models import LiveDeploymentConfig
from tests.helpers.adapter import FakeLiveAdapter

# Monday 10:00 ET — squarely inside the NYSE regular session, so equity
# symbols resolve to trading bars under the venue calendar.
BASE = datetime(2026, 1, 5, 15, 0, tzinfo=timezone.utc)


def _bars(count: int = 30, *, last_open: datetime = BASE, step_seconds: int = 60) -> pd.DataFrame:
    """``count`` 1m bars ending with the bar that opens at ``last_open``."""
    opens = [last_open - timedelta(seconds=step_seconds * (count - 1 - i)) for i in range(count)]
    return pd.DataFrame(
        {
            "timestamp": [o.isoformat() for o in opens],
            "open": [100.0 + i * 0.1 for i in range(count)],
            "high": [101.0 + i * 0.1 for i in range(count)],
            "low": [99.0 + i * 0.1 for i in range(count)],
            "close": [100.5 + i * 0.1 for i in range(count)],
            "volume": [1000.0] * count,
        }
    )


class FakeAdapter(FakeLiveAdapter):
    """Minimal BaseLiveAdapter stand-in: bars only, no broker."""

    demo = True

    def __init__(
        self,
        frame: pd.DataFrame | None = None,
        *,
        serve_bars: bool = True,
        pending_entry_order_types: frozenset[str] = frozenset(),
    ) -> None:
        super().__init__(pending_entry_order_types=pending_entry_order_types)
        self.frame = frame if frame is not None else _bars()
        self.serve_bars = serve_bars
        self.calls: list[tuple[str, str, int]] = []
        self.working_ids: set[str] | None = None
        self.positions: list[dict[str, Any]] = []
        self.positions_error: Exception | None = None

    async def get_market_data(self, symbol: str, timeframe: str, limit: int) -> pd.DataFrame:
        self.calls.append((symbol, timeframe, limit))
        return self.frame.tail(limit).reset_index(drop=True)

    def supports_market_data_timeframe(self, timeframe: str) -> bool:
        return self.serve_bars

    async def working_order_ids(self) -> set[str]:
        if self.working_ids is None:
            raise RuntimeError("working orders endpoint unavailable")
        return set(self.working_ids)

    async def get_positions(self) -> list[dict[str, Any]]:
        if self.positions_error is not None:
            raise self.positions_error
        return list(self.positions)


class NoBarsAdapter(FakeAdapter):
    async def get_market_data(self, symbol: str, timeframe: str, limit: int) -> pd.DataFrame:
        raise RuntimeError("feed down")


def _deployment(
    *,
    status: str = "ACTIVE",
    source: str = "internal",
    source_type: str = "internal",
    symbols: list[str] | None = None,
    timeframe: str = "1m",
    settings: dict[str, Any] | None = None,
    signal_config: dict[str, Any] | None = None,
    opted_in: bool = True,
) -> LiveDeploymentConfig:
    merged_settings = {"internal_runner_enabled": opted_in, **(settings or {})}
    fields = {
        "id": uuid.uuid4(),
        "strategy_name": "fake_strategy",
        "account_id": "acct-1",
        "symbols": symbols if symbols is not None else ["AAPL"],
        "timeframe": timeframe,
        "status": status,
        "signal_source_type": source_type,
        "signal_source": source,
        "settings": merged_settings,
        "signal_config": signal_config or {},
    }
    if "discord" in {str(source).lower(), str(source_type).lower()}:
        # Discord ingestion is retired: the model refuses the source on a new
        # deployment, but stored rows still carry it - load through the
        # stored-row path the DB read uses.
        from shared.models import STORED_ROW_CONTEXT

        return LiveDeploymentConfig.model_validate(
            fields, context={STORED_ROW_CONTEXT: True}
        )
    return LiveDeploymentConfig(**fields)  # type: ignore[arg-type]


def _strategy_file(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "fake_strategy.py"
    path.write_text(body)
    return path


def _target_for(path: Path) -> Any:
    return SimpleNamespace(path=path, root=path.parent, parameters={})


def _module_with(fn: Any) -> Any:
    return SimpleNamespace(generate_signals=fn)


def _runner(
    submit: Any,
    *,
    path: Path,
    module: Any,
    **kwargs: Any,
) -> InternalStrategyRunner:
    return InternalStrategyRunner(
        submit_signal=submit,
        load_target=lambda name: _target_for(path),
        load_module=lambda p, strategies_dir=None: module,
        **kwargs,
    )


def _collect() -> tuple[list[TradeSignal], Any]:
    sent: list[TradeSignal] = []

    async def submit(
        adapter: Any,
        deployment: LiveDeploymentConfig,
        signal: TradeSignal,
        pre_submit: Any = None,
    ) -> str:
        # The daemon runs the pre-submit hook after every validation and
        # immediately before the broker sees the order; a refusal means the
        # signal never submitted.
        if pre_submit is not None and not await pre_submit():
            return "refused"
        sent.append(signal)
        return "submitted"

    return sent, submit


def _entry_strategy(
    df: pd.DataFrame, params: dict[str, Any]
) -> tuple[Any, Any, dict[str, Any], list]:
    entries = pd.Series(False, index=df.index)
    exits = pd.Series(False, index=df.index)
    entries.iloc[-1] = True
    indicators = {
        "sl_price": pd.Series(95.0, index=df.index),
        "tp_price": pd.Series(110.0, index=df.index),
        "direction": pd.Series("LONG", index=df.index),
    }
    return entries, exits, indicators, []


META = 'STRATEGY_META = {"parameters": {"fast": 2}}\n'


def test_entry_on_newly_closed_bar_is_submitted(tmp_path: Path) -> None:
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    deployment = _deployment()
    # The bar opening at BASE closes at BASE+60s; evaluate 10s into the next bar.
    now = BASE + timedelta(seconds=70)

    asyncio.run(runner.run_once([deployment], {"acct-1": FakeAdapter()}, now=now))

    assert len(sent) == 1
    signal = sent[0]
    assert signal.action == "buy"
    assert signal.symbol == "AAPL"
    assert signal.stop_loss == 95.0
    assert signal.take_profit == 110.0
    assert signal.metadata["source"] == "internal"
    assert signal.metadata["internal_direction"] == "LONG"
    assert signal.metadata["signal_timestamp"] == (BASE + timedelta(seconds=60)).isoformat()
    assert signal.metadata["idempotency_key"]


def test_same_bar_is_not_resubmitted_within_a_process(tmp_path: Path) -> None:
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    deployment = _deployment()
    adapter = FakeAdapter()
    now = BASE + timedelta(seconds=70)

    asyncio.run(runner.run_once([deployment], {"acct-1": adapter}, now=now))
    asyncio.run(runner.run_once([deployment], {"acct-1": adapter}, now=now))

    assert len(sent) == 1


def test_restart_reemits_identical_idempotency_key(tmp_path: Path) -> None:
    """A fresh runner (restart) re-evaluates the same closed bar and produces
    the same producer-stable key, so the adapter's save_live_signal dedupe
    returns the existing row instead of a second broker order."""
    path = _strategy_file(tmp_path, META)
    sent_a, submit_a = _collect()
    sent_b, submit_b = _collect()
    deployment = _deployment()
    now = BASE + timedelta(seconds=70)

    asyncio.run(
        _runner(submit_a, path=path, module=_module_with(_entry_strategy)).run_once(
            [deployment], {"acct-1": FakeAdapter()}, now=now
        )
    )
    asyncio.run(
        _runner(submit_b, path=path, module=_module_with(_entry_strategy)).run_once(
            [deployment], {"acct-1": FakeAdapter()}, now=now
        )
    )

    assert len(sent_a) == len(sent_b) == 1
    assert sent_a[0].metadata["idempotency_key"] == sent_b[0].metadata["idempotency_key"]


def _run_one_entry(
    tmp_path: Path, module: Any, deployment: LiveDeploymentConfig
) -> list[TradeSignal]:
    """Run the runner once over ``_entry_strategy``-shaped bars; return intents."""
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=module)
    asyncio.run(
        runner.run_once(
            [deployment], {"acct-1": FakeAdapter()}, now=BASE + timedelta(seconds=70)
        )
    )
    return sent


def test_emitted_entry_metadata_passes_the_unknown_level_keys_matcher(
    tmp_path: Path,
) -> None:
    """N3: the internal runner is the only live entry producer, so its
    ACTUAL emitted metadata - run through the real daemon conversion, not a
    hand-built dict - must never trip the N08 matcher. Covers both emitted
    shapes: resolved SL/TP and the fallback-stop/unbounded-TP variant."""
    import live_runner.daemon as daemon
    from risk.signal_levels import unknown_level_keys

    deployment = _deployment()

    sent = _run_one_entry(tmp_path, _module_with(_entry_strategy), deployment)
    assert len(sent) == 1
    live = daemon.trade_signal_to_live_signal(sent[0], deployment)
    assert unknown_level_keys(live.metadata) == ()

    def no_levels(df: pd.DataFrame, params: dict[str, Any]):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[-1] = True
        return entries, exits, {}, []

    sent = _run_one_entry(tmp_path, _module_with(no_levels), deployment)
    assert len(sent) == 1
    assert sent[0].metadata["internal_stop_source"] == "fallback_pct"
    assert sent[0].metadata["take_profit_policy"]
    live = daemon.trade_signal_to_live_signal(sent[0], deployment)
    assert unknown_level_keys(live.metadata) == ()


def test_signal_exit_becomes_reduce_only_exit_intent(tmp_path: Path) -> None:
    def strategy(df: pd.DataFrame, params: dict[str, Any]):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        exits.iloc[-1] = True
        return entries, exits, {}, []

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(strategy))
    now = BASE + timedelta(seconds=70)

    asyncio.run(runner.run_once([_deployment()], {"acct-1": FakeAdapter()}, now=now))

    assert len(sent) == 1
    signal = sent[0]
    assert signal.metadata["signal_intent"] == "exit"
    assert signal.metadata["exit_fraction"] == 1.0
    assert signal.metadata["exit_only"] is True
    assert "internal_direction" not in signal.metadata
    assert len(signal.metadata["idempotency_key"]) == 32


def test_stale_bar_is_never_submitted(tmp_path: Path) -> None:
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    # Bar closed at BASE+60s; evaluating 200s later is past the 60s+30s grace.
    now = BASE + timedelta(seconds=260)

    asyncio.run(runner.run_once([_deployment()], {"acct-1": FakeAdapter()}, now=now))

    assert sent == []


def test_forming_bar_is_not_evaluated(tmp_path: Path) -> None:
    """A bar whose close is still in the future must not produce signals."""
    frame = _bars(count=30, last_open=BASE)
    forming = pd.DataFrame(
        {
            "timestamp": [(BASE + timedelta(seconds=60)).isoformat()],
            "open": [110.0],
            "high": [111.0],
            "low": [109.0],
            "close": [110.5],
            "volume": [500.0],
        }
    )
    feed = pd.concat([frame, forming], ignore_index=True)
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    now = BASE + timedelta(seconds=70)  # forming bar closes at BASE+120s

    asyncio.run(runner.run_once([_deployment()], {"acct-1": FakeAdapter(feed)}, now=now))

    assert len(sent) == 1
    # The signal is for the BASE bar (close BASE+60s), not the forming one.
    assert sent[0].entry_price == pytest.approx(100.5 + 29 * 0.1)
    assert sent[0].metadata["signal_timestamp"] == (BASE + timedelta(seconds=60)).isoformat()


def test_no_closed_bars_means_no_evaluation(tmp_path: Path) -> None:
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    # Every bar in the feed is still forming.
    future = _bars(count=5, last_open=BASE + timedelta(hours=1))
    now = BASE + timedelta(seconds=70)

    asyncio.run(runner.run_once([_deployment()], {"acct-1": FakeAdapter(future)}, now=now))

    assert sent == []


def test_adapter_without_market_data_fails_closed(tmp_path: Path) -> None:
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    adapter = FakeAdapter(serve_bars=False)

    _guard_pass(runner, [_deployment()], adapter, BASE + timedelta(seconds=70))

    assert sent == []
    assert adapter.calls == []


def test_market_data_failure_is_contained(tmp_path: Path) -> None:
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))

    asyncio.run(
        runner.run_once(
            [_deployment()], {"acct-1": NoBarsAdapter()}, now=BASE + timedelta(seconds=70)
        )
    )

    assert sent == []


def test_market_data_failure_log_carries_the_exception_and_traceback(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The once-per-symbol report must keep the exception type and traceback:
    ``error=str(exc)`` alone hid the real cause of the cTrader soak failure
    (``'int' object is not iterable``) behind a bare message."""
    import logging

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))

    with caplog.at_level(logging.ERROR):
        asyncio.run(
            runner.run_once(
                [_deployment()],
                {"acct-1": NoBarsAdapter()},
                now=BASE + timedelta(seconds=70),
            )
        )

    assert sent == []
    record = next(
        r
        for r in caplog.records
        if "market data fetch failed" in r.getMessage()
    )
    assert record.exc_info is not None
    assert record.exc_info[0] is RuntimeError
    assert record.exc_info[1] is not None
    assert "feed down" in str(record.exc_info[1])


def test_bad_strategy_meta_refuses_only_that_deployment(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A strategy whose STRATEGY_META cannot be loaded is refused for that
    deployment (ERROR, no defaults) while other deployments still trade."""
    import logging

    good_path = tmp_path / "good_strategy.py"
    good_path.write_text(META)
    bad_path = tmp_path / "bad_strategy.py"
    bad_path.write_text("STRATEGY_META = object()\n")

    sent, submit = _collect()
    runner = InternalStrategyRunner(
        submit_signal=submit,
        load_target=lambda name: _target_for(good_path if name == "good" else bad_path),
        load_module=lambda p, strategies_dir=None: _module_with(_entry_strategy),
    )
    good = _deployment()
    good.strategy_name = "good"
    bad = _deployment()
    bad.strategy_name = "bad"
    now = BASE + timedelta(seconds=70)

    with caplog.at_level(logging.ERROR):
        asyncio.run(
            runner.run_once(
                [bad, good], {"acct-1": FakeAdapter()}, now=now
            )
        )

    assert len(sent) == 1
    assert (str(bad.id), f"strategy_load:{bad_path.stat().st_mtime_ns}") in runner._reported
    assert "failed to load" in caplog.text


def test_inactive_and_discord_deployments_are_skipped(tmp_path: Path) -> None:
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    now = BASE + timedelta(seconds=70)
    deployments = [
        _deployment(status="PAUSED"),
        _deployment(status="STOPPED"),
        _deployment(source="discord", source_type="discord"),
    ]

    asyncio.run(runner.run_once(deployments, {"acct-1": FakeAdapter()}, now=now))

    assert sent == []


def test_multi_take_profit_entry_fails_closed(tmp_path: Path) -> None:
    def strategy(df: pd.DataFrame, params: dict[str, Any]):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[-1] = True
        indicators = {
            "sl_price": pd.Series(95.0, index=df.index),
            "tp1": pd.Series(105.0, index=df.index),
            "tp2": pd.Series(115.0, index=df.index),
            "direction": pd.Series("LONG", index=df.index),
        }
        return entries, exits, indicators, []

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(strategy))
    now = BASE + timedelta(seconds=70)

    asyncio.run(runner.run_once([_deployment()], {"acct-1": FakeAdapter()}, now=now))

    assert sent == []


def test_short_entry_is_emitted_for_the_daemon_gate(tmp_path: Path) -> None:
    def strategy(df: pd.DataFrame, params: dict[str, Any]):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[-1] = True
        indicators = {
            "sl_price": pd.Series(105.0, index=df.index),
            "tp_price": pd.Series(90.0, index=df.index),
            "direction": pd.Series("SHORT", index=df.index),
        }
        return entries, exits, indicators, []

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(strategy))
    now = BASE + timedelta(seconds=70)

    asyncio.run(runner.run_once([_deployment()], {"acct-1": FakeAdapter()}, now=now))

    assert len(sent) == 1
    assert sent[0].action == "sell"
    assert sent[0].metadata["internal_direction"] == "SHORT"


def test_second_closed_bar_is_processed_after_first(tmp_path: Path) -> None:
    """Catch-up within the freshness window: a second bar closing while the
    runner is alive produces its own signal on the next pass."""
    def strategy(df: pd.DataFrame, params: dict[str, Any]):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[-1] = True  # signal on whatever the newest closed bar is
        indicators = {
            "sl_price": pd.Series(95.0, index=df.index),
            "tp_price": pd.Series(110.0, index=df.index),
            "direction": pd.Series("LONG", index=df.index),
        }
        return entries, exits, indicators, []

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(strategy))
    deployment = _deployment()

    # First pass: bar opening BASE is newest closed.
    asyncio.run(
        runner.run_once([deployment], {"acct-1": FakeAdapter()}, now=BASE + timedelta(seconds=70))
    )
    # Second pass: feed now includes the next bar (open BASE+60, close BASE+120).
    later_feed = _bars(count=31, last_open=BASE + timedelta(seconds=60))
    asyncio.run(
        runner.run_once(
            [deployment],
            {"acct-1": FakeAdapter(later_feed)},
            now=BASE + timedelta(seconds=130),
        )
    )

    assert len(sent) == 2
    assert sent[0].metadata["signal_timestamp"] != sent[1].metadata["signal_timestamp"]
    assert sent[0].metadata["idempotency_key"] != sent[1].metadata["idempotency_key"]


# ── daemon submit callback: chokepoint routing + short gate ──────────────


def _daemon_signal(
    *,
    action: str = "buy",
    metadata: dict[str, Any] | None = None,
) -> TradeSignal:
    return TradeSignal(
        action=action,  # type: ignore[arg-type]
        symbol="AAPL",
        entry_price=100.5,
        stop_loss=95.0,
        take_profit=110.0,
        timeframe="1m",
        metadata={
            "source": "internal",
            "signal_timestamp": (BASE + timedelta(seconds=60)).isoformat(),
            "idempotency_key": "a" * 32,
            **(metadata or {}),
        },
    )


def _patched_prepare(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    import live_runner.daemon as daemon

    calls: list[dict[str, Any]] = []

    async def fake_prepare(
        account_id: str,
        adapter: Any,
        deployment: LiveDeploymentConfig,
        normalized_signal: TradeSignal,
        live_signal: Any,
        *,
        is_exit: bool,
        pre_submit: Any = None,
    ) -> None:
        calls.append(
            {
                "is_exit": is_exit,
                "action": live_signal.action,
                "idempotency_key": live_signal.metadata.get("idempotency_key"),
                "source": live_signal.metadata.get("source"),
                "pre_submit": pre_submit,
            }
        )

    monkeypatch.setattr(daemon, "_prepare_claim_and_submit_signal", fake_prepare)
    return calls


def test_daemon_submit_routes_entry_through_claim_and_submit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import live_runner.daemon as daemon

    calls = _patched_prepare(monkeypatch)
    deployment = _deployment()
    signal = _daemon_signal(metadata={"internal_direction": "LONG"})

    asyncio.run(daemon._submit_internal_strategy_signal(FakeAdapter(), deployment, signal))

    assert calls == [
        {
            "is_exit": False,
            "action": "buy",
            "idempotency_key": "a" * 32,
            "source": "internal",
            "pre_submit": None,
        }
    ]


def test_daemon_submit_routes_exit_with_exit_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import live_runner.daemon as daemon
    from live_runner.exit_signals import FULL_EXIT, exit_intent_metadata

    calls = _patched_prepare(monkeypatch)
    deployment = _deployment()
    metadata = {
        "internal_direction": "LONG",
        **exit_intent_metadata(FULL_EXIT),
    }
    signal = _daemon_signal(action="sell", metadata=metadata)

    asyncio.run(daemon._submit_internal_strategy_signal(FakeAdapter(), deployment, signal))

    assert len(calls) == 1
    assert calls[0]["is_exit"] is True


def test_daemon_submit_skips_short_entry_on_long_only_deployment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import live_runner.daemon as daemon

    calls = _patched_prepare(monkeypatch)
    deployment = _deployment()  # allow_short defaults to False
    signal = _daemon_signal(action="sell", metadata={"internal_direction": "SHORT"})

    asyncio.run(daemon._submit_internal_strategy_signal(FakeAdapter(), deployment, signal))

    assert calls == []


def test_daemon_submit_allows_short_entry_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import live_runner.daemon as daemon

    calls = _patched_prepare(monkeypatch)
    deployment = _deployment(signal_config={"allow_short": True})
    signal = _daemon_signal(action="sell", metadata={"internal_direction": "SHORT"})

    asyncio.run(daemon._submit_internal_strategy_signal(FakeAdapter(), deployment, signal))

    assert len(calls) == 1
    assert calls[0]["is_exit"] is False
    assert calls[0]["action"] == "sell"


# ── review follow-ups: risk policy, freshness, caps, config refusal ──────


def _indicators(**columns: Any) -> dict[str, Any]:
    return {name: pd.Series(values, index=range(30)) for name, values in columns.items()}


def test_entry_without_take_profit_gets_unbounded_policy(tmp_path: Path) -> None:
    """No TP level: the strategy's exits signal is the exit mechanism, so the
    entry is emitted with the unbounded-TP policy (engine parity)."""

    def strategy(df: pd.DataFrame, params: dict[str, Any]):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[-1] = True
        indicators = _indicators(
            sl_price=[95.0] * 30, direction=["LONG"] * 30
        )
        return entries, exits, indicators, []

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(strategy))

    asyncio.run(
        runner.run_once(
            [_deployment()], {"acct-1": FakeAdapter()}, now=BASE + timedelta(seconds=70)
        )
    )

    assert len(sent) == 1
    assert sent[0].take_profit is None
    assert sent[0].stop_loss == 95.0
    assert (
        sent[0].metadata["take_profit_policy"]
        == "unbounded_exit_on_opposite_signal"
    )


def test_entry_without_stop_loss_gets_fallback_broker_stop(tmp_path: Path) -> None:
    """Maintainer decision (a): no strategy stop -> a broker stop at the
    engine's fallback distance (fallback_stop_pct of the entry price)."""

    def strategy(df: pd.DataFrame, params: dict[str, Any]):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[-1] = True
        indicators = _indicators(tp_price=[110.0] * 30, direction=["LONG"] * 30)
        return entries, exits, indicators, []

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(strategy))
    now = BASE + timedelta(seconds=70)

    asyncio.run(runner.run_once([_deployment()], {"acct-1": FakeAdapter()}, now=now))

    assert len(sent) == 1
    signal = sent[0]
    # Last bar close = 100.5 + 29*0.1 = 103.4; fallback stop = close * 0.98.
    expected_stop = 103.4 * 0.98
    assert signal.stop_loss == pytest.approx(expected_stop)
    assert signal.take_profit == 110.0
    assert signal.metadata["internal_stop_source"] == "fallback_pct"


@pytest.mark.parametrize(
    "bad_close",
    [
        True, False, np.bool_(True), float("inf"), float("-inf"),
        float("nan"), "abc", 10**400,
    ],
)
def test_unusable_bar_close_never_becomes_an_entry_price(
    tmp_path: Path, bad_close: Any
) -> None:
    """(#601) ``float(close)`` accepted ``True`` as price 1.0 and ``inf`` past
    the ``<= 0`` check — a malformed broker bar must skip the signal, not
    size an order on it (same skip as an unparseable close). The skip covers
    BOTH intents: an exit's TradeSignal still needs a usable close, so the
    unusable bar suppresses the entry and the exit together — pinned here
    so a future edit cannot split the check around the entry branch only
    (pre-mortem on #601)."""

    def strategy(df: pd.DataFrame, params: dict[str, Any]):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[-1] = True
        exits.iloc[-1] = True
        indicators = _indicators(tp_price=[110.0] * 30, direction=["LONG"] * 30)
        return entries, exits, indicators, []

    frame = _bars(count=30, last_open=BASE)
    frame["close"] = frame["close"].astype(object)
    frame.loc[frame.index[-1], "close"] = bad_close
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(strategy))
    now = BASE + timedelta(seconds=70)

    asyncio.run(
        runner.run_once(
            [_deployment()], {"acct-1": FakeAdapter(frame)}, now=now
        )
    )

    assert sent == []


def test_unusable_bar_close_is_reevaluated_once_the_close_is_usable(
    tmp_path: Path,
) -> None:
    """The skipped bar must NOT be consumed: the cursor holds at the last
    processed bar, so a later pass with a usable close emits the bar's
    signals instead of losing its exit intent for good (pre-mortem on
    #601)."""

    def strategy(df: pd.DataFrame, params: dict[str, Any]):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[-1] = True
        indicators = _indicators(tp_price=[110.0] * 30, direction=["LONG"] * 30)
        return entries, exits, indicators, []

    frame = _bars(count=30, last_open=BASE)
    frame["close"] = frame["close"].astype(object)
    frame.loc[frame.index[-1], "close"] = True
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(strategy))
    adapter = FakeAdapter(frame)
    deployment = _deployment()

    asyncio.run(
        runner.run_once([deployment], {"acct-1": adapter}, now=BASE + timedelta(seconds=70))
    )
    assert sent == []

    # The feed corrects itself: the same bar now carries a usable close and
    # must be evaluated — the cursor never advanced past it.
    frame.loc[frame.index[-1], "close"] = 103.4
    asyncio.run(
        runner.run_once(
            [deployment], {"acct-1": adapter}, now=BASE + timedelta(seconds=90)
        )
    )
    assert len(sent) == 1


def test_entry_without_stop_or_tp_exits_on_strategy_signals(tmp_path: Path) -> None:
    """Maintainer decision (b): no TP is allowed — the position exits on the
    strategy's exits signal under the unbounded-TP policy, and the fallback
    stop still protects it."""

    def strategy(df: pd.DataFrame, params: dict[str, Any]):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[-1] = True
        exits.iloc[-2] = True
        indicators = _indicators(direction=["LONG"] * 30)
        return entries, exits, indicators, []

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(strategy))
    frame = _bars(count=30, last_open=BASE)
    adapter = FakeAdapter(frame)
    now = BASE + timedelta(seconds=70)

    asyncio.run(runner.run_once([_deployment()], {"acct-1": adapter}, now=now))

    # Only the newest closed bar is actionable on first evaluation: an
    # entry with no TP and no strategy stop.
    assert len(sent) == 1
    signal = sent[0]
    assert signal.stop_loss == pytest.approx(103.4 * 0.98)
    assert signal.take_profit is None
    assert (
        signal.metadata["take_profit_policy"]
        == "unbounded_exit_on_opposite_signal"
    )


def test_short_entry_without_stop_gets_fallback_stop_above_entry(
    tmp_path: Path,
) -> None:
    def strategy(df: pd.DataFrame, params: dict[str, Any]):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[-1] = True
        indicators = _indicators(direction=["SHORT"] * 30)
        return entries, exits, indicators, []

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(strategy))
    deployment = _deployment(signal_config={"allow_short": True})
    now = BASE + timedelta(seconds=70)

    asyncio.run(runner.run_once([deployment], {"acct-1": FakeAdapter()}, now=now))

    assert len(sent) == 1
    assert sent[0].action == "sell"
    assert sent[0].stop_loss == pytest.approx(103.4 * 1.02)


def test_partial_single_take_profit_is_refused(tmp_path: Path) -> None:
    """tp_pct < 1 on a single TP level is a partial exit the live bracket
    cannot express — refused like a multi-level ladder."""

    def strategy(df: pd.DataFrame, params: dict[str, Any]):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[-1] = True
        indicators = _indicators(
            sl_price=[95.0] * 30,
            tp_price=[110.0] * 30,
            tp_pct=[0.5] * 30,
            direction=["LONG"] * 30,
        )
        return entries, exits, indicators, []

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(strategy))

    asyncio.run(
        runner.run_once(
            [_deployment()], {"acct-1": FakeAdapter()}, now=BASE + timedelta(seconds=70)
        )
    )

    assert sent == []


def test_sizing_only_stop_fields_are_refused(tmp_path: Path) -> None:
    """sizing_sl_price/stop_distance are engine sizing hints, never live
    stops — an entry carrying them cannot be sized like the engine, refused."""

    def strategy(df: pd.DataFrame, params: dict[str, Any]):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[-1] = True
        indicators = _indicators(
            sl_price=[95.0] * 30,
            tp_price=[110.0] * 30,
            stop_distance=[5.0] * 30,
            direction=["LONG"] * 30,
        )
        return entries, exits, indicators, []

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(strategy))

    asyncio.run(
        runner.run_once(
            [_deployment()], {"acct-1": FakeAdapter()}, now=BASE + timedelta(seconds=70)
        )
    )

    assert sent == []


def test_daily_equity_timeframe_is_allowed_and_fills_at_next_open(
    tmp_path: Path,
) -> None:
    """Maintainer decision (d): daily+ bars on session-bound symbols are
    allowed — positions may be held over the close, and the signal becomes
    actionable at the next session open."""
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    # Daily bars stamped at midnight ET (00:00 ET = 05:00 UTC in January).
    daily_open = datetime(2026, 1, 5, 5, 0, tzinfo=timezone.utc)
    adapter = FakeAdapter(_bars(count=30, last_open=daily_open, step_seconds=86_400))
    deployment = _deployment(timeframe="1d")
    # Tuesday 09:31:10 ET — just after the session open following Monday's
    # daily bar, inside its actionable window.
    now = datetime(2026, 1, 6, 14, 31, 10, tzinfo=timezone.utc)

    asyncio.run(runner.run_once([deployment], {"acct-1": adapter}, now=now))

    assert len(sent) == 1
    assert sent[0].symbol == "AAPL"


def test_daily_equity_is_not_evaluated_while_market_is_closed(
    tmp_path: Path,
) -> None:
    """Same deployment evaluated mid-session-close gap: no fetch, no signal."""
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    daily_open = datetime(2026, 1, 5, 5, 0, tzinfo=timezone.utc)
    adapter = FakeAdapter(_bars(count=30, last_open=daily_open, step_seconds=86_400))
    deployment = _deployment(timeframe="1d")
    # Monday 21:30 ET = Tuesday 02:30 UTC — venue closed.
    now = datetime(2026, 1, 6, 2, 30, tzinfo=timezone.utc)

    asyncio.run(runner.run_once([deployment], {"acct-1": adapter}, now=now))

    assert sent == []
    assert adapter.calls == []


def test_intraday_bar_outside_session_produces_no_signal(tmp_path: Path) -> None:
    """A 1h equity bar whose open is outside the regular session is not a
    trading bar — the venue calendar excludes it."""
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    # Hourly bars stamped 21:00-01:00 UTC = 16:00-20:00 ET: every open is at
    # or after the 16:00 ET close — outside the regular session.
    evening = datetime(2026, 1, 6, 1, 0, tzinfo=timezone.utc)
    adapter = FakeAdapter(_bars(count=5, last_open=evening, step_seconds=3600))
    deployment = _deployment(timeframe="1h")
    # Tuesday 10:00 ET = 15:00 UTC, market open.
    now = datetime(2026, 1, 6, 15, 0, tzinfo=timezone.utc)

    asyncio.run(runner.run_once([deployment], {"acct-1": adapter}, now=now))

    assert sent == []


def test_deployment_without_opt_in_is_inert(tmp_path: Path) -> None:
    """Maintainer decision (e): ACTIVE internal deployments need the explicit
    per-deployment opt-in flag; without it nothing is fetched or submitted."""
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    adapter = FakeAdapter()
    deployment = _deployment(opted_in=False)
    now = BASE + timedelta(seconds=70)

    asyncio.run(runner.run_once([deployment], {"acct-1": adapter}, now=now))

    assert sent == []
    assert adapter.calls == []
    assert (str(deployment.id), "opt_in") in runner._reported


def test_untradeable_reason_is_none_for_an_opted_in_resolvable_deployment() -> None:
    deployment = _deployment()

    assert (
        internal_runner_untradeable_reason(
            deployment, load_target=lambda name: object()
        )
        is None
    )


def test_untradeable_reason_names_the_missing_opt_in() -> None:
    deployment = _deployment(opted_in=False)

    reason = internal_runner_untradeable_reason(
        deployment, load_target=lambda name: object()
    )

    assert reason is not None
    assert "internal_runner_enabled" in reason


def test_untradeable_reason_names_an_unresolvable_strategy() -> None:
    deployment = _deployment()

    def _missing(name: str) -> Any:
        raise ValueError(f"no strategy file for '{name}'")

    reason = internal_runner_untradeable_reason(deployment, load_target=_missing)

    assert reason is not None
    assert "fake_strategy" in reason
    assert "cannot be resolved" in reason


def test_untradeable_reason_names_a_source_type_the_runner_ignores() -> None:
    """signal_source 'internal' paired with a non-internal source_type is inert:
    the Discord listener routes on signal_source and the runner on the pair."""
    deployment = _deployment(source_type="discord")

    reason = internal_runner_untradeable_reason(
        deployment, load_target=lambda name: object()
    )

    assert reason is not None
    assert "signal_source_type" in reason


def test_daily_crypto_timeframe_is_allowed(tmp_path: Path) -> None:
    """Crypto pairs trade 24/7, so the session-bound refusal does not apply."""
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    adapter = FakeAdapter(_bars(count=30, last_open=BASE, step_seconds=86_400))
    deployment = _deployment(timeframe="1d", symbols=["BTC/USD"])

    asyncio.run(
        runner.run_once(
            [deployment], {"acct-1": adapter}, now=BASE + timedelta(seconds=86_410)
        )
    )

    assert len(sent) == 1
    assert sent[0].symbol == "BTC/USD"


def test_staleness_window_is_grace_plus_feed_lag_not_a_full_bar(tmp_path: Path) -> None:
    """A 4h signal 200s after close was inside the old bar+grace window but is
    now stale: the actionable window is grace + min(120s, 10% of bar)."""
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    adapter = FakeAdapter(_bars(count=30, last_open=BASE, step_seconds=14_400))
    deployment = _deployment(timeframe="4h")
    # Bar opened at BASE closes at BASE+4h; evaluated 200s later.
    now = BASE + timedelta(seconds=14_400 + 200)

    asyncio.run(runner.run_once([deployment], {"acct-1": adapter}, now=now))

    assert sent == []


def test_no_market_data_refetch_until_next_bar_closes(tmp_path: Path) -> None:
    """After processing a bar the runner sleeps until the *next* bar closes —
    it must not re-fetch 1000 bars every 15s tick."""
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    adapter = FakeAdapter()
    deployment = _deployment()
    now = BASE + timedelta(seconds=70)

    asyncio.run(runner.run_once([deployment], {"acct-1": adapter}, now=now))
    asyncio.run(runner.run_once([deployment], {"acct-1": adapter}, now=now))

    assert len(sent) == 1
    assert len(adapter.calls) == 1


def test_open_position_blocks_pyramiding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import live_runner.internal_strategy_runner as runner_mod

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_entry_counts_by_symbol",
        lambda deployment_id, working_order_ids=None, broker_held_symbols=None: {"AAPL": 1},
    )

    asyncio.run(
        runner.run_once(
            [_deployment()], {"acct-1": FakeAdapter()}, now=BASE + timedelta(seconds=70)
        )
    )

    assert sent == []


def test_max_positions_cap_uses_deployment_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import live_runner.internal_strategy_runner as runner_mod

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_entry_counts_by_symbol",
        lambda deployment_id, working_order_ids=None, broker_held_symbols=None: {
            "AAA": 1, "BBB": 1, "CCC": 1, "DDD": 1, "EEE": 1,
        },
    )

    asyncio.run(
        runner.run_once(
            [_deployment(symbols=["NVDA"])],
            {"acct-1": FakeAdapter()},
            now=BASE + timedelta(seconds=70),
        )
    )

    assert sent == []


def test_max_open_per_symbol_two_allows_pyramid_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#382: ``internal_max_open_per_symbol`` above 1 is supported — with one
    open entry and a cap of 2 the next entry submits as an independent lot."""
    import live_runner.internal_strategy_runner as runner_mod

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_entry_counts_by_symbol",
        lambda deployment_id, working_order_ids=None, broker_held_symbols=None: {"AAPL": 1},
    )
    adapter = FakeAdapter()
    deployment = _deployment(settings={"internal_max_open_per_symbol": 2})

    _guard_pass(runner, [deployment], adapter, BASE + timedelta(seconds=70))

    assert len(sent) == 1
    assert sent[0].metadata.get("exit_only") is not True
    assert (str(deployment.id), "open_position_cap") not in runner._reported


def test_max_open_per_symbol_cap_is_enforced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#382: the configured cap still binds — at the cap the entry is
    refused while exits keep flowing."""
    import live_runner.internal_strategy_runner as runner_mod

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_exit_and_entry_strategy))
    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_entry_counts_by_symbol",
        lambda deployment_id, working_order_ids=None, broker_held_symbols=None: {"AAPL": 2},
    )
    adapter = FakeAdapter()
    deployment = _deployment(settings={"internal_max_open_per_symbol": 2})

    _guard_pass(runner, [deployment], adapter, BASE + timedelta(seconds=70))

    # Only the exit goes out; the third lot is refused by the cap.
    assert len(sent) == 1
    assert sent[0].metadata.get("exit_only") is True
    assert (str(deployment.id), "already_open:AAPL") in runner._reported


def test_max_open_per_symbol_three_allows_up_to_three(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#382: N=3 — two open entries under a cap of 3 still admit a third,
    and the third submit counts against the cap within the same pass."""
    import live_runner.internal_strategy_runner as runner_mod

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_entry_counts_by_symbol",
        lambda deployment_id, working_order_ids=None, broker_held_symbols=None: {"AAPL": 2},
    )
    deployment = _deployment(settings={"internal_max_open_per_symbol": 3})

    asyncio.run(
        runner.run_once(
            [deployment], {"acct-1": FakeAdapter()}, now=BASE + timedelta(seconds=70)
        )
    )

    assert len(sent) == 1

    # At the cap the next bar's entry is refused.
    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_entry_counts_by_symbol",
        lambda deployment_id, working_order_ids=None, broker_held_symbols=None: {"AAPL": 3},
    )
    later = BASE + timedelta(seconds=130)
    feed = _bars(count=31, last_open=BASE + timedelta(seconds=60))
    asyncio.run(
        runner.run_once(
            [deployment], {"acct-1": FakeAdapter(feed)}, now=later
        )
    )

    assert len(sent) == 1
    assert (str(deployment.id), "already_open:AAPL") in runner._reported


def test_max_open_per_symbol_above_engine_maximum_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#382: values above ``TRADE_ENGINE_MAX_POSITIONS`` fail closed — the
    engine itself cannot hold more positions than its maximum."""
    import live_runner.internal_strategy_runner as runner_mod

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_entry_counts_by_symbol",
        lambda deployment_id, working_order_ids=None, broker_held_symbols=None: {"AAPL": 5},
    )
    adapter = FakeAdapter()
    deployment = _deployment(settings={"internal_max_open_per_symbol": 99})

    _guard_pass(runner, [deployment], adapter, BASE + timedelta(seconds=70))

    assert sent == []
    assert adapter.calls != []
    assert (str(deployment.id), "open_position_cap") in runner._reported


@pytest.mark.parametrize("bad_cap", [0, -1, 1.5, True, "lots", None])
def test_max_open_per_symbol_invalid_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_cap: Any
) -> None:
    """#382: anything that is not an integer in 1..TRADE_ENGINE_MAX_POSITIONS
    disables entries while exits keep flowing."""

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_exit_and_entry_strategy))
    deployment = _deployment(settings={"internal_max_open_per_symbol": bad_cap})
    adapter = FakeAdapter()

    _guard_pass(runner, [deployment], adapter, BASE + timedelta(seconds=70))

    assert len(sent) == 1
    assert sent[0].metadata.get("exit_only") is True
    assert adapter.calls != []
    assert (str(deployment.id), "open_position_cap") in runner._reported


def _exit_only_strategy(df: pd.DataFrame, params: dict[str, Any]):
    entries = pd.Series(False, index=df.index)
    exits = pd.Series(False, index=df.index)
    exits.iloc[-1] = True
    return entries, exits, {}, []


def _lots(*signal_ids: str) -> list[dict[str, Any]]:
    return [
        {
            "signal_id": signal_id,
            "symbol": "AAPL",
            "action": "buy",
            "qty": 1.0,
            "timestamp": None,
            "broker_order_id": "",
        }
        for signal_id in signal_ids
    ]


def test_exit_fans_out_to_one_targeted_exit_per_lot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#382: with two filled lots open, a strategy exit emits one exit per
    lot, each naming the entry signal it closes — distinct idempotency keys
    so the broker orders cannot dedupe into one."""
    import live_runner.internal_strategy_runner as runner_mod

    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_entry_counts_by_symbol",
        lambda deployment_id, working_order_ids=None, broker_held_symbols=None: {"AAPL": 2},
    )
    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_position_lots",
        lambda deployment_id, symbol: _lots("entry-a", "entry-b"),
    )
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_exit_only_strategy))
    deployment = _deployment(settings={"internal_max_open_per_symbol": 2})

    asyncio.run(
        runner.run_once(
            [deployment], {"acct-1": FakeAdapter()}, now=BASE + timedelta(seconds=70)
        )
    )

    assert len(sent) == 2
    targets = {signal.metadata.get("exit_target_signal_id") for signal in sent}
    assert targets == {"entry-a", "entry-b"}
    keys = {signal.metadata["idempotency_key"] for signal in sent}
    assert len(keys) == 2
    for signal in sent:
        assert signal.metadata["signal_intent"] == "exit"
        assert signal.metadata["exit_only"] is True
        assert "internal_direction" not in signal.metadata


def test_exit_fans_out_to_three_lots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#382: N=3 — three open lots produce three targeted exits."""
    import live_runner.internal_strategy_runner as runner_mod

    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_entry_counts_by_symbol",
        lambda deployment_id, working_order_ids=None, broker_held_symbols=None: {"AAPL": 3},
    )
    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_position_lots",
        lambda deployment_id, symbol: _lots("e1", "e2", "e3"),
    )
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_exit_only_strategy))
    deployment = _deployment(settings={"internal_max_open_per_symbol": 3})

    asyncio.run(
        runner.run_once(
            [deployment], {"acct-1": FakeAdapter()}, now=BASE + timedelta(seconds=70)
        )
    )

    assert len(sent) == 3
    assert {
        signal.metadata.get("exit_target_signal_id") for signal in sent
    } == {"e1", "e2", "e3"}
    assert len({signal.metadata["idempotency_key"] for signal in sent}) == 3


def test_single_open_lot_exit_stays_untargeted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#382: one filled lot keeps the N=1 shape — a single untargeted exit
    with no ``exit_target_signal_id``."""
    import live_runner.internal_strategy_runner as runner_mod

    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_entry_counts_by_symbol",
        lambda deployment_id, working_order_ids=None, broker_held_symbols=None: {"AAPL": 1},
    )
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_exit_only_strategy))
    deployment = _deployment(settings={"internal_max_open_per_symbol": 2})

    asyncio.run(
        runner.run_once(
            [deployment], {"acct-1": FakeAdapter()}, now=BASE + timedelta(seconds=70)
        )
    )

    assert len(sent) == 1
    assert sent[0].metadata.get("exit_only") is True
    assert "exit_target_signal_id" not in sent[0].metadata


def test_unreadable_position_lots_fall_back_to_untargeted_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#382: when the lot ledger cannot be read the exit still goes out —
    untargeted, so a hedging broker fails closed on ambiguity rather than
    the runner guessing a target."""
    import live_runner.internal_strategy_runner as runner_mod

    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_entry_counts_by_symbol",
        lambda deployment_id, working_order_ids=None, broker_held_symbols=None: {"AAPL": 2},
    )

    def _boom(deployment_id, symbol):
        raise RuntimeError("lots locked")

    monkeypatch.setattr(
        runner_mod, "list_live_deployment_open_position_lots", _boom
    )
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_exit_only_strategy))
    deployment = _deployment(settings={"internal_max_open_per_symbol": 2})

    asyncio.run(
        runner.run_once(
            [deployment], {"acct-1": FakeAdapter()}, now=BASE + timedelta(seconds=70)
        )
    )

    assert len(sent) == 1
    assert sent[0].metadata.get("exit_only") is True
    assert "exit_target_signal_id" not in sent[0].metadata
    assert (str(deployment.id), "position_lots") in runner._reported


def test_restart_reemits_identical_targeted_exit_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#382: a fresh runner re-deriving the same lots emits the same per-lot
    exit keys, so the adapter's idempotency dedupe prevents double closes
    after a restart."""
    import live_runner.internal_strategy_runner as runner_mod

    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_entry_counts_by_symbol",
        lambda deployment_id, working_order_ids=None, broker_held_symbols=None: {"AAPL": 2},
    )
    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_position_lots",
        lambda deployment_id, symbol: _lots("entry-a", "entry-b"),
    )
    path = _strategy_file(tmp_path, META)
    deployment = _deployment(settings={"internal_max_open_per_symbol": 2})
    now = BASE + timedelta(seconds=70)

    sent_a, submit_a = _collect()
    sent_b, submit_b = _collect()
    for submit in (submit_a, submit_b):
        runner = _runner(submit, path=path, module=_module_with(_exit_only_strategy))
        asyncio.run(
            runner.run_once([deployment], {"acct-1": FakeAdapter()}, now=now)
        )

    keys_a = {
        (s.metadata["exit_target_signal_id"], s.metadata["idempotency_key"])
        for s in sent_a
    }
    keys_b = {
        (s.metadata["exit_target_signal_id"], s.metadata["idempotency_key"])
        for s in sent_b
    }
    assert len(keys_a) == 2
    assert keys_a == keys_b
    assert {target for target, _key in keys_a} == {"entry-a", "entry-b"}


def test_consecutive_bars_accumulate_independent_lots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#382 end-to-end at the runner level: three closed bars under a cap of
    3 each submit one entry — every entry is an independent lot with its own
    stop/TP and its own idempotency key."""
    import live_runner.internal_strategy_runner as runner_mod

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    deployment = _deployment(settings={"internal_max_open_per_symbol": 3})
    counts = iter([{}, {"AAPL": 1}, {"AAPL": 2}])
    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_entry_counts_by_symbol",
        lambda deployment_id, working_order_ids=None, broker_held_symbols=None: next(counts),
    )

    steps = (
        (70, BASE),
        (130, BASE + timedelta(seconds=60)),
        (190, BASE + timedelta(seconds=120)),
    )
    for offset, last_open in steps:
        feed = _bars(count=30 + offset // 60, last_open=last_open)
        asyncio.run(
            runner.run_once(
                [deployment],
                {"acct-1": FakeAdapter(feed)},
                now=BASE + timedelta(seconds=offset),
            )
        )

    assert len(sent) == 3
    keys = [signal.metadata["idempotency_key"] for signal in sent]
    assert len(set(keys)) == 3
    timestamps = [signal.metadata["signal_timestamp"] for signal in sent]
    assert len(set(timestamps)) == 3


def test_engine_position_cap_counts_same_pass_submits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bundle-39 blocker 4: open_entries is updated after each submit, so a
    pass cannot exceed TRADE_ENGINE_MAX_POSITIONS within itself."""
    import live_runner.internal_strategy_runner as runner_mod

    def strategy(df: pd.DataFrame, params: dict[str, Any]):
        # Signal on every symbol: the runner evaluates per symbol, and the
        # strategy sees the same frame shape for each.
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[-1] = True
        indicators = _indicators(
            sl_price=[95.0] * len(df),
            tp_price=[110.0] * len(df),
            direction=["LONG"] * len(df),
        )
        return entries, exits, indicators, []

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(strategy))
    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_entry_counts_by_symbol",
        lambda deployment_id, working_order_ids=None, broker_held_symbols=None: {
            "H1": 1, "H2": 1, "H3": 1, "H4": 1,
        },
    )
    symbols = ["N1", "N2", "N3"]
    deployment = _deployment(symbols=symbols)

    asyncio.run(
        runner.run_once(
            [deployment],
            {"acct-1": FakeAdapter()},
            now=BASE + timedelta(seconds=70),
        )
    )

    # 4 open + engine cap 5 -> exactly one of the three new entries submits.
    assert len(sent) == 1


def test_strategy_parameters_are_refused_at_load(tmp_path: Path) -> None:
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    deployment = _deployment(settings={"strategy_parameters": {"fast": 9}})
    adapter = FakeAdapter()

    _guard_pass(runner, [deployment], adapter, BASE + timedelta(seconds=70))

    assert sent == []
    assert adapter.calls == []
    assert (str(deployment.id), "deployment_config") in runner._reported


def test_signal_processor_config_is_refused(tmp_path: Path) -> None:
    """Processors are a Discord-pipeline concept; the internal path never runs
    one, so a deployment carrying processor config fails closed."""
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    deployment = _deployment(signal_config={"signal_processor": "rsi_reversal"})

    asyncio.run(
        runner.run_once([deployment], {"acct-1": FakeAdapter()}, now=BASE + timedelta(seconds=70))
    )

    assert sent == []


def test_bundle_engine_config_matches_legacy_inline_and_shared_builder(
    tmp_path: Path,
) -> None:
    """#556 pin: the live bundle's ``TradeEngine`` config is byte-identical to
    the pre-#556 inline ``BacktestConfig`` construction and to the shared
    ``EngineRunRequest`` -> ``BacktestConfig`` builder for the same inputs —
    routing the bundle's config build through the shared builder must not
    move a single field on the money path."""
    path = _strategy_file(tmp_path, META)
    _, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    deployment = _deployment()

    asyncio.run(
        runner.run_once(
            [deployment], {"acct-1": FakeAdapter()}, now=BASE + timedelta(seconds=70)
        )
    )

    bundle = runner._bundles[str(deployment.id)]
    parameters = resolve_strategy_parameters(path, None)
    legacy = BacktestConfig(
        strategy_name=deployment.strategy_name,
        symbols=["AAPL"],
        timeframe="1m",
        start_date="1970-01-01",
        end_date="2100-01-01",
        parameters=parameters,
    )
    shared = build_backtest_config(
        EngineRunRequest(
            engine_name="native",
            strategy_name=deployment.strategy_name,
            symbols=("AAPL",),
            timeframe="1m",
            start_date="1970-01-01",
            end_date="2100-01-01",
            parameters=parameters,
        )
    )
    assert bundle.engine.config.model_dump() == legacy.model_dump()
    assert bundle.engine.config.model_dump() == shared.model_dump()


def test_bundle_parameters_come_from_the_loaded_source(tmp_path: Path) -> None:
    """A file swapped right after the load must not change the defaults (#735)."""
    from shared.strategy_registry import load_strategy_module

    source = (
        "STRATEGY_META = {{'parameters': {{'lookback': {lookback}}}}}\n"
        "def generate_signals(df, params):\n"
        "    raise RuntimeError('not evaluated here')\n"
    )
    path = tmp_path / "swapped.py"
    path.write_text(source.format(lookback=1), encoding="utf-8")
    _, submit = _collect()
    runner = _runner(submit, path=path, module=None)

    def _load_then_swap(target, strategies_dir=None):
        module = load_strategy_module(target, tmp_path)
        path.write_text(source.format(lookback=99), encoding="utf-8")
        return module

    runner._load_module = _load_then_swap

    bundle = runner._bundle(_deployment(), "1m")

    assert bundle is not None
    assert bundle.engine.config.parameters["lookback"] == 1


def test_bundle_engine_config_pins_first_symbol_of_multi_symbol_deployment(
    tmp_path: Path,
) -> None:
    """#556 pin, multi-symbol: the bundle's ``TradeEngine`` is built for the
    deployment's first symbol only, exactly as the pre-#556 inline config was —
    passing every deployment symbol to the shared builder would change the
    engine config on the money path."""
    path = _strategy_file(tmp_path, META)
    _, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    deployment = _deployment(symbols=["AAPL", "MSFT"])

    asyncio.run(
        runner.run_once(
            [deployment], {"acct-1": FakeAdapter()}, now=BASE + timedelta(seconds=70)
        )
    )

    bundle = runner._bundles[str(deployment.id)]
    legacy = BacktestConfig(
        strategy_name=deployment.strategy_name,
        symbols=["AAPL"],
        timeframe="1m",
        start_date="1970-01-01",
        end_date="2100-01-01",
        parameters=resolve_strategy_parameters(path, None),
    )
    assert bundle.engine.config.symbols == ["AAPL"]
    assert bundle.engine.config.model_dump() == legacy.model_dump()


def test_nan_close_row_is_skipped(tmp_path: Path) -> None:
    """A NaN close on the signal bar must not become an order price."""
    frame = _bars(count=30, last_open=BASE)
    frame.loc[frame.index[-1], "close"] = float("nan")
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))

    asyncio.run(
        runner.run_once(
            [_deployment()], {"acct-1": FakeAdapter(frame)}, now=BASE + timedelta(seconds=70)
        )
    )

    assert sent == []


def test_consecutive_submit_failures_escalate_once(tmp_path: Path) -> None:
    """Three consecutive submission failures produce one escalation marker;
    the counter resets on success."""
    path = _strategy_file(tmp_path, META)
    deployment = _deployment()

    async def failing_submit(adapter: Any, dep: LiveDeploymentConfig, signal: TradeSignal) -> None:
        raise RuntimeError("broker down")

    runner = _runner(failing_submit, path=path, module=_module_with(_entry_strategy))
    for offset in (70, 130, 190):
        feed = _bars(count=30 + offset // 60, last_open=BASE + timedelta(seconds=offset - 10))
        asyncio.run(
            runner.run_once(
                [deployment], {"acct-1": FakeAdapter(feed)}, now=BASE + timedelta(seconds=offset)
            )
        )

    assert runner._submit_failures[(str(deployment.id), "AAPL")] == 3
    assert (str(deployment.id), "submit_failures:AAPL") in runner._reported


# ── Bundle 47: session overlap, entries-disabled exits, outcome escalation ──


def test_first_hour_bar_overlapping_session_open_is_evaluated(
    tmp_path: Path,
) -> None:
    """A 1h bar stamped 09:00 ET opens before the 09:30 NYSE open but its
    09:30-10:00 portion is regular-hours data. Session *overlap*, not bar
    open inside the session, decides actionability — the bar must trade."""
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    # Hourly bars; the newest opens 09:00 ET = 14:00 UTC and closes 10:00 ET.
    last_open = datetime(2026, 1, 5, 14, 0, tzinfo=timezone.utc)
    adapter = FakeAdapter(
        _bars(count=30, last_open=last_open, step_seconds=3600)
    )
    deployment = _deployment(timeframe="1h")
    # 10:01:30 ET — just after the bar's 10:00 ET close, inside the window.
    now = datetime(2026, 1, 5, 15, 1, 30, tzinfo=timezone.utc)

    asyncio.run(runner.run_once([deployment], {"acct-1": adapter}, now=now))

    assert len(sent) == 1
    assert sent[0].symbol == "AAPL"


def test_session_bound_frame_keeps_extended_hours_bars(tmp_path: Path) -> None:
    """Session logic gates actionability, not indicator input: the strategy
    sees every nominally closed feed bar — including pre-market bars the
    venue calendar would never open a position on — matching the unfiltered
    backtest dataset. A still-forming bar stays excluded."""
    seen: dict[str, pd.DataFrame] = {}

    def recording_strategy(df: pd.DataFrame, params: dict[str, Any]):
        seen["df"] = df.copy()
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        return entries, exits, {}, []

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(recording_strategy))
    # Hourly bars; the feed's newest bar opens 10:00 ET and is still forming.
    last_open = datetime(2026, 1, 5, 15, 0, tzinfo=timezone.utc)
    adapter = FakeAdapter(
        _bars(count=31, last_open=last_open, step_seconds=3600)
    )
    deployment = _deployment(timeframe="1h")
    # 10:30 ET: the 09:00-10:00 ET bar is the newest closed one.
    now = datetime(2026, 1, 5, 15, 30, tzinfo=timezone.utc)

    asyncio.run(runner.run_once([deployment], {"acct-1": adapter}, now=now))

    frame = seen["df"]
    stamps = [pd.Timestamp(ts) for ts in frame["timestamp"]]
    # The still-forming 10:00 ET bar is not in the strategy's input.
    assert stamps[-1] == pd.Timestamp("2026-01-05T14:00:00+00:00")
    # Pre-market bars (e.g. 04:00 ET = 09:00 UTC) are preserved for
    # indicator parity with the backtest dataset.
    assert pd.Timestamp("2026-01-05T09:00:00+00:00") in stamps
    assert sent == []


def _exit_and_entry_strategy(df: pd.DataFrame, params: dict[str, Any]):
    entries = pd.Series(False, index=df.index)
    exits = pd.Series(False, index=df.index)
    entries.iloc[-1] = True
    exits.iloc[-1] = True
    indicators = _indicators(
        sl_price=[95.0] * len(df),
        tp_price=[110.0] * len(df),
        direction=["LONG"] * len(df),
    )
    return entries, exits, indicators, []


def test_working_unfilled_entry_counts_against_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unfilled entry still working at the broker counts toward the cap;
    the adapter's working-order ids are what the ledger filters on."""
    import live_runner.internal_strategy_runner as runner_mod

    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_unfilled_entry_order_refs",
        lambda deployment_id: {"bo-1"},
    )
    seen_working: list[set[str]] = []

    def fake_counts(deployment_id, working_order_ids=None, broker_held_symbols=None):
        seen_working.append(set(working_order_ids or ()))
        return {"AAPL": 1}

    monkeypatch.setattr(
        runner_mod, "list_live_deployment_open_entry_counts_by_symbol", fake_counts
    )
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    adapter = FakeAdapter()
    adapter.working_ids = {"bo-1"}
    deployment = _deployment()

    _guard_pass(runner, [deployment], adapter, BASE + timedelta(seconds=70))

    assert seen_working == [{"bo-1"}]
    assert sent == []


def test_dead_unfilled_entry_does_not_block_reentry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A canceled/expired unfilled order is absent from the broker's working
    list, so the ledger counts nothing and the next entry submits."""
    import live_runner.internal_strategy_runner as runner_mod

    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_unfilled_entry_order_refs",
        lambda deployment_id: {"bo-dead"},
    )
    seen_working: list[set[str]] = []

    def fake_counts(deployment_id, working_order_ids=None, broker_held_symbols=None):
        seen_working.append(set(working_order_ids or ()))
        return {}

    monkeypatch.setattr(
        runner_mod, "list_live_deployment_open_entry_counts_by_symbol", fake_counts
    )
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    adapter = FakeAdapter()
    adapter.working_ids = set()
    deployment = _deployment()

    _guard_pass(runner, [deployment], adapter, BASE + timedelta(seconds=70))

    assert seen_working == [set()]
    assert len(sent) == 1


def test_filled_but_unbooked_entry_counts_via_broker_position(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bundle-50 blocker: an entry that is no longer working but whose fill
    is not yet booked must still count against the cap — the broker's
    non-zero position is the proof. Without it the N=1 cap would be
    exceeded on the next bar."""
    import live_runner.internal_strategy_runner as runner_mod

    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_unfilled_entry_order_refs",
        lambda deployment_id: {"bo-filled"},
    )
    seen_held: list[set[str] | None] = []

    def fake_counts(deployment_id, working_order_ids=None, broker_held_symbols=None):
        seen_held.append(
            set(broker_held_symbols) if broker_held_symbols is not None else None
        )
        return {"AAPL": 1}

    monkeypatch.setattr(
        runner_mod, "list_live_deployment_open_entry_counts_by_symbol", fake_counts
    )
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    adapter = FakeAdapter()
    adapter.working_ids = set()  # filled orders are not working
    adapter.positions = [{"symbol": "AAPL", "qty": 5.0}]
    deployment = _deployment()

    _guard_pass(runner, [deployment], adapter, BASE + timedelta(seconds=70))

    assert seen_held == [{"AAPL"}]
    assert sent == []


def test_broker_held_symbols_keeps_the_brokers_crypto_spelling(
    tmp_path: Path,
) -> None:
    """Bundle-51 blocker: Alpaca reports crypto positions as ``BTCUSD``; the
    runner hands that spelling to the ledger unchanged — the canonical
    ``crypto_pair_key`` match lives in
    ``list_live_deployment_open_entry_counts_by_symbol`` (pinned in
    test_open_entry_counts.py), so ``BTC/USD`` entries still match."""
    path = _strategy_file(tmp_path, META)
    _sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    adapter = FakeAdapter()
    adapter.positions = [{"symbol": "BTCUSD", "qty": 0.5}]
    deployment = _deployment()

    held = asyncio.run(runner._broker_held_symbols(adapter, deployment))

    assert held == {"BTCUSD"}


def test_position_row_without_qty_counts_as_held(
    tmp_path: Path,
) -> None:
    """A broker position row that states no ``qty`` is unreadable, not flat:
    it counts as held like the boolean/unparseable branches so the entry
    gate cannot read the book one position short (pre-mortem on #601)."""
    path = _strategy_file(tmp_path, META)
    _sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    adapter = FakeAdapter()
    adapter.positions = [{"symbol": "AAPL"}]
    deployment = _deployment()

    held = asyncio.run(runner._broker_held_symbols(adapter, deployment))

    assert held == {"AAPL"}


def test_non_dict_position_row_disables_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Should-fix: a position row that is not a dict is unreadable, not flat —
    entries fail closed, exits still flow."""
    import live_runner.internal_strategy_runner as runner_mod

    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_unfilled_entry_order_refs",
        lambda deployment_id: {"bo-1"},
    )
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_exit_and_entry_strategy))
    adapter = FakeAdapter()
    adapter.working_ids = set()
    adapter.positions = [{"symbol": "AAPL", "qty": 1.0}, "not-a-dict"]
    deployment = _deployment()

    _guard_pass(runner, [deployment], adapter, BASE + timedelta(seconds=70))

    assert len(sent) == 1
    assert sent[0].metadata.get("exit_only") is True
    assert (str(deployment.id), "broker_positions") in runner._reported


def test_none_positions_disable_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Should-fix: ``get_positions`` returning ``None`` is "unproven", not
    "flat" — entries fail closed."""
    import live_runner.internal_strategy_runner as runner_mod

    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_unfilled_entry_order_refs",
        lambda deployment_id: {"bo-1"},
    )
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_exit_and_entry_strategy))
    adapter = FakeAdapter()
    adapter.working_ids = set()

    async def _none_positions():
        return None

    adapter.get_positions = _none_positions
    deployment = _deployment()

    _guard_pass(runner, [deployment], adapter, BASE + timedelta(seconds=70))

    assert len(sent) == 1
    assert sent[0].metadata.get("exit_only") is True
    assert (str(deployment.id), "broker_positions") in runner._reported


def test_unreadable_positions_disable_entries_but_exits_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the broker's position list cannot be read, a not-working unfilled
    entry cannot be told from a filled one: entries fail closed, exits still
    go out."""
    import live_runner.internal_strategy_runner as runner_mod

    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_unfilled_entry_order_refs",
        lambda deployment_id: {"bo-1"},
    )
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_exit_and_entry_strategy))
    adapter = FakeAdapter()
    adapter.working_ids = set()
    adapter.positions_error = RuntimeError("positions endpoint down")
    deployment = _deployment()

    _guard_pass(runner, [deployment], adapter, BASE + timedelta(seconds=70))

    assert len(sent) == 1
    assert sent[0].metadata.get("exit_only") is True
    assert (str(deployment.id), "broker_positions") in runner._reported


def test_unreadable_unfilled_refs_still_evaluates_exits_and_later_deployments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bundle-50 blocker: the unfilled-entry refs read is a ledger read like
    the counts read — when it raises for one deployment, that deployment's
    exits still submit AND the next deployment in the snapshot is still
    evaluated (previously the exception left run_once entirely)."""
    import live_runner.internal_strategy_runner as runner_mod

    first, second = _deployment(), _deployment()

    def refs(deployment_id):
        if deployment_id == str(first.id):
            raise RuntimeError("ledger locked")
        return set()

    monkeypatch.setattr(
        runner_mod, "list_live_deployment_unfilled_entry_order_refs", refs
    )
    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_entry_counts_by_symbol",
        lambda deployment_id, working_order_ids=None, broker_held_symbols=None: {},
    )
    path = _strategy_file(tmp_path, META)
    sent: list[tuple[str, TradeSignal]] = []

    async def submit(adapter, deployment, signal, pre_submit=None):
        sent.append((str(deployment.id), signal))
        return "submitted"

    runner = _runner(submit, path=path, module=_module_with(_exit_and_entry_strategy))
    adapter = FakeAdapter()

    _guard_pass(runner, [first, second], adapter, BASE + timedelta(seconds=70))

    first_signals = [signal for dep_id, signal in sent if dep_id == str(first.id)]
    second_signals = [signal for dep_id, signal in sent if dep_id == str(second.id)]
    # First deployment: entries disabled, but its exit still went out.
    assert len(first_signals) == 1
    assert first_signals[0].metadata.get("exit_only") is True
    assert (str(first.id), "ledger") in runner._reported
    # Second deployment: evaluated normally — exit AND entry.
    assert len(second_signals) == 2
    assert any(not s.metadata.get("exit_only") for s in second_signals)


def test_unreadable_working_orders_disable_entries_but_exits_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the broker's working-order list cannot be read, unfilled entries
    cannot be told from dead ones: entries fail closed, exits still go out."""
    import live_runner.internal_strategy_runner as runner_mod

    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_unfilled_entry_order_refs",
        lambda deployment_id: {"bo-1"},
    )
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_exit_and_entry_strategy))
    adapter = FakeAdapter()  # working_ids=None -> working_order_ids raises
    deployment = _deployment()

    _guard_pass(runner, [deployment], adapter, BASE + timedelta(seconds=70))

    assert len(sent) == 1
    assert sent[0].metadata.get("exit_only") is True
    assert (str(deployment.id), "working_orders") in runner._reported


def test_unreadable_ledger_disables_entries_but_exits_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreadable entry-count ledger must not suppress exits: entries are
    disabled for the pass, the exit intent still submits."""
    import live_runner.internal_strategy_runner as runner_mod

    def _boom(deployment_id, working_order_ids=None, broker_held_symbols=None):
        raise RuntimeError("ledger locked")

    monkeypatch.setattr(
        runner_mod, "list_live_deployment_open_entry_counts_by_symbol", _boom
    )
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_exit_and_entry_strategy))
    deployment = _deployment()

    asyncio.run(
        runner.run_once(
            [deployment], {"acct-1": FakeAdapter()}, now=BASE + timedelta(seconds=70)
        )
    )

    assert len(sent) == 1
    assert sent[0].metadata.get("exit_only") is True
    assert (str(deployment.id), "ledger") in runner._reported


def test_cap_refusal_still_allows_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cap the runner cannot honor disables entries only — an exit signal
    on the same bar still reaches the submit chokepoint."""
    import live_runner.internal_strategy_runner as runner_mod

    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_entry_counts_by_symbol",
        lambda deployment_id, working_order_ids=None, broker_held_symbols=None: {},
    )
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_exit_and_entry_strategy))
    deployment = _deployment(settings={"internal_max_open_per_symbol": 0})

    asyncio.run(
        runner.run_once(
            [deployment], {"acct-1": FakeAdapter()}, now=BASE + timedelta(seconds=70)
        )
    )

    assert len(sent) == 1
    assert sent[0].metadata.get("exit_only") is True
    assert (str(deployment.id), "open_position_cap") in runner._reported


def test_refused_submit_outcome_counts_toward_escalation(tmp_path: Path) -> None:
    """A normal refusal is not an exception, but the signal still never
    reached the broker — three in a row must escalate like failures do."""
    path = _strategy_file(tmp_path, META)
    deployment = _deployment()

    async def refusing_submit(
        adapter: Any, dep: LiveDeploymentConfig, signal: TradeSignal
    ) -> str:
        return "refused"

    runner = _runner(refusing_submit, path=path, module=_module_with(_entry_strategy))
    for offset in (70, 130, 190):
        feed = _bars(count=30 + offset // 60, last_open=BASE + timedelta(seconds=offset - 10))
        asyncio.run(
            runner.run_once(
                [deployment], {"acct-1": FakeAdapter(feed)}, now=BASE + timedelta(seconds=offset)
            )
        )

    assert runner._submit_failures[(str(deployment.id), "AAPL")] == 3
    assert (str(deployment.id), "submit_failures:AAPL") in runner._reported


def test_same_bar_entry_and_exit_have_distinct_idempotency_keys(
    tmp_path: Path,
) -> None:
    """An exit and an entry emitted on the same bar must never collide on
    the producer-stable idempotency key — the ``kind`` component differs."""
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_exit_and_entry_strategy))
    deployment = _deployment()

    asyncio.run(
        runner.run_once(
            [deployment], {"acct-1": FakeAdapter()}, now=BASE + timedelta(seconds=70)
        )
    )

    assert len(sent) == 2
    keys = {signal.metadata["idempotency_key"] for signal in sent}
    assert len(keys) == 2


def test_run_daemon_creates_and_cancels_internal_strategy_task(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``run_daemon`` must own the internal strategy loop like every other
    long-running task: created with the deployment snapshot and cancelled
    (awaited) on shutdown."""
    import live_runner.daemon as daemon
    import live_runner.daemon_supervisor as daemon_supervisor

    events: list[str] = []

    class _Scheduler:
        async def start(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    async def _boom(*_args: Any, **_kwargs: Any) -> None:
        await asyncio.sleep(0.01)
        raise RuntimeError("sync boom")

    async def _noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _internal_loop(*_args: Any, **_kwargs: Any) -> None:
        events.append("started")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            events.append("cancelled")
            raise

    monkeypatch.setattr(
        daemon, "_recover_failed_services", lambda *_a, **_k: []
    )
    monkeypatch.setattr(daemon, "_recover_failed_services", lambda: [])
    monkeypatch.setattr(daemon, "ServiceScheduler", lambda: _Scheduler())
    monkeypatch.setattr(daemon, "LiveTrailingStopManager", lambda **_kwargs: object())
    monkeypatch.setattr(daemon, "sync_deployments_loop", _boom)
    monkeypatch.setattr(daemon_supervisor, "sync_services_loop", _noop)
    monkeypatch.setattr(daemon, "_poll_balances", _noop)
    monkeypatch.setattr(daemon, "run_trailing_stops_loop", _noop)
    monkeypatch.setattr(daemon, "_backfill_commissions_loop", _noop)
    monkeypatch.setattr(daemon, "run_broker_reconciliation_loop", _noop)
    monkeypatch.setattr(daemon, "run_internal_strategy_loop", _internal_loop)

    with pytest.raises(RuntimeError, match="sync boom"):
        asyncio.run(daemon.run_daemon(accounts_env=tmp_path / "accounts.env"))

    assert events == ["started", "cancelled"]


# ── #382: multi-lot cap refusals and entry-order retirement ──────────────────


class _AlpacaFakeAdapter(FakeAdapter):
    """Name carries 'alpaca' so ``_adapter_calendar_source`` routes it."""


def test_multi_lot_cap_is_refused_on_alpaca(tmp_path: Path) -> None:
    """#382 maintainer default: ``internal_max_open_per_symbol > 1`` is
    refused on Alpaca until #350 - a netted book cannot prove a per-lot
    exit against bracket-leg reservations. Entries disable, exits flow."""
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    deployment = _deployment(settings={"internal_max_open_per_symbol": 2})

    asyncio.run(
        runner.run_once(
            [deployment],
            {"acct-1": _AlpacaFakeAdapter()},
            now=BASE + timedelta(seconds=70),
        )
    )

    assert sent == []
    assert (str(deployment.id), "open_position_cap") in runner._reported


def test_strategy_exit_cancels_working_entry_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#382 maintainer default: a strategy exit retires this deployment's
    still-working entry orders for the symbol before the exits go out, so
    a late fill cannot open a lot past the close."""
    import live_runner.internal_strategy_runner as runner_mod
    from live_runner.base_adapter import ControlOutcome

    cancelled: list[tuple[set[str], str]] = []

    class _CancellingAdapter(FakeAdapter):
        async def cancel_orders(self, order_refs, *, symbol):
            cancelled.append((set(order_refs), symbol))
            return ControlOutcome(completed=len(order_refs))

    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_unfilled_entry_order_refs",
        lambda deployment_id, symbol=None: {"sig-open", "bo-open"},
    )
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_exit_only_strategy))
    deployment = _deployment()

    asyncio.run(
        runner.run_once(
            [deployment],
            {"acct-1": _CancellingAdapter()},
            now=BASE + timedelta(seconds=70),
        )
    )

    assert cancelled == [({"sig-open", "bo-open"}, "AAPL")]
    assert len(sent) == 1
    assert sent[0].metadata["signal_intent"] == "exit"


def _run_exit_with_entry_refs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    adapter: FakeAdapter,
    refs: Any,
) -> tuple[list[Any], Any]:
    """Run one exit-bar evaluation for a deployment whose still-working
    entry orders are ``refs`` (a set, or a callable standing in for the
    ledger read). Returns (submitted signals, deployment)."""
    import logging

    import live_runner.internal_strategy_runner as runner_mod

    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_unfilled_entry_order_refs",
        refs if callable(refs) else lambda deployment_id, symbol=None: refs,
    )
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_exit_only_strategy))
    deployment = _deployment()
    with caplog.at_level(logging.ERROR):
        _guard_pass(runner, [deployment], adapter, BASE + timedelta(seconds=70))
    return sent, deployment


def _cancel_outcome_adapter(outcome: Any) -> FakeAdapter:
    class _OutcomeAdapter(FakeAdapter):
        async def cancel_orders(self, order_refs, *, symbol):
            return outcome

    return _OutcomeAdapter()


def _entry_cancel_record(caplog: pytest.LogCaptureFixture, fragment: str) -> Any:
    return next(r for r in caplog.records if fragment in r.getMessage())


def test_strategy_exit_survives_a_failed_entry_cancel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Best-effort: a cancel that raises is reported and the exit
    still goes out - refusing to exit would leave the lots exposed."""
    import logging

    class _BrokenCancelAdapter(FakeAdapter):
        async def cancel_orders(self, order_refs, *, symbol):
            raise RuntimeError("broker refused")

    sent, _deployment = _run_exit_with_entry_refs(
        tmp_path, monkeypatch, caplog, _BrokenCancelAdapter(), {"sig-open"}
    )

    assert len(sent) == 1
    assert sent[0].metadata["signal_intent"] == "exit"
    record = _entry_cancel_record(caplog, "could not cancel the deployment's")
    assert record.levelno == logging.ERROR
    assert record.data["refs"] == ["sig-open"]


def test_strategy_exit_reports_an_unknown_entry_cancel_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An unclassifiable cancel answer is ``unknown``, not done: the ERROR
    must name it alongside unidentified/failed/pending_cancel so a
    possibly-working entry order is never silently left resting past the
    exit."""
    import logging

    from live_runner.base_adapter import ControlOutcome

    sent, _deployment = _run_exit_with_entry_refs(
        tmp_path,
        monkeypatch,
        caplog,
        _cancel_outcome_adapter(
            ControlOutcome(completed=1, unknown=("sig-open",))
        ),
        {"sig-open", "bo-open"},
    )

    assert len(sent) == 1
    record = _entry_cancel_record(caplog, "uncancelled")
    assert record.levelno == logging.ERROR
    assert record.data["unknown"] == ["sig-open"]


def test_strategy_exit_with_no_working_entries_skips_cancel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No unfilled entry refs means no broker call at all: the cancel path
    must not manufacture work (or touch protections) out of an empty set."""
    calls: list = []

    class _RecordingAdapter(FakeAdapter):
        async def cancel_orders(self, order_refs, *, symbol):
            calls.append((set(order_refs), symbol))
            from live_runner.base_adapter import ControlOutcome

            return ControlOutcome(completed=0)

    sent, _deployment = _run_exit_with_entry_refs(
        tmp_path, monkeypatch, caplog, _RecordingAdapter(), set()
    )

    assert calls == []
    assert len(sent) == 1


def test_entry_cancel_refs_read_failure_is_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An exit that cannot even list the still-working entry orders must
    alert: a possibly-live entry can fill after the close. WARNING never
    reaches the ops sink, so the report is ERROR."""
    import logging

    def _unreadable(deployment_id: str, symbol: str | None = None) -> set[str]:
        raise RuntimeError("ledger unreadable")

    sent, deployment = _run_exit_with_entry_refs(
        tmp_path, monkeypatch, caplog, FakeAdapter(), _unreadable
    )

    assert len(sent) == 1
    assert sent[0].metadata["signal_intent"] == "exit"
    record = _entry_cancel_record(caplog, "cannot prove which entry orders")
    assert record.levelno == logging.ERROR
    assert record.data["error"] == "ledger unreadable"
    assert record.data["deployment_id"] == str(deployment.id)
    assert record.data["symbol"] == "AAPL"


def test_entry_cancel_raise_is_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A cancel_orders call that raises leaves named entry orders possibly
    working past the exit - ERROR so the ops sink pages."""
    import logging

    class _BrokenCancelAdapter(FakeAdapter):
        async def cancel_orders(self, order_refs, *, symbol):
            raise RuntimeError("broker refused")

    sent, deployment = _run_exit_with_entry_refs(
        tmp_path, monkeypatch, caplog, _BrokenCancelAdapter(), {"sig-open"}
    )

    assert len(sent) == 1
    assert sent[0].metadata["signal_intent"] == "exit"
    record = _entry_cancel_record(caplog, "could not cancel the deployment's")
    assert record.levelno == logging.ERROR
    assert record.data["refs"] == ["sig-open"]
    assert record.data["error"] == "broker refused"
    assert record.data["deployment_id"] == str(deployment.id)
    assert record.data["symbol"] == "AAPL"


def test_uncancelled_entry_orders_outcome_is_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A cancel outcome with failed refs leaves named entry orders
    possibly working past the exit - ERROR so the ops sink pages."""
    import logging

    from live_runner.base_adapter import ControlOutcome

    sent, _deployment = _run_exit_with_entry_refs(
        tmp_path,
        monkeypatch,
        caplog,
        _cancel_outcome_adapter(
            ControlOutcome(completed=1, failed=("sig-open",))
        ),
        {"sig-open"},
    )

    assert len(sent) == 1
    assert sent[0].metadata["signal_intent"] == "exit"
    record = _entry_cancel_record(caplog, "left working entry orders uncancelled")
    assert record.levelno == logging.ERROR
    assert record.data["unidentified"] == []
    assert record.data["failed"] == ["sig-open"]
    assert record.data["pending_cancel"] == []
    assert record.data["unknown"] == []


def test_unidentified_entry_orders_outcome_is_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The ``unidentified`` bucket is a distinct failure mode - orders the
    broker sees but cannot address - and must reach the alert payload too."""
    import logging

    from live_runner.base_adapter import ControlOutcome

    sent, _deployment = _run_exit_with_entry_refs(
        tmp_path,
        monkeypatch,
        caplog,
        _cancel_outcome_adapter(
            ControlOutcome(completed=0, unidentified=("sig-x",))
        ),
        {"sig-x"},
    )

    assert len(sent) == 1
    assert sent[0].metadata["signal_intent"] == "exit"
    record = _entry_cancel_record(caplog, "left working entry orders uncancelled")
    assert record.levelno == logging.ERROR
    assert record.data["unidentified"] == ["sig-x"]
    assert record.data["failed"] == []


def test_pending_cancel_entry_orders_outcome_is_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A ``pending_cancel`` ref is a cancel the broker accepted but has not
    settled: it can still fill in a cancel/fill race after the exit, so it
    must alert exactly like an outright failure."""
    import logging

    from live_runner.base_adapter import ControlOutcome

    sent, _deployment = _run_exit_with_entry_refs(
        tmp_path,
        monkeypatch,
        caplog,
        _cancel_outcome_adapter(
            ControlOutcome(completed=1, pending_cancel=("sig-open",))
        ),
        {"sig-open"},
    )

    assert len(sent) == 1
    assert sent[0].metadata["signal_intent"] == "exit"
    record = _entry_cancel_record(caplog, "left working entry orders uncancelled")
    assert record.levelno == logging.ERROR
    assert record.data["pending_cancel"] == ["sig-open"]
    assert record.data["failed"] == []


def test_unknown_entry_orders_outcome_is_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An ``unknown`` ref is an answer the broker gave but the client could
    not classify: the cancel may or may not have landed, so it must alert
    exactly like a failure - the order may still be working past the
    exit."""
    import logging

    from live_runner.base_adapter import ControlOutcome

    sent, _deployment = _run_exit_with_entry_refs(
        tmp_path,
        monkeypatch,
        caplog,
        _cancel_outcome_adapter(
            ControlOutcome(completed=1, unknown=("sig-open",))
        ),
        {"sig-open"},
    )

    assert len(sent) == 1
    assert sent[0].metadata["signal_intent"] == "exit"
    record = _entry_cancel_record(caplog, "left working entry orders uncancelled")
    assert record.levelno == logging.ERROR
    assert record.data["unknown"] == ["sig-open"]
    assert record.data["failed"] == []


def test_control_outcome_outstanding_covers_every_unresolved_bucket() -> None:
    """``outstanding`` is the alert predicate: it must be true for every
    bucket a ref can be left in - including ``pending_cancel``, which
    ``complete`` deliberately tolerates - and false only when nothing is
    left unresolved."""
    from live_runner.base_adapter import ControlOutcome

    assert ControlOutcome(completed=1).outstanding is False
    assert ControlOutcome(completed=1, pending_cancel=("o-1",)).complete is True
    assert ControlOutcome(completed=1, pending_cancel=("o-1",)).outstanding is True
    assert ControlOutcome(completed=1, unknown=("o-2",)).outstanding is True
    assert ControlOutcome(completed=1, failed=("o-3",)).outstanding is True
    assert ControlOutcome(completed=1, unidentified=("o-4",)).outstanding is True
    # ``unmatched`` is "already gone", never outstanding: it must not block a
    # STOPPED stamp or a kill-switch sweep (#562, Opus bundle 129 B2).
    assert ControlOutcome(unmatched=("o-5",)).complete is True
    assert ControlOutcome(unmatched=("o-5",)).outstanding is False
    # ``executed`` is neutral too: the lot exists and is handled as a
    # position; only the runner's retirement proof reads it (bundle 131 D1).
    assert ControlOutcome(completed=1, executed=("o-6",)).complete is True
    assert ControlOutcome(completed=1, executed=("o-6",)).outstanding is False


def test_entry_cancel_refs_read_alerts_on_every_incident(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Each exit that cannot even list the still-working entry orders is its
    own incident: the ERROR must fire every time, not once per
    deployment+symbol for the daemon's lifetime."""
    import logging

    import live_runner.internal_strategy_runner as runner_mod

    def _unreadable(deployment_id: str, symbol: str | None = None) -> set[str]:
        raise RuntimeError("ledger unreadable")

    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_unfilled_entry_order_refs",
        _unreadable,
    )
    path = _strategy_file(tmp_path, META)
    _sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_exit_only_strategy))
    deployment = _deployment()

    with caplog.at_level(logging.ERROR):
        asyncio.run(
            runner._cancel_working_entry_orders(FakeAdapter(), deployment, "AAPL")
        )
        asyncio.run(
            runner._cancel_working_entry_orders(FakeAdapter(), deployment, "AAPL")
        )

    records = [
        r
        for r in caplog.records
        if "cannot prove which entry orders" in r.getMessage()
    ]
    assert len(records) == 2
    assert all(r.levelno == logging.ERROR for r in records)


def test_entry_cancel_raise_alerts_on_every_incident(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Each exit whose ``cancel_orders`` call raises is its own incident:
    the ERROR must fire every time, not once per deployment+symbol for the
    daemon's lifetime."""
    import logging

    import live_runner.internal_strategy_runner as runner_mod

    class _BrokenCancelAdapter(FakeAdapter):
        async def cancel_orders(self, order_refs, *, symbol):
            raise RuntimeError("broker refused")

    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_unfilled_entry_order_refs",
        lambda deployment_id, symbol=None: {"sig-open"},
    )
    path = _strategy_file(tmp_path, META)
    _sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_exit_only_strategy))
    deployment = _deployment()
    adapter = _BrokenCancelAdapter()

    with caplog.at_level(logging.ERROR):
        asyncio.run(
            runner._cancel_working_entry_orders(adapter, deployment, "AAPL")
        )
        asyncio.run(
            runner._cancel_working_entry_orders(adapter, deployment, "AAPL")
        )

    records = [
        r
        for r in caplog.records
        if "could not cancel the deployment's" in r.getMessage()
    ]
    assert len(records) == 2
    assert all(r.levelno == logging.ERROR for r in records)
    assert all(r.data["refs"] == ["sig-open"] for r in records)


def test_uncancelled_entry_cancel_alerts_on_every_incident(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Each exit that leaves entry orders uncancelled is its own incident:
    the ERROR must fire every time - the ops sink already dedupes identical
    alerts - not once per deployment+symbol for the daemon's lifetime."""
    import logging

    import live_runner.internal_strategy_runner as runner_mod
    from live_runner.base_adapter import ControlOutcome

    refs = iter(({"sig-open-1"}, {"sig-open-2"}))

    class _FailingCancelAdapter(FakeAdapter):
        async def cancel_orders(self, order_refs, *, symbol):
            return ControlOutcome(completed=0, failed=tuple(sorted(order_refs)))

    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_unfilled_entry_order_refs",
        lambda deployment_id, symbol=None: next(refs),
    )
    path = _strategy_file(tmp_path, META)
    _sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_exit_only_strategy))
    deployment = _deployment()
    adapter = _FailingCancelAdapter()

    with caplog.at_level(logging.ERROR):
        asyncio.run(
            runner._cancel_working_entry_orders(adapter, deployment, "AAPL")
        )
        asyncio.run(
            runner._cancel_working_entry_orders(adapter, deployment, "AAPL")
        )

    records = [
        r
        for r in caplog.records
        if "left working entry orders uncancelled" in r.getMessage()
    ]
    assert [r.data["failed"] for r in records] == [
        ["sig-open-1"],
        ["sig-open-2"],
    ]
    assert all(r.levelno == logging.ERROR for r in records)


def test_successful_entry_cancel_emits_no_uncancelled_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A fully clean ``ControlOutcome`` must stay silent: logging ERROR on
    every successful cancel would page the ops sink for non-events."""
    from live_runner.base_adapter import ControlOutcome

    sent, _deployment = _run_exit_with_entry_refs(
        tmp_path,
        monkeypatch,
        caplog,
        _cancel_outcome_adapter(ControlOutcome(completed=1)),
        {"sig-open"},
    )

    assert len(sent) == 1
    assert sent[0].metadata["signal_intent"] == "exit"
    assert not [
        r
        for r in caplog.records
        if "left working entry orders uncancelled" in r.getMessage()
    ]


def _entry_cancel_gate_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    events: list[str],
    gate: Any,
) -> tuple[InternalStrategyRunner, LiveDeploymentConfig, FakeAdapter]:
    """Shared wiring for the entry-order-cancel mutation-gate tests: one
    still-working entry ref, a runner on ``_exit_only_strategy`` built with
    ``mutation_gate``, and an adapter recording ``cancel_orders`` calls."""
    import live_runner.internal_strategy_runner as runner_mod
    from live_runner.base_adapter import ControlOutcome

    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_unfilled_entry_order_refs",
        lambda deployment_id, symbol=None: {"sig-open"},
    )
    path = _strategy_file(tmp_path, META)
    _sent, submit = _collect()
    runner = _runner(
        submit,
        path=path,
        module=_module_with(_exit_only_strategy),
        mutation_gate=gate,
    )

    class _RecordingCancelAdapter(FakeAdapter):
        async def cancel_orders(self, order_refs, *, symbol):
            events.append("cancel_orders")
            return ControlOutcome(completed=1)

    return runner, _deployment(), _RecordingCancelAdapter()


@pytest.mark.parametrize("admit", [True, False], ids=["admitted", "refused"])
def test_entry_order_cancel_runs_inside_the_mutation_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    admit: bool,
) -> None:
    """The pre-exit cancel of still-working entry orders is a broker mutation:
    it must sit inside the shutdown ledger gate for the whole broker call, so
    the drain waits for it instead of cancelling mid-request. Before the fix
    the call ran under only the account placement lock and a shutdown could
    cut the cancel out from under the broker.

    ``admitted`` pins the ordering (gate entered, then ``cancel_orders``, then
    gate exited); ``refused`` pins that a shutdown-requested gate verdict
    skips the cancel entirely - the exit itself still goes out through the
    submission chokepoint's own gate, the cancel is best-effort by contract.
    """
    import contextlib
    import logging

    events: list[str] = []

    @contextlib.asynccontextmanager
    async def _gate():
        events.append("gate-enter")
        yield admit
        events.append("gate-exit")

    runner, deployment, adapter = _entry_cancel_gate_harness(
        tmp_path, monkeypatch, events, _gate
    )

    asyncio.run(runner._cancel_working_entry_orders(adapter, deployment, "AAPL"))

    expected = (
        ["gate-enter", "cancel_orders", "gate-exit"]
        if admit
        else ["gate-enter", "gate-exit"]
    )
    assert events == expected

    skipped = [
        r
        for r in caplog.records
        if "skipped cancelling" in r.getMessage()
    ]
    if admit:
        assert not skipped
    else:
        # A refused cancel leaves the refs resting at the broker - that must
        # be on the record, or a late fill opens a lot nothing accounts for.
        assert len(skipped) == 1
        assert skipped[0].levelno == logging.WARNING


def test_run_internal_strategy_loop_forwards_the_mutation_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The loop's default runner construction must pass the shutdown-ledger
    gate through: dropping ``mutation_gate=`` here would leave the pre-exit
    entry-order cancel ungated on the daemon's real path even though every
    call-site test stays green."""
    import live_runner.internal_strategy_runner as runner_mod

    captured: dict[str, Any] = {}

    class _SpyRunner:
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)

        async def run_once(self, *_args: Any) -> None:
            return None

    monkeypatch.setattr(runner_mod, "InternalStrategyRunner", _SpyRunner)

    gate: Any = object()

    async def _drive() -> None:
        task = asyncio.create_task(
            runner_mod.run_internal_strategy_loop(
                current_deployments=lambda: [],
                eligible_adapters=lambda: {},
                submit_signal=lambda *_a, **_k: None,
                interval_seconds=0,
                mutation_gate=gate,
            )
        )
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_drive())
    assert captured["mutation_gate"] is gate


@pytest.mark.parametrize("admit", [True, False], ids=["admitted", "refused"])
@pytest.mark.parametrize(
    "cancel_path",
    ["expiry", "paused_sweep", "orphan_sweep"],
    ids=["expiry", "paused-sweep", "orphan-sweep"],
)
def test_pending_entry_cancels_run_inside_the_mutation_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    admit: bool,
    cancel_path: str,
) -> None:
    """#562's pending-entry cancels are broker mutations too: expiry and the
    unmanaged/orphan sweeps must sit inside the shutdown ledger gate exactly
    like the pre-exit entry-order cancel (#624). A shutdown-requested verdict
    must skip ``adapter.cancel_orders`` entirely - the refs keep resting
    until the next start - while an admitted cancel registers on the ledger
    for the whole broker call. The supersede hook is NOT covered here: it
    runs inside the daemon's submission section, already on the ledger."""
    import contextlib
    import logging

    events: list[str] = []

    @contextlib.asynccontextmanager
    async def _gate():
        events.append("gate-enter")
        yield admit
        events.append("gate-exit")

    resting = _pending_order(
        metadata={
            "pending_entry_order_type": "stop",
            "pending_entry_level": 105.0,
            "pending_entry_expiry_time": "2020-01-01T00:00:00+00:00",
            # Without a readable quantity the sweeps rightly log an ERROR (#605).
            "qty": 5.0,
        }
    )
    _patch_pending_ledger(monkeypatch, [resting])
    adapter = _resting_adapter([resting])
    original_cancel = adapter.cancel_orders

    async def _recording_cancel(order_refs: Any, *, symbol: str) -> Any:
        events.append("cancel_orders")
        return await original_cancel(order_refs, symbol=symbol)

    adapter.cancel_orders = _recording_cancel  # type: ignore[method-assign]

    path = _strategy_file(tmp_path, META)
    _sent, submit = _collect()
    runner = _runner(
        submit,
        path=path,
        module=_module_with(_entry_strategy),
        mutation_gate=_gate,
    )
    deployment = _deployment()

    with caplog.at_level(logging.WARNING):
        if cancel_path == "expiry":
            result = asyncio.run(
                runner._expire_pending_entries(
                    adapter,
                    deployment,
                    "AAPL",
                    moment=BASE,
                    bar_seconds=60,
                    orders=[resting],
                )
            )
        elif cancel_path == "paused_sweep":
            result = asyncio.run(
                runner._sweep_paused_pending_entries(
                    adapter, deployment, reason="paused"
                )
            )
        else:
            # No configured symbols: every ledger row is orphaned.
            result = asyncio.run(
                runner._sweep_orphaned_pending_entries(adapter, deployment, [])
            )

    expected = (
        ["gate-enter", "cancel_orders", "gate-exit"]
        if admit
        else ["gate-enter", "gate-exit"]
    )
    assert events == expected
    if admit:
        assert adapter.cancelled == [({"old-sig", "old-bo"}, "AAPL")]
        assert not [
            r for r in caplog.records if "shutdown was requested" in r.getMessage()
        ]
    else:
        # The cancel never reached the broker and nothing was marked
        # cancelled: the refs keep resting until the next start, and that
        # refusal must be on the record. Each path reports "nothing
        # retired" its own way - an empty retired set, a not-clean sweep
        # verdict, a silent orphan pass - and none may log a retry-next-pass
        # ERROR for a pass shutdown will never let happen.
        assert result == {"expiry": set(), "paused_sweep": False, "orphan_sweep": None}[
            cancel_path
        ]
        assert adapter.cancelled == []
        skipped = [
            r
            for r in caplog.records
            if "shutdown was requested" in r.getMessage()
        ]
        assert len(skipped) == 1
        assert skipped[0].levelno == logging.WARNING
        assert not [
            r for r in caplog.records if r.levelno >= logging.ERROR
        ], "a refused cancel is not a failed sweep: no ERROR may be logged"


@pytest.mark.parametrize(
    "cancel_path",
    ["expiry", "paused_sweep", "orphan_sweep"],
    ids=["expiry", "paused-sweep", "orphan-sweep"],
)
def test_pending_entry_cancel_gate_verdict_is_read_after_the_account_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    cancel_path: str,
) -> None:
    """A shutdown requested while a pending-entry cancel queues on the
    account lock must still refuse it: the gate verdict is read after the
    lock is held, so it cannot go stale across the wait - the same ordering
    ``test_entry_cancel_gate_verdict_is_read_after_the_account_lock`` pins
    for ``_cancel_working_entry_orders``, here for the expiry and both
    unmanaged/orphan sweep paths."""
    import contextlib
    import logging

    from live_runner.account_order_lock import account_order_placement

    events: list[str] = []
    admitted = True

    @contextlib.asynccontextmanager
    async def _gate():
        events.append("gate-enter")
        yield admitted
        events.append("gate-exit")

    resting = _pending_order(
        metadata={
            "pending_entry_order_type": "stop",
            "pending_entry_level": 105.0,
            "pending_entry_expiry_time": "2020-01-01T00:00:00+00:00",
        }
    )
    _patch_pending_ledger(monkeypatch, [resting])
    adapter = _resting_adapter([resting])

    path = _strategy_file(tmp_path, META)
    _sent, submit = _collect()
    runner = _runner(
        submit,
        path=path,
        module=_module_with(_entry_strategy),
        mutation_gate=_gate,
    )
    deployment = _deployment()

    async def _drive() -> Any:
        if cancel_path == "expiry":
            return await runner._expire_pending_entries(
                adapter,
                deployment,
                "AAPL",
                moment=BASE,
                bar_seconds=60,
                orders=[resting],
            )
        if cancel_path == "paused_sweep":
            return await runner._sweep_paused_pending_entries(
                adapter, deployment, reason="paused"
            )
        return await runner._sweep_orphaned_pending_entries(adapter, deployment, [])

    async def scenario() -> Any:
        nonlocal admitted
        async with account_order_placement(str(deployment.account_id)):
            task = asyncio.create_task(_drive())
            await asyncio.sleep(0.05)
            assert not task.done()
            # Still queued on the lock (or in its pre-lock reads): the gate
            # must not have been entered yet - its verdict has to be read
            # after the wait, not before.
            assert events == []
            admitted = False  # shutdown lands during the lock wait
        return await asyncio.wait_for(task, timeout=5)

    with caplog.at_level(logging.WARNING):
        result = asyncio.run(scenario())

    assert events == ["gate-enter", "gate-exit"]
    assert adapter.cancelled == []
    assert result == {"expiry": set(), "paused_sweep": False, "orphan_sweep": None}[
        cancel_path
    ]
    skipped = [
        r
        for r in caplog.records
        if "shutdown was requested" in r.getMessage()
    ]
    assert len(skipped) == 1
    assert skipped[0].levelno == logging.WARNING


class _CTraderFakeAdapter(FakeAdapter):
    """Name carries 'ctrader' so ``_adapter_calendar_source`` routes it."""

    def __init__(self, *args: Any, acct_type: Any = "hedged", **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._acct_type = acct_type

    async def account_type(self) -> Any:
        if isinstance(self._acct_type, Exception):
            raise self._acct_type
        return self._acct_type


def test_multi_lot_cap_is_refused_on_netted_ctrader(tmp_path: Path) -> None:
    """#382 maintainer decision: ``internal_max_open_per_symbol > 1`` is
    refused on cTrader accounts that cannot prove they hedge - a netted
    book merges several entries into one position whose per-lot exit cannot
    be sized safely. Entries disable, exits flow."""
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    deployment = _deployment(settings={"internal_max_open_per_symbol": 2})

    asyncio.run(
        runner.run_once(
            [deployment],
            {"acct-1": _CTraderFakeAdapter(acct_type="netted")},
            now=BASE + timedelta(seconds=70),
        )
    )

    assert sent == []
    assert (str(deployment.id), "open_position_cap") in runner._reported


def test_multi_lot_cap_is_refused_when_ctrader_account_type_unreadable(
    tmp_path: Path,
) -> None:
    """Fail closed: an account type the adapter cannot prove is treated as
    not-hedging, so the cap is refused rather than guessed."""
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    deployment = _deployment(settings={"internal_max_open_per_symbol": 2})

    asyncio.run(
        runner.run_once(
            [deployment],
            {"acct-1": _CTraderFakeAdapter(acct_type=RuntimeError("trader down"))},
            now=BASE + timedelta(seconds=70),
        )
    )

    assert sent == []
    assert (str(deployment.id), "open_position_cap") in runner._reported


def _continuous_calendar_runner(
    submit: Any, *, path: Path, module: Any, **kwargs: Any
) -> InternalStrategyRunner:
    """A runner whose venue calendar always resolves 24/7.

    The cTrader source has no built-in US-equity calendar model, so a
    ``*ctrader*``-named fake adapter cannot prove AAPL's session and the
    symbol fails closed before the cap check matters. These tests pin the
    cap refusal, not the calendar, so the calendar is stubbed continuous.
    """
    from shared import venue_calendar

    runner = _runner(submit, path=path, module=module, **kwargs)
    runner._symbol_calendar = lambda adapter, symbol: venue_calendar.ContinuousCalendar()
    return runner


def test_multi_lot_cap_is_allowed_on_hedged_ctrader(tmp_path: Path) -> None:
    """The refusal is account-type-scoped: a proven HEDGED cTrader account
    keeps the #382 multi-lot behaviour."""
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _continuous_calendar_runner(
        submit, path=path, module=_module_with(_entry_strategy)
    )
    deployment = _deployment(settings={"internal_max_open_per_symbol": 2})

    asyncio.run(
        runner.run_once(
            [deployment],
            {"acct-1": _CTraderFakeAdapter(acct_type="hedged")},
            now=BASE + timedelta(seconds=70),
        )
    )

    assert len(sent) == 1


def test_netted_ctrader_refusal_is_cap_scoped(tmp_path: Path) -> None:
    """Cap 1 is the maintainer-approved default shape and must keep trading
    even on a netted account - the refusal only gates cap > 1."""
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _continuous_calendar_runner(
        submit, path=path, module=_module_with(_entry_strategy)
    )
    deployment = _deployment(settings={"internal_max_open_per_symbol": 1})

    asyncio.run(
        runner.run_once(
            [deployment],
            {"acct-1": _CTraderFakeAdapter(acct_type="netted")},
            now=BASE + timedelta(seconds=70),
        )
    )

    assert len(sent) == 1


def test_hedged_ctrader_single_lot_exit_is_targeted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#422: on a proven-hedging cTrader book EVERY strategy exit names its
    lot - even a single open one - so the daemon can pin the close to the
    position the entry opened instead of refusing on ambiguity or, worse,
    sizing off a sibling deployment's row."""
    import live_runner.internal_strategy_runner as runner_mod

    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_entry_counts_by_symbol",
        lambda deployment_id, working_order_ids=None, broker_held_symbols=None: {
            "AAPL": 1
        },
    )
    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_position_lots",
        lambda deployment_id, symbol: _lots("entry-a"),
    )
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _continuous_calendar_runner(
        submit, path=path, module=_module_with(_exit_only_strategy)
    )
    deployment = _deployment()
    sibling = _deployment(status="PAUSED")

    asyncio.run(
        runner.run_once(
            [deployment, sibling],
            {"acct-1": _CTraderFakeAdapter(acct_type="hedged")},
            now=BASE + timedelta(seconds=70),
        )
    )

    assert len(sent) == 1
    assert sent[0].metadata["signal_intent"] == "exit"
    assert sent[0].metadata["exit_target_signal_id"] == "entry-a"


def test_netted_ctrader_single_lot_exit_stays_untargeted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#422 regression: a NETTED cTrader book keeps the untargeted single
    exit - the per-lot pinning is hedged-only."""
    import live_runner.internal_strategy_runner as runner_mod

    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_entry_counts_by_symbol",
        lambda deployment_id, working_order_ids=None, broker_held_symbols=None: {
            "AAPL": 1
        },
    )
    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_position_lots",
        lambda deployment_id, symbol: _lots("entry-a"),
    )
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _continuous_calendar_runner(
        submit, path=path, module=_module_with(_exit_only_strategy)
    )
    deployment = _deployment()

    asyncio.run(
        runner.run_once(
            [deployment],
            {"acct-1": _CTraderFakeAdapter(acct_type="netted")},
            now=BASE + timedelta(seconds=70),
        )
    )

    assert len(sent) == 1
    assert "exit_target_signal_id" not in sent[0].metadata


def test_entry_cancel_waits_on_the_account_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#402 semantics pin: the cancel runs inside
    ``account_order_placement(account_id)`` - held here, the cancel must
    wait rather than race another section's read->submit."""
    import live_runner.internal_strategy_runner as runner_mod
    from live_runner.account_order_lock import account_order_placement
    from live_runner.base_adapter import ControlOutcome

    cancelled: list[tuple[set[str], str]] = []

    class _CancellingAdapter(FakeAdapter):
        async def cancel_orders(self, order_refs, *, symbol):
            cancelled.append((set(order_refs), symbol))
            return ControlOutcome(completed=len(order_refs))

    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_unfilled_entry_order_refs",
        lambda deployment_id, symbol=None: {"sig-open"},
    )
    path = _strategy_file(tmp_path, META)
    _sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    deployment = _deployment()
    adapter = _CancellingAdapter()

    async def scenario() -> None:
        async with account_order_placement(str(deployment.account_id)):
            task = asyncio.create_task(
                runner._cancel_working_entry_orders(adapter, deployment, "AAPL")
            )
            await asyncio.sleep(0.05)
            assert not task.done()
            assert cancelled == []
        await asyncio.wait_for(task, timeout=5)

    asyncio.run(scenario())

    assert cancelled == [({"sig-open"}, "AAPL")]


def test_entry_cancel_gate_verdict_is_read_after_the_account_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A shutdown requested while the cancel queues on the account lock must
    still refuse it: the gate verdict is read after the lock is held, so it
    cannot go stale across the wait. With the gate outside the lock the
    admit would be taken before the queue and the cancel would slip through
    while the drain is already closing connections."""
    import contextlib
    import logging

    from live_runner.account_order_lock import account_order_placement

    events: list[str] = []
    admitted = True

    @contextlib.asynccontextmanager
    async def _gate():
        events.append("gate-enter")
        yield admitted
        events.append("gate-exit")

    runner, deployment, adapter = _entry_cancel_gate_harness(
        tmp_path, monkeypatch, events, _gate
    )

    async def scenario() -> None:
        nonlocal admitted
        async with account_order_placement(str(deployment.account_id)):
            task = asyncio.create_task(
                runner._cancel_working_entry_orders(adapter, deployment, "AAPL")
            )
            await asyncio.sleep(0.05)
            assert not task.done()
            # Still queued on the lock: the gate must not have been entered
            # yet - its verdict has to be read after the wait, not before.
            assert events == []
            admitted = False  # shutdown lands during the lock wait
        await asyncio.wait_for(task, timeout=5)

    asyncio.run(scenario())

    assert events == ["gate-enter", "gate-exit"]
    skipped = [
        r for r in caplog.records if "skipped cancelling" in r.getMessage()
    ]
    assert len(skipped) == 1
    assert skipped[0].levelno == logging.WARNING


class _PositionMappingAdapter(FakeAdapter):
    """FakeAdapter that can prove lot->position mapping like a hedging book.

    Overrides ``resolve_exit_position_target`` so the runner's #382 orphan
    guard treats it as position-addressable; ``mapping`` gives the position
    id each entry signal resolves to (absent -> ``None``, proven no
    position).
    """

    def __init__(
        self,
        *args: Any,
        mapping: dict[str, int | None] | None = None,
        resolver_error: Exception | None = None,
        acct_type: Any = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._mapping = dict(mapping or {})
        self._resolver_error = resolver_error
        self._acct_type = acct_type
        self.resolver_calls: list[tuple[str, str]] = []

    async def account_type(self) -> Any:
        if isinstance(self._acct_type, Exception):
            raise self._acct_type
        return self._acct_type

    async def resolve_exit_position_target(
        self, symbol: str, entry_signal_id: str
    ) -> int | None:
        self.resolver_calls.append((symbol, entry_signal_id))
        if self._resolver_error is not None:
            raise self._resolver_error
        return self._mapping.get(entry_signal_id)


def _symbol_lots(mapping: dict[str, list[str]]):
    def _lots(deployment_id: str, symbol: str) -> list[dict[str, Any]]:
        return [
            {
                "signal_id": signal_id,
                "symbol": symbol,
                "action": "buy",
                "qty": 1.0,
                "timestamp": None,
                "broker_order_id": "",
            }
            for signal_id in mapping.get(str(symbol).upper(), ())
        ]

    return _lots


def _two_symbol_lot_setup(
    monkeypatch: pytest.MonkeyPatch, mapping: dict[str, list[str]]
) -> list[dict[str, Any]]:
    """Two open lots on N1 (at cap), N2 free; returns the flag recorder."""
    import live_runner.internal_strategy_runner as runner_mod

    flags: list[dict[str, Any]] = []
    monkeypatch.setattr(
        runner_mod,
        "flag_live_ledger_reconciliation",
        lambda **kwargs: flags.append(kwargs) or {},
    )
    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_entry_counts_by_symbol",
        lambda deployment_id, working_order_ids=None, broker_held_symbols=None: {
            "N1": 2
        },
    )
    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_position_lots",
        _symbol_lots(mapping),
    )
    return flags


def _lot_map_grace_clock(runner: InternalStrategyRunner) -> list[float]:
    """Install a manually advanced clock on the runner's flag grace.

    Returns the mutable ``[now]`` so a test can fast-forward past the
    60 s / 2-observation window between ``run_once`` passes (#422 S2).
    Only the clock is patched - the grace keeps the runner's own
    ``max_gap_seconds``, so a mutant that drops or widens the
    tick-cadence gap bound dies here (#551).
    """
    now = [1_000.0]
    runner._lot_map_grace._clock = lambda: now[0]
    return now


def _guard_pass(
    runner: InternalStrategyRunner,
    deployments: list[LiveDeploymentConfig],
    adapter: Any,
    now: datetime,
) -> None:
    """One ``run_once`` over the acct-1 adapter rig the guard tests share."""
    asyncio.run(runner.run_once(deployments, {"acct-1": adapter}, now=now))


def _hedged_shared_guard_rig(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deployment_b: LiveDeploymentConfig,
) -> tuple[
    InternalStrategyRunner,
    Any,
    list[float],
    list[dict[str, Any]],
    list[Any],
    list[LiveDeploymentConfig],
]:
    """Rig shared by the hedged shared-symbol guard tests: ``deployment_a``
    trades N1 alone while ``deployment_b`` also covers it, and entry-a
    resolves to no open position until the test says otherwise. Returns
    ``(runner, adapter, now, flags, sent, deployments)`` with the grace
    clock installed."""
    deployment_a = _deployment(symbols=["N1"], settings={"internal_max_open_per_symbol": 2})
    flags, submit, sent = _shared_symbol_guard_setup(monkeypatch)
    path = _strategy_file(tmp_path, META)
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    now = _lot_map_grace_clock(runner)
    adapter = _PositionMappingAdapter(mapping={}, acct_type="hedged")
    return runner, adapter, now, flags, sent, [deployment_a, deployment_b]


def _guard_until_flagged(
    runner: InternalStrategyRunner,
    deployments: list[LiveDeploymentConfig],
    adapter: Any,
    now: list[float],
    flags: list[dict[str, Any]],
    sent: list[Any],
) -> None:
    """First pass blocks entries without flagging; past the grace the
    durable ``lot_position_map_mismatch`` flag lands."""
    _guard_pass(runner, deployments, adapter, BASE + timedelta(seconds=70))
    assert sent == []
    assert flags == []

    now[0] += 60.0
    _guard_pass(runner, deployments, adapter, BASE + timedelta(seconds=85))

    assert sent == []
    assert [flag["cause"] for flag in flags] == ["lot_position_map_mismatch"]


def test_lot_position_map_mismatch_disables_entries_and_flags_reconciliation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#382 orphan guard: a ledger-open lot with no broker position (the
    shape an unattributed close consumed from the wrong lot leaves) fails
    the deployment's entries closed from the first observation; the
    durable reconciliation flag waits out the unresolved grace (#422 S2)
    so a broker close still in flight to the ledger cannot halt the
    account on a race-window blip."""
    flags = _two_symbol_lot_setup(
        monkeypatch, {"N1": ["entry-a", "entry-b"]}
    )
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    now = _lot_map_grace_clock(runner)
    deployment = _deployment(
        symbols=["N1", "N2"], settings={"internal_max_open_per_symbol": 2}
    )
    # entry-b resolves to no open position: proven mismatch.
    adapter = _PositionMappingAdapter(mapping={"entry-a": 101})

    _guard_pass(runner, [deployment], adapter, BASE + timedelta(seconds=70))

    assert sent == []
    assert flags == []

    now[0] += 60.0
    _guard_pass(runner, [deployment], adapter, BASE + timedelta(seconds=85))

    assert sent == []
    assert [flag["cause"] for flag in flags] == ["lot_position_map_mismatch"]
    assert flags[0]["symbol"] == "N1"
    assert flags[0]["detail"]["deployment_id"] == str(deployment.id)
    assert (str(deployment.id), "lot_position_map_mismatch:N1") in runner._reported


def test_lot_position_map_consistent_book_keeps_entries_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control: every lot resolving to its own position leaves entries on."""
    flags = _two_symbol_lot_setup(
        monkeypatch, {"N1": ["entry-a", "entry-b"]}
    )
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    deployment = _deployment(
        symbols=["N1", "N2"], settings={"internal_max_open_per_symbol": 2}
    )
    adapter = _PositionMappingAdapter(
        mapping={"entry-a": 101, "entry-b": 102}
    )

    _guard_pass(runner, [deployment], adapter, BASE + timedelta(seconds=70))

    assert len(sent) == 1
    assert sent[0].symbol == "N2"
    assert flags == []


def test_lot_position_map_duplicate_position_is_a_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two lots resolving to the same broker position cannot both be right -
    on a hedging book each entry is its own position. Entries block on the
    first observation; the flag waits out the grace."""
    flags = _two_symbol_lot_setup(
        monkeypatch, {"N1": ["entry-a", "entry-b"]}
    )
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    now = _lot_map_grace_clock(runner)
    deployment = _deployment(
        symbols=["N1", "N2"], settings={"internal_max_open_per_symbol": 2}
    )
    adapter = _PositionMappingAdapter(
        mapping={"entry-a": 101, "entry-b": 101}
    )

    _guard_pass(runner, [deployment], adapter, BASE + timedelta(seconds=70))
    assert sent == []
    assert flags == []

    now[0] += 60.0
    _guard_pass(runner, [deployment], adapter, BASE + timedelta(seconds=85))
    assert sent == []
    assert [flag["cause"] for flag in flags] == ["lot_position_map_mismatch"]


def test_lot_position_map_unreadable_fails_closed_without_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreadable order list is unproven, not mismatched: entries fail
    closed and report once, but no reconciliation flag is raised."""
    flags = _two_symbol_lot_setup(
        monkeypatch, {"N1": ["entry-a", "entry-b"]}
    )
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    deployment = _deployment(
        symbols=["N1", "N2"], settings={"internal_max_open_per_symbol": 2}
    )
    adapter = _PositionMappingAdapter(
        resolver_error=RuntimeError("order list unreadable")
    )

    _guard_pass(runner, [deployment], adapter, BASE + timedelta(seconds=70))

    assert sent == []
    assert flags == []
    assert (str(deployment.id), "lot_position_map:N1") in runner._reported


def test_lot_position_map_skipped_for_single_lot_symbols(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With at most one open lot per symbol FIFO cannot misattribute, so the
    guard does not spend broker reads proving the map."""
    _two_symbol_lot_setup(monkeypatch, {"N1": ["entry-a"]})
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    deployment = _deployment(
        symbols=["N1", "N2"], settings={"internal_max_open_per_symbol": 2}
    )
    adapter = _PositionMappingAdapter(mapping={})

    _guard_pass(runner, [deployment], adapter, BASE + timedelta(seconds=70))

    assert adapter.resolver_calls == []
    assert len(sent) == 1
    assert sent[0].symbol == "N2"


def _shared_symbol_guard_setup(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[dict[str, Any]], Any, list[Any]]:
    """Shared-symbol guard rig: one open lot on N1, counts below the cap."""
    import live_runner.internal_strategy_runner as runner_mod

    flags: list[dict[str, Any]] = []
    monkeypatch.setattr(
        runner_mod,
        "flag_live_ledger_reconciliation",
        lambda **kwargs: flags.append(kwargs) or {},
    )
    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_entry_counts_by_symbol",
        lambda deployment_id, working_order_ids=None, broker_held_symbols=None: {
            "N1": 1
        },
    )
    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_position_lots",
        _symbol_lots({"N1": ["entry-a"]}),
    )
    sent: list[Any] = []

    async def submit(
        adapter: Any,
        deployment: LiveDeploymentConfig,
        signal: TradeSignal,
        pre_submit: Any = None,
    ) -> str:
        if pre_submit is not None and not await pre_submit():
            return "refused"
        sent.append((deployment.id, signal))
        return "submitted"

    return flags, submit, sent


def test_hedged_shared_symbol_single_lot_map_is_guarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#422 NEW-3: on a shared hedged symbol even ONE open lot must map onto
    a broker position - a vanished position must not slip through just
    because the deployment holds a single lot while a sibling also trades
    the symbol. Entries block on the first observation; the durable flag
    waits out the unresolved grace (#422 S2)."""
    deployment_b = _deployment(symbols=["N1"], status="PAUSED")
    runner, adapter, now, flags, sent, deployments = _hedged_shared_guard_rig(
        tmp_path, monkeypatch, deployment_b
    )
    # entry-a resolves to no open position: proven mismatch.

    _guard_until_flagged(runner, deployments, adapter, now, flags, sent)

    assert flags[0]["symbol"] == "N1"
    assert (str(deployments[0].id), "lot_position_map_mismatch:N1") in runner._reported


def test_lot_position_map_mismatch_clearing_within_grace_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#422 S2: the race the grace exists for - a broker close whose deal is
    still in flight to the ledger. The lot resolves again inside the grace,
    so entries unblock and no durable flag is ever written; a later
    mismatch starts the grace over."""
    deployment_b = _deployment(symbols=["N1"], status="PAUSED")
    runner, adapter, now, flags, sent, deployments = _hedged_shared_guard_rig(
        tmp_path, monkeypatch, deployment_b
    )

    _guard_pass(runner, deployments, adapter, BASE + timedelta(seconds=70))
    assert sent == []
    assert flags == []

    # The close deal lands before the grace elapses: the lot maps again,
    # entries flow, and the episode is forgotten. The feed advances one bar
    # so the entry is not suppressed as already acted on.
    adapter._mapping = {"entry-a": 55}
    adapter.frame = _bars(last_open=BASE + timedelta(seconds=60))
    now[0] += 30.0
    _guard_pass(runner, deployments, adapter, BASE + timedelta(seconds=130))
    assert flags == []
    assert len(sent) == 1
    assert sent[0][1].symbol == "N1"

    # A fresh mismatch must earn the whole grace again.
    adapter._mapping = {}
    now[0] += 30.0
    _guard_pass(runner, deployments, adapter, BASE + timedelta(seconds=145))
    assert flags == []

    now[0] += 60.0
    _guard_pass(runner, deployments, adapter, BASE + timedelta(seconds=160))
    assert [flag["cause"] for flag in flags] == ["lot_position_map_mismatch"]


@pytest.mark.parametrize("unprovable", ["resolver", "positions"])
def test_lot_position_map_unprovable_pass_keeps_the_grace_episode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unprovable: str,
) -> None:
    """#422 review: a pass whose broker read fails is unproven, not
    resolved - it must neither advance the grace (no ``observe``) nor
    reset the episode (no ``discard``). Entries stay blocked either way,
    and the next proven mismatch continues the episode rather than
    restarting it."""
    flags = _two_symbol_lot_setup(
        monkeypatch, {"N1": ["entry-a", "entry-b"]}
    )
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    now = _lot_map_grace_clock(runner)
    deployment = _deployment(
        symbols=["N1", "N2"], settings={"internal_max_open_per_symbol": 2}
    )
    # entry-b resolves to no position: a proven mismatch on N1.
    adapter = _PositionMappingAdapter(mapping={"entry-a": 101})

    _guard_pass(runner, [deployment], adapter, BASE + timedelta(seconds=70))
    assert sent == []
    assert flags == []

    # One unprovable tick 15 s later: entries stay blocked, nothing flags,
    # and the episode is left untouched.
    now[0] += 15.0
    if unprovable == "resolver":
        adapter._resolver_error = RuntimeError("order list unreadable")
    else:
        adapter.positions_error = RuntimeError("positions unreadable")
    _guard_pass(runner, [deployment], adapter, BASE + timedelta(seconds=85))
    assert sent == []
    assert flags == []

    # Proven mismatches on the following ticks continue the same episode:
    # the flag lands once the condition has spanned 60 s of wall time.
    adapter._resolver_error = None
    adapter.positions_error = None
    for step in range(1, 5):
        now[0] += 15.0
        _guard_pass(
            runner,
            [deployment],
            adapter,
            BASE + timedelta(seconds=85 + 15 * step),
        )
        assert sent == []
    assert [flag["cause"] for flag in flags] == ["lot_position_map_mismatch"]


def _proven_mismatch_guard_rig(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[
    InternalStrategyRunner,
    _PositionMappingAdapter,
    list[float],
    list[dict[str, Any]],
    list[Any],
    LiveDeploymentConfig,
]:
    """Rig for the lot/position-map grace tests: two open lots on N1 (at
    cap), N2 free, entry-b proven unmapped. Returns
    ``(runner, adapter, now, flags, sent, deployment)`` with the grace
    clock installed."""
    flags = _two_symbol_lot_setup(
        monkeypatch, {"N1": ["entry-a", "entry-b"]}
    )
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    now = _lot_map_grace_clock(runner)
    deployment = _deployment(
        symbols=["N1", "N2"], settings={"internal_max_open_per_symbol": 2}
    )
    # entry-b resolves to no open position: proven mismatch.
    adapter = _PositionMappingAdapter(mapping={"entry-a": 101})
    return runner, adapter, now, flags, sent, deployment


def test_lot_position_map_grace_restarts_after_an_observation_gap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#551: the orphan guard bounds the gap between observations so passes
    separated by an unobserved stretch cannot count toward one episode. A
    proven mismatch, then a gap beyond the bound, then a proven mismatch
    again does not flag on the second pass - the episode restarted, with a
    warning so the reset is observable - and flags once the condition
    persists for another full grace window."""
    import logging

    import live_runner.internal_strategy_runner as runner_mod

    runner, adapter, now, flags, sent, deployment = _proven_mismatch_guard_rig(
        tmp_path, monkeypatch
    )
    deployments = [deployment]

    _guard_pass(runner, deployments, adapter, BASE + timedelta(seconds=70))
    assert sent == []
    assert flags == []

    # A gap beyond the tick-cadence bound restarts the episode, so this
    # proven mismatch is a first observation again - not a flag.
    now[0] += runner_mod._LOT_MAP_GRACE_MAX_GAP_SECONDS + 1.0
    with caplog.at_level(logging.WARNING):
        _guard_pass(runner, deployments, adapter, BASE + timedelta(seconds=85))
    assert sent == []
    assert flags == []
    assert "grace episode restarted" in caplog.text

    # The restarted episode earns the flag after 60 s of consecutive passes.
    now[0] += 60.0
    _guard_pass(runner, deployments, adapter, BASE + timedelta(seconds=100))
    assert sent == []
    assert [flag["cause"] for flag in flags] == ["lot_position_map_mismatch"]


def test_lot_position_map_flag_survives_slow_runner_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#551: the gap bound is generous enough that slow ``run_once`` passes
    cannot starve the flag - observations 90 s apart are beyond main's
    4-tick (60 s) bound but inside the new one, so they still count toward
    one episode and the flag lands once 60 s of wall time has passed."""
    runner, adapter, now, flags, sent, deployment = _proven_mismatch_guard_rig(
        tmp_path, monkeypatch
    )
    deployments = [deployment]

    _guard_pass(runner, deployments, adapter, BASE + timedelta(seconds=70))
    assert sent == []
    assert flags == []

    # Two more proven mismatches 90 s apart: each gap is beyond the old
    # 60 s bound but inside the new one, and the second observation
    # already spans the 60 s grace window.
    now[0] += 90.0
    _guard_pass(runner, deployments, adapter, BASE + timedelta(seconds=160))
    assert sent == []
    assert [flag["cause"] for flag in flags] == ["lot_position_map_mismatch"]

    # A further slow pass keeps the same episode: still exactly one flag.
    now[0] += 90.0
    _guard_pass(runner, deployments, adapter, BASE + timedelta(seconds=250))
    assert sent == []
    assert [flag["cause"] for flag in flags] == ["lot_position_map_mismatch"]


def test_lot_position_map_episode_continues_across_a_gap_inside_the_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#551: the widened bound must actually be used - observations 120 s
    apart are beyond the old 4-tick (60 s) bound but inside the new one,
    so they still count as one episode and the flag lands on the second
    pass."""
    runner, adapter, now, flags, sent, deployment = _proven_mismatch_guard_rig(
        tmp_path, monkeypatch
    )
    deployments = [deployment]

    _guard_pass(runner, deployments, adapter, BASE + timedelta(seconds=70))
    assert sent == []
    assert flags == []

    now[0] += 120.0
    _guard_pass(runner, deployments, adapter, BASE + timedelta(seconds=190))
    assert sent == []
    assert [flag["cause"] for flag in flags] == ["lot_position_map_mismatch"]


def test_hedged_unshared_symbol_single_lot_map_is_not_guarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control: the extended guard covers only symbols another deployment
    also holds - a lone deployment's single lot keeps the #382 skip, so no
    broker reads are spent proving the map."""
    deployment_a = _deployment(symbols=["N1"], settings={"internal_max_open_per_symbol": 2})
    flags, submit, sent = _shared_symbol_guard_setup(monkeypatch)
    path = _strategy_file(tmp_path, META)
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    adapter = _PositionMappingAdapter(mapping={}, acct_type="hedged")

    _guard_pass(runner, [deployment_a], adapter, BASE + timedelta(seconds=70))

    assert adapter.resolver_calls == []
    assert flags == []
    assert len(sent) == 1
    assert sent[0][1].symbol == "N1"


def test_netted_shared_symbol_single_lot_map_is_not_guarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control: the shared-symbol extension is hedged-only - on a netted or
    unproven book a single lot keeps the #382 skip (a netted position is
    shared by design and resolves to no exclusive pin anyway). N2's two
    open lots make the guard itself run, so the empty N1 resolver calls
    prove the skip is deliberate, not a guard that never fired."""
    import live_runner.internal_strategy_runner as runner_mod

    deployment_a = _deployment(
        symbols=["N1", "N2"], settings={"internal_max_open_per_symbol": 2}
    )
    deployment_b = _deployment(symbols=["N1"], status="PAUSED")
    flags, submit, sent = _shared_symbol_guard_setup(monkeypatch)
    # Reach the guard: N2 carries two open lots (guarded on every book),
    # while N1's shared single lot must stay skipped on a netted account.
    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_entry_counts_by_symbol",
        lambda deployment_id, working_order_ids=None, broker_held_symbols=None: {
            "N1": 1,
            "N2": 2,
        },
    )
    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_open_position_lots",
        _symbol_lots({"N1": ["entry-a"], "N2": ["entry-x", "entry-y"]}),
    )
    path = _strategy_file(tmp_path, META)
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    adapter = _PositionMappingAdapter(
        mapping={"entry-x": 55, "entry-y": 56}, acct_type="netted"
    )

    _guard_pass(runner, [deployment_a, deployment_b], adapter, BASE + timedelta(seconds=70))

    # The guard ran - it resolved N2's lots - and never touched N1's.
    assert adapter.resolver_calls == [("N2", "entry-x"), ("N2", "entry-y")]
    assert flags == []
    assert len(sent) == 1
    assert sent[0][1].symbol == "N1"


def test_stopped_enforced_deployment_is_not_a_shared_symbol_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#422 S3: a STOPPED deployment whose enforcement sweep is stamped done
    can hold nothing at the broker, so it does not make N1 shared - the
    single lot keeps the #382 skip even on a hedging book."""
    deployment_b = _deployment(symbols=["N1"], status="STOPPED").model_copy(
        update={"stopped_enforced_at": datetime.now(timezone.utc)}
    )
    runner, adapter, _now, flags, sent, deployments = _hedged_shared_guard_rig(
        tmp_path, monkeypatch, deployment_b
    )

    _guard_pass(runner, deployments, adapter, BASE + timedelta(seconds=70))

    assert adapter.resolver_calls == []
    assert flags == []
    assert len(sent) == 1
    assert sent[0][1].symbol == "N1"


def test_stopped_unenforced_deployment_is_a_shared_symbol_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#422 S3: a STOPPED deployment whose sweep has NOT run may still hold
    the symbol at the broker, so it counts as a sibling: the single lot is
    guarded and flags once the unresolved grace elapses."""
    deployment_b = _deployment(symbols=["N1"], status="STOPPED")
    runner, adapter, now, flags, sent, deployments = _hedged_shared_guard_rig(
        tmp_path, monkeypatch, deployment_b
    )

    _guard_until_flagged(runner, deployments, adapter, now, flags, sent)


def test_retired_discord_deployments_are_never_evaluated(tmp_path: Path) -> None:
    """A stored discord row is inert to the internal runner: it is filtered
    before strategy resolution, so nothing is submitted and nothing reported."""
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    discord_deployment = _deployment(
        status="ACTIVE", source="discord", source_type="discord"
    )

    asyncio.run(
        runner.run_once(
            [discord_deployment], {"acct-1": FakeAdapter()}, now=BASE + timedelta(seconds=70)
        )
    )

    assert sent == []


@pytest.mark.parametrize(
    ("direction", "shift", "expected_multiplier"),
    [
        ("LONG", 0.0, 0.98),
        ("SHORT", 0.0, 1.02),
        ("LONG", 100.0, 0.98),
        ("SHORT", 100.0, 1.02),
    ],
)
def test_fallback_broker_stop_price_characterization(
    tmp_path: Path, direction: str, shift: float, expected_multiplier: float
) -> None:
    """Pin the fallback broker stop this live call site submits (G03).

    The stop is ``fallback_stop_pct`` of the entry close, below for a long and
    above for a short, at more than one price level.
    """

    def strategy(df: pd.DataFrame, params: dict[str, Any]):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[-1] = True
        indicators = _indicators(tp_price=[110.0] * 30, direction=[direction] * 30)
        return entries, exits, indicators, []

    frame = _bars()
    frame[["open", "high", "low", "close"]] += shift
    last_close = float(frame["close"].iloc[-1])
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(strategy))
    deployment = _deployment(signal_config={"allow_short": True})

    asyncio.run(
        runner.run_once(
            [deployment],
            {"acct-1": FakeAdapter(frame)},
            now=BASE + timedelta(seconds=70),
        )
    )

    assert len(sent) == 1
    assert sent[0].stop_loss == pytest.approx(last_close * expected_multiplier)
    assert sent[0].metadata["internal_stop_source"] == "fallback_pct"


# ── pending (resting stop/limit) entry signals — #527 ──────────────────────
#
# The engine's pending-entry contract (#525) is honoured live: a non-MARKET
# ``entry_order_type``/``entry_stop`` emits a resting-order signal carrying
# ``pending_entry_*`` metadata — but only when the adapter declares it can
# carry protective SL/TP on that order type. Anything else is skipped loudly
# rather than degraded to a market entry.


def _pending_entry_strategy(df: pd.DataFrame, params: dict[str, Any]):
    """Entry signal carrying a resting stop-entry level (engine #525 keys)."""
    entries = pd.Series(False, index=df.index)
    exits = pd.Series(False, index=df.index)
    entries.iloc[-1] = True
    indicators = _indicators(
        sl_price=[95.0] * 30,
        tp_price=[110.0] * 30,
        direction=["LONG"] * 30,
        entry_stop=[105.0] * 30,
    )
    return entries, exits, indicators, []


def test_pending_entry_signal_is_skipped_when_adapter_cannot_rest(
    tmp_path: Path,
) -> None:
    """#527: a valued ``entry_stop`` on an adapter with no pending-entry
    capability must NOT become a market entry — the signal is skipped with a
    warning instead."""
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_pending_entry_strategy))

    asyncio.run(
        runner.run_once(
            [_deployment()], {"acct-1": FakeAdapter()}, now=BASE + timedelta(seconds=70)
        )
    )

    assert sent == []


@pytest.mark.parametrize("order_type", ["limit", "stop"])
def test_explicit_pending_order_type_is_skipped_when_adapter_cannot_rest(
    tmp_path: Path, order_type: str
) -> None:
    """``entry_order_type`` + ``entry_price`` is a resting order too — the
    skip must not depend on the ``entry_stop`` key being present."""

    def strategy(df: pd.DataFrame, params: dict[str, Any]):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[-1] = True
        indicators = _indicators(
            sl_price=[95.0] * 30,
            direction=["LONG"] * 30,
            entry_order_type=[order_type] * 30,
            entry_price=[99.0] * 30,
        )
        return entries, exits, indicators, []

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(strategy))

    asyncio.run(
        runner.run_once(
            [_deployment()], {"acct-1": FakeAdapter()}, now=BASE + timedelta(seconds=70)
        )
    )

    assert sent == []


def test_pending_entry_skip_does_not_block_the_exit_signal(tmp_path: Path) -> None:
    """Exits are unaffected: a bar carrying both a pending entry and an exit
    still emits the exit intent."""

    def strategy(df: pd.DataFrame, params: dict[str, Any]):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[-1] = True
        exits.iloc[-1] = True
        indicators = _indicators(
            sl_price=[95.0] * 30,
            direction=["LONG"] * 30,
            entry_stop=[105.0] * 30,
        )
        return entries, exits, indicators, []

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(strategy))

    asyncio.run(
        runner.run_once(
            [_deployment()], {"acct-1": FakeAdapter()}, now=BASE + timedelta(seconds=70)
        )
    )

    assert len(sent) == 1
    assert sent[0].metadata["signal_intent"] == "exit"


def test_plain_market_entry_signal_still_submits(tmp_path: Path) -> None:
    """Non-regression: an entry bar with no pending-entry keys is unchanged."""
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))

    asyncio.run(
        runner.run_once(
            [_deployment()], {"acct-1": FakeAdapter()}, now=BASE + timedelta(seconds=70)
        )
    )

    assert len(sent) == 1
    assert sent[0].action == "buy"


def test_pending_entry_signal_submits_resting_order(tmp_path: Path) -> None:
    """#527: on an adapter that declares the capability, ``entry_stop`` emits
    a resting-order signal — entry/SL/TP resolved against the LEVEL, and the
    pending contract carried in metadata for the adapter."""
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_pending_entry_strategy))
    adapter = FakeAdapter(pending_entry_order_types=frozenset({"stop", "limit"}))

    asyncio.run(
        runner.run_once(
            [_deployment()], {"acct-1": adapter}, now=BASE + timedelta(seconds=70)
        )
    )

    assert len(sent) == 1
    signal = sent[0]
    assert signal.action == "buy"
    # The resting level IS the entry — sizing and levels resolve against it,
    # never the signal bar's close.
    assert signal.entry_price == pytest.approx(105.0)
    assert signal.stop_loss == pytest.approx(95.0)
    assert signal.take_profit == pytest.approx(110.0)
    metadata = signal.metadata
    assert metadata["pending_entry_order_type"] == "stop"
    assert metadata["pending_entry_level"] == pytest.approx(105.0)
    assert "pending_entry_expiry_bars" not in metadata
    assert "pending_entry_expiry_time" not in metadata


def test_pending_limit_entry_uses_entry_price_level(tmp_path: Path) -> None:
    """``entry_order_type='limit'`` + ``entry_price`` is the limit level."""

    def strategy(df: pd.DataFrame, params: dict[str, Any]):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[-1] = True
        indicators = _indicators(
            sl_price=[90.0] * 30,
            tp_price=[115.0] * 30,
            direction=["LONG"] * 30,
            entry_order_type=["limit"] * 30,
            entry_price=[99.0] * 30,
        )
        return entries, exits, indicators, []

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(strategy))
    adapter = FakeAdapter(pending_entry_order_types=frozenset({"limit"}))

    asyncio.run(
        runner.run_once(
            [_deployment()], {"acct-1": adapter}, now=BASE + timedelta(seconds=70)
        )
    )

    assert len(sent) == 1
    signal = sent[0]
    assert signal.entry_price == pytest.approx(99.0)
    assert signal.metadata["pending_entry_order_type"] == "limit"
    assert signal.metadata["pending_entry_level"] == pytest.approx(99.0)


def test_exit_and_pending_entry_on_one_bar_re_arms_patched_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    """#562 pre-mortem (moderate): a bar carrying BOTH an exits signal and a
    new pending entry must still re-arm.

    The exit's #382 sweep retires this deployment's still-working entry
    orders for the symbol before the intents go out. That is THIS pass's own
    cancel, so the new entry's supersede hook must not read the vanished
    pendings as a phantom fill and refuse the entry with "it may have
    filled": the exit+re-entry pattern would then never re-arm."""
    import logging

    def exit_then_pending_strategy(df: pd.DataFrame, params: dict[str, Any]):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[-1] = True
        exits.iloc[-1] = True
        indicators = _indicators(
            sl_price=[95.0] * 30,
            tp_price=[110.0] * 30,
            direction=["LONG"] * 30,
            entry_stop=[105.0] * 30,
        )
        return entries, exits, indicators, []

    resting = _pending_order()
    _patch_pending_ledger(monkeypatch, [resting])
    adapter = _resting_adapter([resting])
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(
        submit, path=path, module=_module_with(exit_then_pending_strategy)
    )

    with caplog.at_level(logging.ERROR):
        asyncio.run(
            runner.run_once(
                [_deployment()],
                {"acct-1": adapter},
                now=BASE + timedelta(seconds=70),
            )
        )

    # The exit retired the resting pending...
    assert adapter.cancelled == [({"old-sig", "old-bo"}, "AAPL")]
    # ...and the new entry on the same bar still went out.
    intents = [(getattr(s, "metadata", None) or {}).get("signal_intent") for s in sent]
    assert "exit" in intents
    assert len(sent) == 2
    assert not [
        record
        for record in caplog.records
        if "no longer working" in record.getMessage()
    ]


def test_pending_entry_the_adapter_cannot_carry_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    """Alpaca's shape: ``pending_entry_order_types`` is LIMIT only.

    A strategy asking for a resting STOP on that adapter gets no order at all
    - a market entry instead would strip the protection the engine asked for,
    which is the one thing the pending-entry contract exists to prevent."""
    import logging

    def strategy(df: pd.DataFrame, params: dict[str, Any]):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[-1] = True
        indicators = _indicators(
            sl_price=[95.0] * 30,
            tp_price=[110.0] * 30,
            direction=["LONG"] * 30,
            entry_order_type=["stop"] * 30,
            entry_price=[105.0] * 30,
        )
        return entries, exits, indicators, []

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(strategy))
    adapter = FakeAdapter(pending_entry_order_types=frozenset({"limit"}))

    with caplog.at_level(logging.WARNING):
        asyncio.run(
            runner.run_once(
                [_deployment()],
                {"acct-1": adapter},
                now=BASE + timedelta(seconds=70),
            )
        )

    assert sent == []
    assert adapter.submitted == []
    assert "resting stop order" in caplog.text
    assert "cannot carry protective SL/TP" in caplog.text
    assert adapter.pending_entry_order_types == frozenset({"limit"})


def test_pending_entry_expiry_metadata_roundtrip(tmp_path: Path) -> None:
    """Both expiry bounds land in metadata: bar-count expiry names the
    signal bar it counts from; the persisted absolute expiry instant is the
    EARLIER of the bar-count conversion and the explicit wall-clock bound."""

    def strategy(df: pd.DataFrame, params: dict[str, Any]):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[-1] = True
        indicators = _indicators(
            sl_price=[95.0] * 30,
            tp_price=[110.0] * 30,
            direction=["LONG"] * 30,
            entry_stop=[105.0] * 30,
            entry_expiry_bars=[2] * 30,
            entry_expiry_time=["2026-01-05T18:00:00+00:00"] * 30,
        )
        return entries, exits, indicators, []

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(strategy))
    adapter = FakeAdapter(pending_entry_order_types=frozenset({"stop"}))

    asyncio.run(
        runner.run_once(
            [_deployment()], {"acct-1": adapter}, now=BASE + timedelta(seconds=70)
        )
    )

    assert len(sent) == 1
    metadata = sent[0].metadata
    assert metadata["pending_entry_expiry_bars"] == 2
    # The signal bar is the last bar of the 30-bar frame: it opens at BASE.
    assert metadata["pending_entry_bar_open"] == BASE.isoformat()
    # expiry_bars=2 on 1m bars converts to BASE + 3min, earlier than the
    # explicit 18:00 bound — the engine expires at the earliest bound.
    assert metadata["pending_entry_expiry_time"] == (
        BASE + timedelta(minutes=3)
    ).isoformat()


def _pending_order(
    *,
    signal_id: str = "old-sig",
    broker_order_id: str = "old-bo",
    action: str = "buy",
    metadata: dict[str, Any] | None = None,
    filled_qty: float = 0.0,
):
    from live_runner.ledger.store import LivePendingEntryOrder

    return LivePendingEntryOrder(
        signal_id=signal_id,
        broker_order_id=broker_order_id,
        action=action,
        symbol="AAPL",
        metadata=metadata
        or {
            "pending_entry_order_type": "stop",
            "pending_entry_level": 105.0,
        },
        filled_qty=filled_qty,
    )


def _resting_adapter(
    orders: list[Any],
    *,
    pending_types: frozenset[str] = frozenset({"stop", "limit"}),
    cancel_outcome: Any = None,
) -> FakeAdapter:
    """FakeAdapter whose ledger holds ``orders`` and broker lists them working."""
    from live_runner.base_adapter import ControlOutcome

    class _Resting(FakeAdapter):
        def __init__(self) -> None:
            super().__init__(pending_entry_order_types=pending_types)
            self.working_ids = {
                ref
                for order in orders
                for ref in (order.signal_id, order.broker_order_id)
                if ref
            }
            self.cancelled: list[tuple[set[str], str]] = []

        async def cancel_orders(self, order_refs, *, symbol):
            self.cancelled.append((set(order_refs), symbol))
            if cancel_outcome is not None:
                return cancel_outcome
            # A completed cancel takes the order off the broker's working
            # list — later sweeps in the same pass must not re-cancel it.
            self.working_ids -= set(order_refs)
            return ControlOutcome(completed=len(order_refs))

    return _Resting()


def _patch_pending_ledger(
    monkeypatch: pytest.MonkeyPatch, orders: list[Any]
) -> None:
    import live_runner.internal_strategy_runner as runner_mod

    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_pending_entry_orders",
        lambda deployment_id, symbol=None: list(orders),
    )


def test_pending_entry_supersedes_resting_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#525 parity: a new pending entry replaces every resting pending for
    the symbol — the old order is cancelled before the new one submits."""
    resting = _pending_order(action="sell")
    _patch_pending_ledger(monkeypatch, [resting])
    adapter = _resting_adapter([resting])
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(
        submit,
        path=path,
        module=_module_with(_pending_entry_strategy),
    )

    asyncio.run(
        runner.run_once(
            [_deployment()], {"acct-1": adapter}, now=BASE + timedelta(seconds=70)
        )
    )

    assert len(sent) == 1
    assert adapter.cancelled == [({"old-sig", "old-bo"}, "AAPL")]


def test_unreadable_hook_time_pending_ledger_refuses_the_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#562 review N1: the pre-submit supersede hook's OWN ledger read
    failing must refuse the entry. An unreadable resting set cannot prove
    the supersede — proceeding would let the new pending coexist with a
    resting one the engine never allows — exactly like the unprovable-
    cancel case."""
    import live_runner.internal_strategy_runner as runner_mod

    resting = _pending_order(action="sell")

    def _flaky_ledger(deployment_id, symbol=None):
        # Every symbol-scoped read fails — the pass-level snapshot AND the
        # hook's fresh one — while the deployment-wide orphan sweep's
        # unscoped read still answers. The pass then counts no resting
        # pendings, so only the hook's own unreadable read stands between
        # the new pending and a coexistence the engine never allows.
        if symbol is not None:
            raise RuntimeError("ledger unreadable")
        return []

    monkeypatch.setattr(
        runner_mod, "list_live_deployment_pending_entry_orders", _flaky_ledger
    )
    adapter = _resting_adapter([resting])
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(
        submit,
        path=path,
        module=_module_with(_pending_entry_strategy),
    )

    asyncio.run(
        runner.run_once(
            [_deployment()], {"acct-1": adapter}, now=BASE + timedelta(seconds=70)
        )
    )

    assert sent == [], "entry submitted on an unproven supersede read"
    assert adapter.cancelled == [], "nothing may be retired unproven"


@pytest.mark.parametrize("resting_action", ["buy", "sell"])
def test_market_entry_cancels_only_opposite_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resting_action: str
) -> None:
    """#525 parity: a MARKET entry cancels opposite-side pendings only — a
    same-side pending is left resting exactly like the engine leaves it."""
    resting = _pending_order(action=resting_action)
    _patch_pending_ledger(monkeypatch, [resting])
    adapter = _resting_adapter([resting])
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))

    asyncio.run(
        runner.run_once(
            [_deployment()], {"acct-1": adapter}, now=BASE + timedelta(seconds=70)
        )
    )

    assert len(sent) == 1
    expected = [] if resting_action == "buy" else [({"old-sig", "old-bo"}, "AAPL")]
    assert adapter.cancelled == expected


def test_pending_entry_skipped_when_supersede_unproven(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the supersede cancel cannot be proven complete the entry is
    skipped — two resting entries the engine never allows must not coexist."""
    from live_runner.base_adapter import ControlOutcome

    resting = _pending_order()
    _patch_pending_ledger(monkeypatch, [resting])
    adapter = _resting_adapter(
        [resting], cancel_outcome=ControlOutcome(failed=("old-bo",))
    )
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(
        submit,
        path=path,
        module=_module_with(_pending_entry_strategy),
    )

    asyncio.run(
        runner.run_once(
            [_deployment()], {"acct-1": adapter}, now=BASE + timedelta(seconds=70)
        )
    )

    assert sent == []
    assert adapter.cancelled == [({"old-sig", "old-bo"}, "AAPL")]


def test_pending_entry_expiry_time_cancels_resting_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``entry_expiry_time`` is wall-clock: the sweep cancels the resting
    order on any pass once the instant has passed — no new bar required."""

    def flat_strategy(df: pd.DataFrame, params: dict[str, Any]):
        return (
            pd.Series(False, index=df.index),
            pd.Series(False, index=df.index),
            {},
            [],
        )

    resting = _pending_order(
        metadata={
            "pending_entry_order_type": "stop",
            "pending_entry_level": 105.0,
            "pending_entry_expiry_time": "2020-01-01T00:00:00+00:00",
        }
    )
    _patch_pending_ledger(monkeypatch, [resting])
    adapter = _resting_adapter([resting])
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(flat_strategy))

    asyncio.run(
        runner.run_once(
            [_deployment()], {"acct-1": adapter}, now=BASE + timedelta(seconds=70)
        )
    )

    assert sent == []
    assert adapter.cancelled == [({"old-sig", "old-bo"}, "AAPL")]


def test_pending_entry_expiry_instant_cancels_the_resting_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The expiry boundary is INCLUSIVE.

    A pass whose clock reads exactly the expiry instant cancels the resting
    order: an exclusive boundary (``now > expiry``) would leave it working for
    one more tick, which is exposure the deployment asked to retire."""
    from datetime import datetime, timezone

    def flat_strategy(df: pd.DataFrame, params: dict[str, Any]):
        return (
            pd.Series(False, index=df.index),
            pd.Series(False, index=df.index),
            {},
            [],
        )

    expiry = datetime(2020, 1, 1, 0, 0, tzinfo=timezone.utc)
    resting = _pending_order(
        metadata={
            "pending_entry_order_type": "stop",
            "pending_entry_level": 105.0,
            "pending_entry_expiry_time": "2020-01-01T00:00:00+00:00",
        }
    )
    _patch_pending_ledger(monkeypatch, [resting])
    adapter = _resting_adapter([resting])
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(flat_strategy))

    asyncio.run(
        runner.run_once([_deployment()], {"acct-1": adapter}, now=expiry)
    )

    assert sent == []
    assert adapter.cancelled == [({"old-sig", "old-bo"}, "AAPL")]


def test_pending_entry_expiry_bars_cancels_after_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``entry_expiry_bars`` counts closed bars after the signal bar: the
    order dies once that many bars have closed (engine ``expires_index``
    parity)."""

    def flat_strategy(df: pd.DataFrame, params: dict[str, Any]):
        return (
            pd.Series(False, index=df.index),
            pd.Series(False, index=df.index),
            {},
            [],
        )

    # Signal bar opened at the first frame bar; 29 bars closed after it, so
    # even expiry_bars=29 has lapsed by evaluation time.
    first_bar_open = (BASE - timedelta(seconds=60 * 29)).isoformat()
    resting = _pending_order(
        metadata={
            "pending_entry_order_type": "stop",
            "pending_entry_level": 105.0,
            "pending_entry_expiry_bars": 29,
            "pending_entry_bar_open": first_bar_open,
        }
    )
    _patch_pending_ledger(monkeypatch, [resting])
    adapter = _resting_adapter([resting])
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(flat_strategy))

    asyncio.run(
        runner.run_once(
            [_deployment()], {"acct-1": adapter}, now=BASE + timedelta(seconds=70)
        )
    )

    assert sent == []
    assert adapter.cancelled == [({"old-sig", "old-bo"}, "AAPL")]


def test_pending_entry_expiry_bars_one_dies_after_one_closed_bar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation guard (#562): the bar-count bound is "may fill through the bar
    ``expiry_bars`` places after the signal bar", so with ``expiry_bars=1``
    the order survives the NEXT bar and dies when the one after it closes.
    An off-by-one (``+0`` instead of ``+1``) kills it on its own signal bar,
    and a ``+2`` keeps it a bar too long — neither shows up in the two-bar
    window the wider tests use."""
    from live_runner.ledger.store import LivePendingEntryOrder

    signal_id = "bars-one"
    order = LivePendingEntryOrder(
        signal_id=signal_id,
        broker_order_id="bo-bars-one",
        action="buy",
        symbol="AAPL",
        metadata={
            "pending_entry_order_type": "stop",
            "pending_entry_level": 105.0,
            "pending_entry_expiry_bars": 1,
            "pending_entry_bar_open": BASE.isoformat(),
        },
        filled_qty=0.0,
    )

    adapter = _resting_adapter([order])
    _patch_pending_ledger(monkeypatch, [order])
    path = _strategy_file(tmp_path, META)
    _sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_pending_entry_strategy))

    # Inside the window (one bar later, a moment before the second bar closes)
    # the order still rests: the sweep must not retire it early.
    inside_window = BASE + timedelta(seconds=119)
    asyncio.run(
        runner.run_once([_deployment()], {"acct-1": adapter}, now=inside_window)
    )
    assert adapter.cancelled == [], "expiry_bars=1 expired the order one bar early"

    # Past the window (the second bar after the signal bar has closed) it is
    # cancelled by name.
    outside_window = BASE + timedelta(seconds=121)
    asyncio.run(
        runner.run_once([_deployment()], {"acct-1": adapter}, now=outside_window)
    )
    assert adapter.cancelled == [
        ({"bars-one", "bo-bars-one"}, "AAPL")
    ], "expiry_bars=1 left the order resting past its window"


def test_pending_entry_within_expiry_window_stays_resting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pending order still inside its expiry window is neither cancelled
    nor duplicated."""

    def flat_strategy(df: pd.DataFrame, params: dict[str, Any]):
        return (
            pd.Series(False, index=df.index),
            pd.Series(False, index=df.index),
            {},
            [],
        )

    resting = _pending_order(
        metadata={
            "pending_entry_order_type": "stop",
            "pending_entry_level": 105.0,
            "pending_entry_expiry_bars": 500,
            "pending_entry_bar_open": BASE.isoformat(),
            "pending_entry_expiry_time": "2999-01-01T00:00:00+00:00",
        }
    )
    _patch_pending_ledger(monkeypatch, [resting])
    adapter = _resting_adapter([resting])
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(flat_strategy))

    asyncio.run(
        runner.run_once(
            [_deployment()], {"acct-1": adapter}, now=BASE + timedelta(seconds=70)
        )
    )

    assert sent == []
    assert adapter.cancelled == []


def test_malformed_pending_entry_is_cancelled_not_left_resting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A persisted pending whose contract cannot be parsed can never be
    expired by rule — the sweep cancels it outright rather than leaving it
    resting unmanaged forever (#562 review)."""

    def flat_strategy(df: pd.DataFrame, params: dict[str, Any]):
        return (
            pd.Series(False, index=df.index),
            pd.Series(False, index=df.index),
            {},
            [],
        )

    # expiry_bars=0 violates the >= 1 contract: pending_entry_spec raises.
    resting = _pending_order(
        metadata={
            "pending_entry_order_type": "stop",
            "pending_entry_level": 105.0,
            "pending_entry_expiry_bars": 0,
        }
    )
    _patch_pending_ledger(monkeypatch, [resting])
    adapter = _resting_adapter([resting])
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(flat_strategy))

    asyncio.run(
        runner.run_once(
            [_deployment()], {"acct-1": adapter}, now=BASE + timedelta(seconds=70)
        )
    )

    assert sent == []
    assert adapter.cancelled == [({"old-sig", "old-bo"}, "AAPL")]


def test_pending_entry_expiring_on_signal_bar_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``expires_index <= position`` would write ``expiry_bars < 1`` — a
    contract the gate's parser refuses. The runner skips the entry cleanly
    instead of emitting a signal that can only fail at submission."""
    from runner.engine_pkg.orders import OrderType
    from runner.engine_pkg.trading_engine import TradeEngine

    def flat_spec(self, row, i):
        return (OrderType.STOP, 105.0, i, None)  # expires_index == position

    monkeypatch.setattr(TradeEngine, "_entry_order_spec", flat_spec)
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_pending_entry_strategy))
    adapter = FakeAdapter(pending_entry_order_types=frozenset({"stop"}))

    asyncio.run(
        runner.run_once(
            [_deployment()], {"acct-1": adapter}, now=BASE + timedelta(seconds=70)
        )
    )

    assert sent == []


# ── G01: NotImplementedError capability branches ────────────────────────────


def test_adapter_serves_bars_requires_a_real_get_market_data_override() -> None:
    """An adapter that claims every timeframe but inherits the base
    ``get_market_data`` (which raises) serves no bars: the capability probe
    is the override itself, not the supports flag."""
    import live_runner.internal_strategy_runner as runner_mod

    class _ClaimsTimeframesNoFeed(FakeLiveAdapter):
        def supports_market_data_timeframe(self, timeframe: str) -> bool:
            return True

    assert runner_mod._adapter_serves_bars(_ClaimsTimeframesNoFeed(), "1m") is False


def test_working_order_ids_unsupported_disables_entries(tmp_path: Path) -> None:
    """``working_order_ids`` on the base default cannot prove which unfilled
    entries are dead, so the runner reports ``None`` (entries disabled)."""
    path = _strategy_file(tmp_path, META)
    _sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    deployment = _deployment()

    assert (
        asyncio.run(runner._working_order_ids(FakeLiveAdapter(), deployment)) is None
    )


def test_broker_held_symbols_unsupported_disables_entries(tmp_path: Path) -> None:
    """``get_positions`` on the base default cannot prove the book, so the
    runner reports ``None`` (entries disabled, exits still flow)."""
    path = _strategy_file(tmp_path, META)
    _sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    deployment = _deployment()

    assert (
        asyncio.run(runner._broker_held_symbols(FakeLiveAdapter(), deployment)) is None
    )


def test_lot_position_map_is_a_noop_without_the_resolver(tmp_path: Path) -> None:
    """An adapter on the base ``resolve_exit_position_target`` default cannot
    map lots to positions, so multi-lot symbols do not block entries here -
    the per-lot exit path fails closed on its own instead."""
    path = _strategy_file(tmp_path, META)
    _sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    deployment = _deployment()
    open_lots = {
        "AAPL": [
            {"signal_id": "entry-1", "qty": 1.0},
            {"signal_id": "entry-2", "qty": 2.0},
        ]
    }

    assert (
        asyncio.run(
            runner._lot_position_map_blocks_entries(
                FakeLiveAdapter(), deployment, open_lots
            )
        )
        is False
    )


# ── #562 review fixes: cap/supersede, partial fills, tick rounding, expiry ──
#
# Opus review findings on the pending-entry PR: a resting pending must not
# count against the per-symbol open-entry cap for its own cancel/replace; a
# partially filled pending's remainder must stay visible to expiry,
# supersede and the exit cancel; pending levels are rounded onto the
# instrument's tick without becoming more aggressive; and bar-count expiry is
# converted to an absolute instant at placement.


def _persist_resting_pending(database, deployment_id: str, *, action: str) -> str:
    """A persisted, broker-acknowledged pending entry row (real ledger)."""
    from tests.helpers.live_ledger import persist_pending_entry

    return persist_pending_entry(
        database,
        deployment_id,
        account_id="acct-1",
        action=action,
        timestamp=BASE - timedelta(minutes=5),
        broker_order_id="old-bo",
    )


def _broker_resting_adapter(working: set[str]):
    """Pending-capable adapter tracking broker working ids and cancels."""
    from tests.helpers.adapter import PendingCancelRecordingAdapter

    return PendingCancelRecordingAdapter(
        working,
        pending_entry_order_types=frozenset({"stop", "limit"}),
        frame=_bars(),
    )


def _run_with_db(
    tmp_path, adapter, deployment, strategy, isolated_db
) -> list[Any]:
    database, _engine, _dir = isolated_db
    del database  # rows were persisted by the test through the fixture
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(strategy))
    asyncio.run(
        runner.run_once(
            [deployment], {"acct-1": adapter}, now=BASE + timedelta(seconds=70)
        )
    )
    return sent


def test_same_side_resignal_replaces_resting_pending_with_default_cap(
    isolated_db, tmp_path
) -> None:
    """A resting pending must not count against ``internal_max_open_per_symbol``
    for its own cancel/replace: with the default cap of 1 the re-signal is
    evaluated, the stale pending cancelled, and the new one submitted."""
    database, _engine, _dir = isolated_db
    deployment = _deployment()
    old_id = _persist_resting_pending(database, str(deployment.id), action="buy")
    adapter = _broker_resting_adapter({old_id, "old-bo"})

    sent = _run_with_db(tmp_path, adapter, deployment, _pending_entry_strategy, isolated_db)

    assert adapter.cancelled == [{old_id, "old-bo"}], "old pending not cancelled"
    assert len(sent) == 1, "new pending not submitted"
    assert sent[0].metadata["pending_entry_order_type"] == "stop"


def test_a_superseding_signal_stamps_the_counted_pendings_it_retires(
    isolated_db, tmp_path
) -> None:
    """#562 decision (k)(a): the runner stamps the signal ids of the counted,
    fill-less resting pendings the signal supersedes, so the entry gate can
    free exactly those slots at the account and deployment caps."""
    from live_runner.pending_entries import PENDING_ENTRY_SUPERSEDES_KEY

    database, _engine, _dir = isolated_db
    deployment = _deployment()
    old_id = _persist_resting_pending(database, str(deployment.id), action="buy")
    adapter = _broker_resting_adapter({old_id, "old-bo"})

    sent = _run_with_db(tmp_path, adapter, deployment, _pending_entry_strategy, isolated_db)

    assert len(sent) == 1
    assert sent[0].metadata[PENDING_ENTRY_SUPERSEDES_KEY] == [old_id]


def test_a_signal_superseding_nothing_carries_no_stamp(isolated_db, tmp_path) -> None:
    """No resting pending, no stamp: the gate then frees nothing."""
    from live_runner.pending_entries import PENDING_ENTRY_SUPERSEDES_KEY

    _database, _engine, _dir = isolated_db
    deployment = _deployment()
    adapter = _broker_resting_adapter(set())

    sent = _run_with_db(tmp_path, adapter, deployment, _pending_entry_strategy, isolated_db)

    assert len(sent) == 1
    assert PENDING_ENTRY_SUPERSEDES_KEY not in sent[0].metadata


def _short_pending_strategy(df: pd.DataFrame, params: dict[str, Any]):
    entries = pd.Series(False, index=df.index)
    exits = pd.Series(False, index=df.index)
    entries.iloc[-1] = True
    indicators = _indicators(
        sl_price=[115.0] * 30,
        tp_price=[90.0] * 30,
        direction=["SHORT"] * 30,
        entry_stop=[100.0] * 30,
    )
    return entries, exits, indicators, []


def test_opposite_side_signal_cancels_resting_pending_with_default_cap(
    isolated_db, tmp_path
) -> None:
    """An opposite-direction signal cancels the resting pending and is then
    evaluated normally — the stale opposite-side order cannot fill."""
    database, _engine, _dir = isolated_db
    deployment = _deployment()
    old_id = _persist_resting_pending(database, str(deployment.id), action="buy")
    adapter = _broker_resting_adapter({old_id, "old-bo"})

    sent = _run_with_db(
        tmp_path, adapter, deployment, _short_pending_strategy, isolated_db
    )

    assert adapter.cancelled == [{old_id, "old-bo"}], "stale opposite pending kept"
    assert len(sent) == 1
    assert sent[0].action == "sell"


def test_refused_resignal_leaves_the_resting_pending(
    isolated_db, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Validate first, then cancel/replace: when the new signal is refused by
    the submission chokepoint the old resting pending stays."""
    import live_runner.internal_strategy_runner as runner_mod

    database, _engine, _dir = isolated_db
    deployment = _deployment()
    old_id = _persist_resting_pending(database, str(deployment.id), action="buy")
    adapter = _broker_resting_adapter({old_id, "old-bo"})

    async def refusing_submit(adapter, deployment, signal, pre_submit=None):
        return "refused"

    path = _strategy_file(tmp_path, META)
    runner = _runner(refusing_submit, path=path, module=_module_with(_pending_entry_strategy))
    asyncio.run(
        runner.run_once(
            [deployment], {"acct-1": adapter}, now=BASE + timedelta(seconds=70)
        )
    )

    assert adapter.cancelled == [], "pending cancelled for a refused signal"
    assert old_id in adapter.working
    del runner_mod


@pytest.mark.parametrize(
    ("expiry_indicator", "expected_bars", "expected_expiry_time"),
    [
        pytest.param(
            {"entry_expiry_bars": [2] * 30},
            2,
            # 1m bars: signal bar opens at BASE; expiry = BASE + 3 minutes.
            (BASE + timedelta(minutes=3)).isoformat(),
            id="bar-count-became-absolute",
        ),
        pytest.param(
            {
                "entry_expiry_bars": [500] * 30,
                "entry_expiry_time": ["2026-01-05T16:00:00+00:00"] * 30,
            },
            500,
            "2026-01-05T16:00:00+00:00",
            id="explicit-earlier-instant-wins",
        ),
    ],
)
def test_pending_entry_expiry_time_at_placement(
    tmp_path: Path,
    expiry_indicator: dict[str, list],
    expected_bars: int,
    expected_expiry_time: str,
) -> None:
    """Bar-count expiry is converted to an absolute instant at placement:
    ``pending_entry_expiry_time`` = signal bar open + (expiry_bars + 1)
    bars, so expiry no longer depends on the feed's history length. With
    both bounds set the engine expires at the earlier instant."""

    def strategy(df: pd.DataFrame, params: dict[str, Any]):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[-1] = True
        indicators = _indicators(
            sl_price=[95.0] * 30,
            tp_price=[110.0] * 30,
            direction=["LONG"] * 30,
            entry_stop=[105.0] * 30,
            **expiry_indicator,
        )
        return entries, exits, indicators, []

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(strategy))
    adapter = FakeAdapter(pending_entry_order_types=frozenset({"stop"}))

    asyncio.run(
        runner.run_once(
            [_deployment()], {"acct-1": adapter}, now=BASE + timedelta(seconds=70)
        )
    )

    assert len(sent) == 1
    metadata = sent[0].metadata
    assert metadata["pending_entry_expiry_bars"] == expected_bars
    assert metadata["pending_entry_expiry_time"] == expected_expiry_time


def _persist_pending_with_fill(
    database,
    deployment_id: str,
    *,
    filled_qty: float,
    expiry_time: str | None = None,
) -> str:
    """A persisted pending LIMIT with ``filled_qty`` of 10 already filled."""
    from tests.helpers.live_ledger import persist_pending_entry

    return persist_pending_entry(
        database,
        deployment_id,
        account_id="acct-1",
        action="buy",
        timestamp=BASE - timedelta(minutes=5),
        order_type="limit",
        broker_order_id=f"bo-{filled_qty}",
        requested_qty=10.0,
        filled_qty=filled_qty,
        expiry_time=expiry_time,
    )


def test_partially_filled_pending_remainder_is_still_expired(isolated_db) -> None:
    """A resting LIMIT can partially fill; the unfilled remainder still rests
    at the broker (GTC) and must stay visible to expiry, supersede and the
    #382 exit cancel."""
    database, _engine, _dir = isolated_db
    deployment_id = str(uuid.uuid4())
    # 3 of 10 filled, 7 still resting.
    signal_id = _persist_pending_with_fill(
        database,
        deployment_id,
        filled_qty=3.0,
        expiry_time=(BASE - timedelta(minutes=1)).isoformat(),
    )
    pending = database.list_live_deployment_pending_entry_orders(deployment_id, "AAPL")
    refs = database.list_live_deployment_unfilled_entry_order_refs(deployment_id, "AAPL")
    assert [p.signal_id for p in pending] == [signal_id], (
        f"remainder invisible to expiry/supersede (pending={pending}, exit refs={refs})"
    )
    assert signal_id in refs
    assert "bo-3.0" in refs


def test_fully_filled_pending_is_not_listed(isolated_db) -> None:
    """Once the persisted fill covers the requested quantity the remainder is
    provably gone: the row drops out of the pending view again."""
    database, _engine, _dir = isolated_db
    deployment_id = str(uuid.uuid4())
    _persist_pending_with_fill(database, deployment_id, filled_qty=10.0)
    assert database.list_live_deployment_pending_entry_orders(deployment_id, "AAPL") == []


# ── #562 re-check: pendings count toward the cap except what this signal
#    supersedes (Opus blocker on head 1fc4c342) ────────────────────────────


def test_REVIEW_market_entry_with_same_side_resting_pending_respects_default_cap(
    isolated_db, tmp_path
) -> None:
    """Review repro (opus 562b): with the default cap of 1, a market entry
    must not be submitted while a same-side pending rests un-cancelled —
    otherwise the pending can fill later and the deployment holds 2 lots."""
    database, _engine, _dir = isolated_db
    deployment = _deployment()
    old_id = _persist_resting_pending(database, str(deployment.id), action="buy")
    adapter = _broker_resting_adapter({old_id, "old-bo"})

    sent = _run_with_db(tmp_path, adapter, deployment, _entry_strategy, isolated_db)

    still_resting = old_id in adapter.working and not adapter.cancelled
    assert not (len(sent) == 1 and still_resting), (
        f"market entry submitted (sent={len(sent)}) while same-side pending "
        f"rests (cancelled={adapter.cancelled}) under cap 1"
    )


def test_REVIEW_filled_but_unbooked_pending_still_counts_against_cap(isolated_db) -> None:
    """Review repro (opus 562b): a pending that filled at the broker but whose
    fill is not yet booked (no longer working, broker holds the symbol) must
    still count as open — the #360 filled-but-unbooked fail-closed rule."""
    from live_runner.ledger.store import list_live_deployment_open_entry_counts_by_symbol

    database, _engine, _dir = isolated_db
    deployment = _deployment()
    _persist_resting_pending(database, str(deployment.id), action="buy")

    counts = list_live_deployment_open_entry_counts_by_symbol(
        str(deployment.id), working_order_ids=set(), broker_held_symbols={"AAPL"}
    )

    assert counts.get("AAPL") == 1, counts


@pytest.mark.parametrize("strategy_name", ["_entry_strategy", "_pending_entry_strategy"])
def test_REVIEW_filled_unbooked_pending_blocks_second_entry_end_to_end(
    isolated_db, tmp_path, strategy_name
) -> None:
    """Review repro (opus 562b): the pending filled at the broker (gone from
    the working list, broker holds AAPL) but the fill is not booked yet. With
    cap 1 no further entry may be submitted."""
    from tests.helpers.adapter import PendingCancelRecordingAdapter

    class _Held(PendingCancelRecordingAdapter):
        async def get_positions(self):
            return [{"symbol": "AAPL", "qty": 10.0}]

    database, _engine, _dir = isolated_db
    deployment = _deployment()
    _persist_resting_pending(database, str(deployment.id), action="buy")
    adapter = _Held(
        set(), pending_entry_order_types=frozenset({"stop", "limit"}), frame=_bars()
    )
    strategy = globals()[strategy_name]

    sent = _run_with_db(tmp_path, adapter, deployment, strategy, isolated_db)

    assert sent == [], f"second entry submitted on a cap-1 symbol already held: {sent}"


def test_REVIEW_CONTROL_filled_unbooked_market_entry_blocks_second_entry(
    isolated_db, tmp_path
) -> None:
    """Control: the same filled-but-unbooked shape for a plain MARKET entry row
    is blocked by the #360 held-symbol rule — so the pending path lost it."""
    from uuid import uuid4

    from tests.builders import make_live_signal
    from tests.conftest import seed_live_deployments
    from tests.helpers.adapter import PendingCancelRecordingAdapter

    class _Held(PendingCancelRecordingAdapter):
        async def get_positions(self):
            return [{"symbol": "AAPL", "qty": 10.0}]

    database, _engine, _dir = isolated_db
    deployment = _deployment()
    seed_live_deployments(database, [str(deployment.id)], account_id="acct-1")
    sig = make_live_signal(
        id=uuid4(), deployment_id=str(deployment.id), symbol="AAPL", action="buy",
        theoretical_price=99.0, timestamp=BASE - timedelta(minutes=5),
        metadata={"idempotency_key": uuid4().hex, "broker_order_id": "old-bo"},
    )
    sid, _ = database.save_live_signal(sig)
    assert database.set_live_signal_broker_order_id(sid, "old-bo")
    adapter = _Held(
        set(), pending_entry_order_types=frozenset({"stop", "limit"}), frame=_bars()
    )

    sent = _run_with_db(tmp_path, adapter, deployment, _entry_strategy, isolated_db)

    assert sent == []


# ── #562 re-check 3: the supersede subtraction may only remove pendings the
#    pass-level count actually counted; PAUSED sweep; global-cap clamp ────


@pytest.mark.parametrize("fail_call", [2, 3])
def test_unprovable_second_working_read_does_not_over_subtract(
    isolated_db, tmp_path, fail_call
) -> None:
    """Cap 1: a same-side BUY pending works (counted), and a dead SELL pending
    row with a broker id lingers (not working, symbol flat -> not counted).
    If the per-symbol working read fails after the pass-level read succeeded,
    the fallback lists every broker-id row — the dead SELL must NOT be
    subtracted from a count that never included it, or a market BUY passes
    cap 1 while the same-side BUY pending keeps resting -> 2 lots."""
    from tests.helpers.adapter import PendingCancelRecordingAdapter
    from tests.helpers.live_ledger import persist_pending_entry

    database, _engine, _dir = isolated_db
    deployment = _deployment()
    live_id = persist_pending_entry(
        database, str(deployment.id), account_id="acct-1", action="buy",
        timestamp=BASE - timedelta(minutes=5), broker_order_id="live-bo",
    )
    persist_pending_entry(
        database, str(deployment.id), account_id="acct-1", action="sell",
        timestamp=BASE - timedelta(minutes=6), broker_order_id="dead-bo",
    )

    class _Flaky(PendingCancelRecordingAdapter):
        calls = 0

        async def working_order_ids(self):
            type(self).calls += 1
            if type(self).calls == fail_call:
                raise RuntimeError("transient broker read failure")
            return set(self.working)

    adapter = _Flaky(
        {live_id, "live-bo"},
        pending_entry_order_types=frozenset({"stop", "limit"}),
        frame=_bars(),
    )

    sent = _run_with_db(tmp_path, adapter, deployment, _entry_strategy, isolated_db)

    still_resting = "live-bo" in adapter.working
    assert not (sent and still_resting), (
        f"market BUY submitted (sent={len(sent)}, calls={_Flaky.calls}) on cap 1 "
        f"while the same-side BUY pending still rests (cancelled={adapter.cancelled})"
    )


@pytest.mark.parametrize("strategy_name", ["_pending_entry_strategy", "_short_pending_strategy"])
def test_partially_filled_superseded_pending_still_counts(
    isolated_db, tmp_path, strategy_name
) -> None:
    """Cap 1: a BUY pending has 4 of 10 filled and its remainder still works.
    A new pending (same or opposite side) supersedes the remainder, but the
    filled 4 is a real open lot, so cap 1 must refuse the new entry."""
    from tests.helpers.live_ledger import persist_pending_entry

    database, _engine, _dir = isolated_db
    deployment = _deployment()
    sid = persist_pending_entry(
        database, str(deployment.id), account_id="acct-1", action="buy",
        timestamp=BASE - timedelta(minutes=5), broker_order_id="part-bo",
        requested_qty=10.0, filled_qty=4.0,
    )

    class _Held(type(_broker_resting_adapter(set()))):
        async def get_positions(self):
            return [{"symbol": "AAPL", "qty": 4.0}]

    adapter = _Held(
        {sid, "part-bo"},
        pending_entry_order_types=frozenset({"stop", "limit"}),
        frame=_bars(),
    )

    sent = _run_with_db(
        tmp_path, adapter, deployment, globals()[strategy_name], isolated_db
    )

    assert sent == [], f"new entry submitted over a partially filled lot: {sent}"


def _persist_filled_entry(
    database,
    deployment_id: str,
    *,
    symbol: str,
    action: str = "buy",
    qty: float = 1.0,
) -> str:
    """A persisted, fully filled plain entry row (a real open lot)."""
    from uuid import UUID

    from shared.models import LiveExecution
    from tests.builders import make_live_signal
    from tests.conftest import seed_live_deployments

    seed_live_deployments(database, [deployment_id], account_id="acct-1")
    timestamp = BASE - timedelta(minutes=10)
    sig = make_live_signal(
        id=uuid.uuid4(),
        deployment_id=deployment_id,
        symbol=symbol,
        action=action,  # type: ignore[arg-type]
        theoretical_price=99.0,
        timestamp=timestamp,
        metadata={
            "idempotency_key": uuid.uuid4().hex,
            "broker_order_id": f"bo-{symbol}",
        },
    )
    signal_id, created = database.save_live_signal(sig)
    assert created
    database.save_live_execution(
        LiveExecution(
            signal_id=UUID(signal_id),
            actual_price=99.0,
            filled_qty=qty,
            commission=0.0,
            timestamp=timestamp + timedelta(minutes=1),
            broker_order_id=f"bo-{symbol}",
        )
    )
    return signal_id


def test_superseded_pending_frees_engine_position_cap(isolated_db, tmp_path) -> None:
    """The supersede subtraction applies to ``TRADE_ENGINE_MAX_POSITIONS``
    too: four filled lots on other symbols plus this symbol's one working
    pending make 5 — the engine cap. The pending this signal supersedes
    frees its slot, so the replacement may submit."""
    database, _engine, _dir = isolated_db
    symbols = ["AAPL", "MSFT", "GOOG", "AMZN", "META"]
    deployment = _deployment(symbols=symbols)
    old_id = _persist_resting_pending(database, str(deployment.id), action="buy")
    for symbol in symbols[1:]:
        _persist_filled_entry(database, str(deployment.id), symbol=symbol)
    adapter = _broker_resting_adapter({old_id, "old-bo"})

    sent = _run_with_db(
        tmp_path, adapter, deployment, _pending_entry_strategy, isolated_db
    )

    assert len(sent) == 1, (
        f"supersede refused at the engine cap: sent={sent} "
        f"(cancelled={adapter.cancelled})"
    )
    assert sent[0].symbol == "AAPL"


def test_PAUSED_deployment_resting_pendings_are_cancelled(
    isolated_db, tmp_path
) -> None:
    """#562 decision (e): a PAUSED deployment's resting GTC pending is still
    live exposure the runner will never exit — every pass sweeps and cancels
    it, so a pause cannot leave an unmanaged order to fill later."""
    database, _engine, _dir = isolated_db
    deployment = _deployment(status="PAUSED")
    old_id = _persist_resting_pending(database, str(deployment.id), action="buy")
    adapter = _broker_resting_adapter({old_id, "old-bo"})

    sent = _run_with_db(
        tmp_path, adapter, deployment, _pending_entry_strategy, isolated_db
    )

    assert adapter.cancelled == [{old_id, "old-bo"}], (
        f"PAUSED deployment's resting pending not swept: cancelled={adapter.cancelled}"
    )
    assert sent == []


# ── #562 round on e5790f6c: hook fill-race, removed-symbol sweep ──────────


@pytest.mark.parametrize(
    "strategy_name", ["_pending_entry_strategy", "_short_pending_strategy"]
)
def test_pending_filled_between_count_and_hook_is_not_superseded_over_cap(
    isolated_db, tmp_path, strategy_name
) -> None:
    """Cap 1: a BUY pending works at the pass-level read (counted, then
    subtracted as 'superseded'). Before the pre-submit hook runs it FILLS:
    the hook's fresh working read no longer lists it, so nothing is cancelled
    and the new pending entry submits next to a real filled lot -> 2 lots
    (same side) or a hedge (opposite side) under cap 1."""
    from tests.helpers.adapter import PendingCancelRecordingAdapter

    database, _engine, _dir = isolated_db
    deployment = _deployment()
    old_id = _persist_resting_pending(database, str(deployment.id), action="buy")

    class _FillsBeforeHook(PendingCancelRecordingAdapter):
        calls = 0

        async def working_order_ids(self):
            type(self).calls += 1
            if type(self).calls >= 2:
                # The old pending filled after the pass-level read.
                self.working.clear()
            return set(self.working)

        async def get_positions(self):
            return (
                [{"symbol": "AAPL", "qty": 1.0}]
                if type(self).calls >= 2
                else []
            )

    adapter = _FillsBeforeHook(
        {old_id, "old-bo"},
        pending_entry_order_types=frozenset({"stop", "limit"}),
        frame=_bars(),
    )
    sent = _run_with_db(
        tmp_path, adapter, deployment, globals()[strategy_name], isolated_db
    )
    assert sent == [], (
        f"new entry submitted while the superseded pending had filled "
        f"(calls={_FillsBeforeHook.calls}, cancelled={adapter.cancelled})"
    )


def _exit_and_pending_strategy(df: pd.DataFrame, params: dict[str, Any]):
    """One bar carrying BOTH an exits signal and a new pending entry.

    Same-bar entries are appended after the exit, so the exit's #382 sweep
    runs first — this pass's own cancel is what the new entry's supersede
    hook must not mistake for a phantom fill."""
    entries = pd.Series(False, index=df.index)
    exits = pd.Series(False, index=df.index)
    entries.iloc[-1] = True
    exits.iloc[-1] = True
    indicators = _indicators(
        sl_price=[95.0] * 30,
        tp_price=[110.0] * 30,
        direction=["LONG"] * 30,
        entry_stop=[105.0] * 30,
    )
    return entries, exits, indicators, []


def test_exit_and_pending_entry_on_one_bar_re_arms(isolated_db, tmp_path) -> None:
    """#562 pre-mortem (moderate): the exit's #382 sweep retires this
    deployment's still-working entry orders for the symbol BEFORE the
    same-bar entry submits, so that entry's supersede hook sees its own
    pass's cancellation. Reading those rows as "no longer working" refuses
    the re-entry with "it may have filled" and the exit+re-entry pattern
    never re-arms — a silent failure with a misattributed alert."""
    from tests.helpers.adapter import PendingCancelRecordingAdapter

    database, _engine, _dir = isolated_db
    deployment = _deployment()
    old_id = _persist_resting_pending(database, str(deployment.id), action="buy")
    adapter = PendingCancelRecordingAdapter(
        {old_id, "old-bo"},
        pending_entry_order_types=frozenset({"stop", "limit"}),
        frame=_bars(),
    )

    sent = _run_with_db(
        tmp_path, adapter, deployment, _exit_and_pending_strategy, isolated_db
    )

    # The exit retired the resting pending...
    assert adapter.cancelled == [{old_id, "old-bo"}]
    # ...and the same-bar entry still went out instead of being refused for a
    # fill this pass itself caused.
    assert len(sent) == 2
    assert sent[0].metadata["signal_intent"] == "exit"
    assert sent[1].metadata["pending_entry_order_type"] == "stop"


def test_paused_sweep_names_the_unacked_rows_the_narrowing_drops(
    isolated_db, tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    """#562 pre-mortem (moderate): a deployment the runner stops managing
    (here PAUSED) whose pending row never got a broker ack cannot be named
    by a cancel when the working list is unprovable, so it would stay
    resting - fillable into a position nothing manages - with nothing
    saying so. The kill-switch halt already logs those rows by id; the
    paused sweep must not be quieter than its twin.
    """
    import logging

    from tests.helpers.adapter import PendingCancelRecordingAdapter
    from tests.helpers.live_ledger import persist_pending_entry

    database, _engine, _dir = isolated_db
    deployment = _deployment(status="PAUSED")
    acked_id = persist_pending_entry(
        database,
        str(deployment.id),
        account_id="acct-1",
        action="buy",
        timestamp=BASE - timedelta(minutes=5),
        broker_order_id="acked-bo",
    )
    unacked_id = persist_pending_entry(
        database,
        str(deployment.id),
        account_id="acct-1",
        action="buy",
        timestamp=BASE - timedelta(minutes=5),
        broker_order_id="",
        acknowledge=False,
    )

    class _WorkingReadDown(PendingCancelRecordingAdapter):
        async def working_order_ids(self):
            raise RuntimeError("working orders endpoint down")

    adapter = _WorkingReadDown(
        {acked_id, "acked-bo"}, pending_entry_order_types=frozenset({"stop", "limit"})
    )
    with caplog.at_level(logging.WARNING):
        _run_with_db(
            tmp_path, adapter, deployment, _pending_entry_strategy, isolated_db
        )

    named = [
        r
        for r in caplog.records
        if "narrowed to broker-acknowledged rows" in r.getMessage()
    ]
    assert named, [r.getMessage() for r in caplog.records]
    data = getattr(named[0], "data", None) or {}
    assert data["unacknowledged_pending_entries"] == [
        {"symbol": "AAPL", "signal_id": unacked_id}
    ]
    # The acked row is still the one the sweep targets.
    assert adapter.cancelled == [{acked_id, "acked-bo"}]


def test_an_empty_working_id_does_not_make_a_dead_pending_look_resting(
    isolated_db,
) -> None:
    """#562 pre-mortem (minor): the match set is built from non-empty ids.

    A third adapter whose ``working_order_ids()`` emits ``""`` would
    otherwise make every acked row match the working list, so a dead row
    counts as resting against the cap and every sweep re-cancels it forever.
    An unacknowledged row (the placement never got a broker id back) is the
    shape that proves it: with ``""`` in the working set it reads as resting
    only if the empty id is allowed to match.
    """
    from live_runner.internal_strategy_runner import InternalStrategyRunner
    from tests.helpers.adapter import PendingCancelRecordingAdapter
    from tests.helpers.live_ledger import persist_pending_entry

    database, _engine, _dir = isolated_db
    deployment = _deployment()
    persist_pending_entry(
        database,
        str(deployment.id),
        account_id="acct-1",
        action="buy",
        timestamp=BASE - timedelta(minutes=5),
        broker_order_id="",
        acknowledge=False,
    )
    adapter = PendingCancelRecordingAdapter(
        {""}, pending_entry_order_types=frozenset({"stop", "limit"})
    )
    runner = InternalStrategyRunner(
        submit_signal=_collect()[1],
        load_target=lambda name: (_ for _ in ()).throw(AssertionError(name)),
        load_module=lambda p, strategies_dir=None: {},
    )

    resting = asyncio.run(
        runner._pending_entry_orders(
            adapter, deployment, "AAPL", working_ids={""}
        )
    )

    assert resting == [], f"dead row read as resting: {resting}"


def test_an_unreadable_pending_level_skips_the_entry_and_keeps_the_exits(
    isolated_db, tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    """#562 pre-mortem (moderate): the pending level is STRATEGY data.

    A level the runner cannot convert (an empty string, a list) must skip
    that entry with the same report a missing level gets, never raise out of
    the per-position loop: the raise discards the symbol's already-queued
    exit intents for the tick and leaves ``_last_bar`` unadvanced, so every
    later pass re-hits it and the symbol's exits are never evaluated again
    while its position is left to the broker-side SL/TP alone.
    """
    import logging

    def strategy(df: pd.DataFrame, params: dict[str, Any]):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[-1] = True
        exits.iloc[-1] = True
        indicators = _indicators(
            sl_price=[95.0] * 30,
            tp_price=[110.0] * 30,
            direction=["LONG"] * 30,
            entry_stop=["not-a-level"] * 30,
        )
        return entries, exits, indicators, []

    database, _engine, _dir = isolated_db
    deployment = _deployment()
    _persist_filled_entry(database, str(deployment.id), symbol="AAPL", qty=1.0)
    adapter = _broker_resting_adapter(set())

    with caplog.at_level(logging.WARNING):
        sent = _run_with_db(tmp_path, adapter, deployment, strategy, isolated_db)

    # No entry signal (the level could not be read) ...
    assert [s.metadata.get("signal_intent") for s in sent] == ["exit"], sent
    # ... and the exit went out on the same bar, so the symbol is not stalled:
    # the engine's own parse refuses the level INSIDE the per-position guard,
    # which skips only that entry.
    assert any(
        "unreadable pending-entry keys" in record.getMessage()
        for record in caplog.records
    ), [record.getMessage() for record in caplog.records]


def test_an_unprovable_hook_time_working_read_refuses_the_entry(
    isolated_db, tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    """#562 pre-mortem (moderate): the supersede hook's FRESH working-order
    read is the last proof that a counted pending this signal retires is
    still resting. The pass-level read proved the same rows moments
    earlier; a transient broker failure on the hook's own read is what
    makes the difference, because the unprovable answer falls back to every
    broker-acknowledged row - and a pending that FILLED in between keeps
    its broker id, so it stays in the fallback, is not seen missing, and the
    entry would be submitted beside the lot the caps already subtracted.
    Refuse instead, exactly like the unreadable ledger read above."""
    import logging

    from tests.helpers.adapter import PendingCancelRecordingAdapter
    from tests.helpers.live_ledger import persist_pending_entry

    database, _engine, _dir = isolated_db
    deployment = _deployment()
    old_id = persist_pending_entry(
        database,
        str(deployment.id),
        account_id="acct-1",
        action="buy",
        timestamp=BASE - timedelta(minutes=5),
        broker_order_id="old-bo",
    )

    class _WorkingReadDownAtHook(PendingCancelRecordingAdapter):
        """The pass-level read answers; the hook's own read does not."""

        reads = 0

        async def working_order_ids(self):
            type(self).reads += 1
            if type(self).reads > 1:
                raise RuntimeError("working orders endpoint down")
            return set(self.working)

    adapter = _WorkingReadDownAtHook(
        {old_id, "old-bo"},
        pending_entry_order_types=frozenset({"stop", "limit"}),
        frame=_bars(),
    )
    with caplog.at_level(logging.ERROR):
        sent = _run_with_db(
            tmp_path, adapter, deployment, _pending_entry_strategy, isolated_db
        )

    assert sent == [], f"entry submitted on an unproven working read: {sent}"
    messages = [record.getMessage() for record in caplog.records]
    assert any("working orders" in message for message in messages), messages


def test_global_cap_not_over_subtracted_by_uncounted_pending(
    isolated_db, tmp_path
) -> None:
    """Engine cap 5: five filled lots on other symbols, AAPL flat with only a
    dead SELL pending row (broker id, not working). A market BUY on AAPL must
    be refused by TRADE_ENGINE_MAX_POSITIONS even if a second working read
    fails and the dead row is listed as 'superseded'."""
    from tests.helpers.adapter import PendingCancelRecordingAdapter
    from tests.helpers.live_ledger import persist_pending_entry

    database, _engine, _dir = isolated_db
    symbols = ["AAPL", "MSFT", "GOOG", "AMZN", "META", "NFLX"]
    deployment = _deployment(symbols=symbols)
    persist_pending_entry(
        database,
        str(deployment.id),
        account_id="acct-1",
        action="sell",
        timestamp=BASE - timedelta(minutes=6),
        broker_order_id="dead-bo",
    )
    for symbol in symbols[1:]:
        _persist_filled_entry(database, str(deployment.id), symbol=symbol)

    class _Flaky(PendingCancelRecordingAdapter):
        calls = 0

        async def working_order_ids(self):
            type(self).calls += 1
            if type(self).calls == 2:
                raise RuntimeError("transient broker read failure")
            return set(self.working)

        async def get_positions(self):
            return [{"symbol": s, "qty": 1.0} for s in symbols[1:]]

    adapter = _Flaky(
        set(),
        pending_entry_order_types=frozenset({"stop", "limit"}),
        frame=_bars(),
    )
    sent = _run_with_db(tmp_path, adapter, deployment, _entry_strategy, isolated_db)
    assert [s for s in sent if s.symbol == "AAPL"] == [], (
        f"engine cap leaked: {sent}"
    )


def test_pending_on_symbol_removed_from_config_is_cancelled(
    isolated_db, tmp_path
) -> None:
    """#562 pre-mortem: a pending resting on a symbol the ACTIVE deployment
    no longer lists is unreachable by ``_evaluate_symbol`` — the pass-start
    reconcile must cancel it before it can fill unmanaged."""
    from tests.helpers.live_ledger import persist_pending_entry

    database, _engine, _dir = isolated_db
    deployment = _deployment()  # lists only AAPL
    old_id = persist_pending_entry(
        database,
        str(deployment.id),
        account_id="acct-1",
        action="buy",
        symbol="MSFT",
        timestamp=BASE - timedelta(minutes=5),
        broker_order_id="old-bo",
    )
    adapter = _broker_resting_adapter({old_id, "old-bo"})

    sent = _run_with_db(
        tmp_path, adapter, deployment, _pending_entry_strategy, isolated_db
    )

    assert adapter.cancelled == [{old_id, "old-bo"}], (
        f"orphaned pending not cancelled: {adapter.cancelled}"
    )
    # The AAPL signal still evaluates normally.
    assert len(sent) == 1


@pytest.mark.parametrize("old_action", ["buy", "sell"])
def test_expired_pending_does_not_block_new_pending_same_pass(
    isolated_db, tmp_path, old_action
) -> None:
    """#562 re-check #5: cap 1 — a resting pending whose expiry passed is
    cancelled by this pass's expiry sweep; on the same pass the strategy
    re-arms with a new pending. The engine would place it (the old one
    expired), so the hook must not refuse it merely because the expired
    pending left the working list — the sweep cancelled it cleanly."""
    from tests.helpers.live_ledger import persist_pending_entry

    database, _engine, _dir = isolated_db
    deployment = _deployment()
    old_id = persist_pending_entry(
        database,
        str(deployment.id),
        account_id="acct-1",
        action=old_action,
        timestamp=BASE - timedelta(minutes=5),
        broker_order_id="old-bo",
        expiry_time="2020-01-01T00:00:00+00:00",
    )
    adapter = _broker_resting_adapter({old_id, "old-bo"})

    sent = _run_with_db(
        tmp_path, adapter, deployment, _pending_entry_strategy, isolated_db
    )

    assert adapter.cancelled and {old_id, "old-bo"} <= adapter.cancelled[0], (
        adapter.cancelled
    )
    assert len(sent) == 1, (
        f"re-armed pending refused after same-pass expiry: sent={sent}"
    )


def test_orphan_sweep_cancels_only_working_rows_once(
    isolated_db, tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    """#562 re-check #5: the orphan sweep must not re-cancel or re-warn for
    rows already gone from the broker — a dead ledger row (or one cancelled
    on an earlier pass) produces no cancel call and no 'Cancelling' warning
    while the working list is readable."""
    import logging

    from tests.helpers.live_ledger import persist_pending_entry

    database, _engine, _dir = isolated_db
    deployment = _deployment()  # lists only AAPL
    live_id = persist_pending_entry(
        database,
        str(deployment.id),
        account_id="acct-1",
        action="buy",
        symbol="MSFT",
        timestamp=BASE - timedelta(minutes=5),
        broker_order_id="live-bo",
    )
    dead_id = persist_pending_entry(
        database,
        str(deployment.id),
        account_id="acct-1",
        action="buy",
        symbol="MSFT",
        timestamp=BASE - timedelta(minutes=4),
        broker_order_id="dead-bo",
    )
    # Only the live row is working at the broker; dead_id is a dead ledger row.
    adapter = _broker_resting_adapter({live_id, "live-bo"})

    path = _strategy_file(tmp_path, META)
    _sent, submit = _collect()
    runner = _runner(
        submit, path=path, module=_module_with(_pending_entry_strategy)
    )

    with caplog.at_level(logging.WARNING):
        asyncio.run(
            runner.run_once(
                [deployment],
                {"acct-1": adapter},
                now=BASE + timedelta(seconds=70),
            )
        )
        asyncio.run(
            runner.run_once(
                [deployment],
                {"acct-1": adapter},
                now=BASE + timedelta(seconds=140),
            )
        )

    assert adapter.cancelled == [{live_id, "live-bo"}], (
        f"expected exactly one cancel of the working orphan: {adapter.cancelled}"
    )
    orphan_warnings = [
        r
        for r in caplog.records
        if "no longer configures" in r.getMessage()
    ]
    assert len(orphan_warnings) == 1, (
        f"expected one orphan warning across two passes: {orphan_warnings}"
    )
    warned_signal_ids = {
        (r.data or {}).get("signal_id") for r in orphan_warnings
    }
    assert warned_signal_ids == {live_id}, (
        f"dead row {dead_id} warned or live row missed: {warned_signal_ids}"
    )


def test_opted_out_deployment_resting_pendings_are_cancelled(
    isolated_db, tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    """#562 decision (h): opting out of the internal runner stops managing
    the deployment — the same rationale as the PAUSED sweep (decision e):
    a resting GTC pending would otherwise fill into a position nothing
    manages. The cancel goes through the shared sweep path and is reported
    once at ERROR."""
    import logging

    database, _engine, _dir = isolated_db
    deployment = _deployment(opted_in=False)
    old_id = _persist_resting_pending(database, str(deployment.id), action="buy")
    adapter = _broker_resting_adapter({old_id, "old-bo"})

    with caplog.at_level(logging.ERROR):
        sent = _run_with_db(
            tmp_path, adapter, deployment, _pending_entry_strategy, isolated_db
        )

    assert adapter.cancelled == [{old_id, "old-bo"}], (
        f"opted-out deployment's resting pending not cancelled: {adapter.cancelled}"
    )
    assert sent == []
    assert any(
        "pending" in r.getMessage().lower() for r in caplog.records
    ), "sweep of an unmanaged deployment's pendings was not reported"


def test_unusable_config_deployment_resting_pendings_are_cancelled(
    isolated_db, tmp_path
) -> None:
    """#562 decision (h): a deployment whose config cannot be parsed skips
    evaluation entirely — its resting pendings are cancelled through the
    same sweep path rather than left to fill unmanaged."""
    database, _engine, _dir = isolated_db
    deployment = _deployment(symbols=["*"])  # wildcard -> unusable config
    old_id = _persist_resting_pending(database, str(deployment.id), action="buy")
    adapter = _broker_resting_adapter({old_id, "old-bo"})

    sent = _run_with_db(
        tmp_path, adapter, deployment, _pending_entry_strategy, isolated_db
    )

    assert adapter.cancelled == [{old_id, "old-bo"}], (
        f"unusable-config deployment's resting pending not cancelled: "
        f"{adapter.cancelled}"
    )
    assert sent == []


# ── #562 round on 17769136: remaining unmanaged-skip sweeps + sweep logging ──


def test_strategy_load_failure_resting_pendings_are_cancelled(
    isolated_db, tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    """#562 decision (h), extended: a strategy that cannot be resolved, read
    or loaded skips evaluation entirely — no expiry sweep, no supersede — so
    its resting pendings are unmanaged and cancelled through the same sweep
    path, with a per-order WARNING naming the reason."""
    import logging

    database, _engine, _dir = isolated_db
    deployment = _deployment()
    old_id = _persist_resting_pending(database, str(deployment.id), action="buy")
    adapter = _broker_resting_adapter({old_id, "old-bo"})
    missing = tmp_path / "missing_strategy.py"
    sent, submit = _collect()
    runner = _runner(
        submit,
        path=missing,  # stat fails -> _bundle returns None
        module=_module_with(_pending_entry_strategy),
    )

    with caplog.at_level(logging.WARNING):
        asyncio.run(
            runner.run_once(
                [deployment],
                {"acct-1": adapter},
                now=BASE + timedelta(seconds=70),
            )
        )

    assert adapter.cancelled == [{old_id, "old-bo"}], (
        f"strategy-load-failure deployment's resting pending not cancelled: "
        f"{adapter.cancelled}"
    )
    assert sent == []
    warnings = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING
        and (getattr(r, "data", None) or {}).get("reason") == "strategy_load_failure"
    ]
    assert len(warnings) == 1, (
        f"expected one sweep WARNING for the cancelled pending: "
        f"{[(r.levelname, r.getMessage()) for r in caplog.records]}"
    )
    data = getattr(warnings[0], "data", None) or {}
    assert data["deployment_id"] == str(deployment.id)
    assert data["signal_id"] == old_id
    assert data["broker_order_id"] == "old-bo"


def test_adapter_cannot_serve_bars_resting_pendings_are_cancelled(
    isolated_db, tmp_path
) -> None:
    """#562 decision (h), extended: an adapter that cannot serve bars for the
    deployment's timeframe skips evaluation entirely, so resting pendings it
    cannot expire or supersede are cancelled through the same sweep path."""
    database, _engine, _dir = isolated_db
    deployment = _deployment()
    old_id = _persist_resting_pending(database, str(deployment.id), action="buy")
    adapter = _broker_resting_adapter({old_id, "old-bo"})
    adapter.supports_market_data_timeframe = lambda timeframe: False  # type: ignore[method-assign]

    sent = _run_with_db(
        tmp_path, adapter, deployment, _pending_entry_strategy, isolated_db
    )

    assert adapter.cancelled == [{old_id, "old-bo"}], (
        f"no-bars adapter deployment's resting pending not cancelled: "
        f"{adapter.cancelled}"
    )
    assert sent == []


def test_unmanaged_sweep_warns_per_cancelled_pending(
    isolated_db, tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    """#562 pre-mortem: the paused/opt-out/skip sweeps cancel live resting
    orders — each cancelled pending gets a WARNING carrying the deployment,
    symbol, order refs and the reason, so the clean path is never silent."""
    import logging

    database, _engine, _dir = isolated_db
    deployment = _deployment(status="PAUSED")
    old_id = _persist_resting_pending(database, str(deployment.id), action="buy")
    adapter = _broker_resting_adapter({old_id, "old-bo"})

    with caplog.at_level(logging.WARNING):
        _run_with_db(
            tmp_path, adapter, deployment, _pending_entry_strategy, isolated_db
        )

    assert adapter.cancelled == [{old_id, "old-bo"}]
    warnings = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING
        and (getattr(r, "data", None) or {}).get("reason") == "paused"
    ]
    assert len(warnings) == 1, (
        f"expected one sweep WARNING for the cancelled pending: "
        f"{[(r.levelname, r.getMessage()) for r in caplog.records]}"
    )
    data = getattr(warnings[0], "data", None) or {}
    assert data["deployment_id"] == str(deployment.id)
    assert data["symbol"] == "AAPL"
    assert data["signal_id"] == old_id
    assert data["broker_order_id"] == "old-bo"


def test_paused_pending_sweep_reports_when_no_adapter_can_serve(
    isolated_db, tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    """#562 pre-mortem (severe): a PAUSED deployment whose account has no
    connected adapter cannot run the pending sweep at all — a GTC pending it
    placed earlier may still rest at the broker and fill unmanaged. The gap
    must be named once, not skipped silently."""
    import logging

    database, _engine, _dir = isolated_db
    deployment = _deployment(status="PAUSED")
    _persist_resting_pending(database, str(deployment.id), action="buy")
    path = _strategy_file(tmp_path, META)
    _sent, _submit = _collect()
    runner = _runner(_submit, path=path, module=_module_with(_pending_entry_strategy))

    with caplog.at_level(logging.ERROR):
        asyncio.run(
            runner.run_once(
                [deployment], {}, now=BASE + timedelta(seconds=70)
            )
        )

    reports = [
        r
        for r in caplog.records
        if "no connected adapter" in r.getMessage()
        and (getattr(r, "data", None) or {}).get("deployment_id")
        == str(deployment.id)
    ]
    assert len(reports) == 1, (
        f"paused deployment with no adapter produced no gap report: "
        f"{[(r.levelname, r.getMessage()) for r in caplog.records]}"
    )


def test_paused_pending_sweep_reports_the_retirement_once(
    isolated_db, tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    """#562 pre-mortem (minor): the PAUSED branch discarded the sweep's
    return, so a deployment whose pendings were retired got only the
    per-cancel WARNINGs and none of the deployment-scoped retirement report
    the other unmanaged branches emit."""
    import logging

    database, _engine, _dir = isolated_db
    deployment = _deployment(status="PAUSED")
    old_id = _persist_resting_pending(database, str(deployment.id), action="buy")
    adapter = _broker_resting_adapter({old_id, "old-bo"})

    with caplog.at_level(logging.ERROR):
        _run_with_db(
            tmp_path, adapter, deployment, _pending_entry_strategy, isolated_db
        )

    assert adapter.cancelled == [{old_id, "old-bo"}]
    reports = [
        r
        for r in caplog.records
        if "resting pending entries were cancelled" in r.getMessage()
        and (getattr(r, "data", None) or {}).get("deployment_id")
        == str(deployment.id)
    ]
    assert len(reports) == 1, (
        f"paused sweep retired a pending with no retirement report: "
        f"{[(r.levelname, r.getMessage()) for r in caplog.records]}"
    )


def test_paused_pending_sweep_with_unclean_cancel_reports_no_retirement(
    isolated_db, tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    """#562 pre-mortem (moderate): the sweep returned True whenever a cancel
    was *attempted*, so an unsettled cancel still produced the "were
    cancelled" retirement report. The report must wait for a provably clean
    sweep; the unsettled pass reports only the retry ERROR."""
    import logging

    from live_runner.base_adapter import ControlOutcome

    database, _engine, _dir = isolated_db
    deployment = _deployment(status="PAUSED")
    old_id = _persist_resting_pending(database, str(deployment.id), action="buy")
    adapter = _broker_resting_adapter({old_id, "old-bo"})

    async def unclean_cancel(order_refs, *, symbol):
        refs = {str(ref) for ref in order_refs}
        adapter.cancelled.append(refs)
        return ControlOutcome(completed=0, pending_cancel=sorted(refs))

    adapter.cancel_orders = unclean_cancel  # type: ignore[method-assign]

    with caplog.at_level(logging.ERROR):
        _run_with_db(
            tmp_path, adapter, deployment, _pending_entry_strategy, isolated_db
        )

    assert adapter.cancelled, "sweep never attempted the cancel"
    reports = [
        r
        for r in caplog.records
        if "were cancelled" in r.getMessage()
        and (getattr(r, "data", None) or {}).get("deployment_id")
        == str(deployment.id)
    ]
    assert reports == [], (
        f"unclean sweep still reported a retirement: "
        f"{[(r.levelname, r.getMessage()) for r in caplog.records]}"
    )
    unsettled = [
        r
        for r in caplog.records
        if "Unmanaged deployment pending-entry sweep left refs unsettled"
        in r.getMessage()
    ]
    assert len(unsettled) == 1


@pytest.mark.parametrize("old_action", ["buy", "sell"])
def test_outstanding_expiry_cancel_stays_counted_and_refuses(
    isolated_db, tmp_path, old_action
) -> None:
    """#562 fail-closed pin: the expiry sweep's cancel is accepted but left
    ``pending_cancel`` (may still fill), and the order then fills — it is
    gone from the working list by the hook's fresh read. The expired pending
    must stay counted so the hook refuses the same-pass re-arm; otherwise the
    new pending rests on top of a position the cap already spent."""
    from live_runner.base_adapter import ControlOutcome
    from tests.helpers.live_ledger import persist_pending_entry

    database, _engine, _dir = isolated_db
    deployment = _deployment()
    old_id = persist_pending_entry(
        database,
        str(deployment.id),
        account_id="acct-1",
        action=old_action,
        timestamp=BASE - timedelta(minutes=5),
        broker_order_id="old-bo",
        expiry_time="2020-01-01T00:00:00+00:00",
    )
    adapter = _broker_resting_adapter({old_id, "old-bo"})

    async def cancel_then_fill(order_refs, *, symbol):
        refs = {str(ref) for ref in order_refs}
        adapter.cancelled.append(refs)
        adapter.working -= refs  # it filled: no longer working
        return ControlOutcome(completed=0, pending_cancel=sorted(refs))

    adapter.cancel_orders = cancel_then_fill  # type: ignore[method-assign]

    sent = _run_with_db(
        tmp_path, adapter, deployment, _pending_entry_strategy, isolated_db
    )

    assert adapter.cancelled, "expiry sweep never cancelled"
    assert sent == [], (
        f"re-arm submitted over a may-have-filled expired pending: {sent}"
    )


def test_bar_count_expiry_on_session_bound_symbol_warns_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """#527 contract: bar-count expiry on a session-bound symbol approximates
    session gaps on the nominal bar grid — the divergence is surfaced as a
    warning, once per deployment per symbol, not silently."""

    def strategy(df: pd.DataFrame, params: dict[str, Any]):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[-1] = True
        indicators = _indicators(
            sl_price=[95.0] * 30,
            tp_price=[110.0] * 30,
            direction=["LONG"] * 30,
            entry_stop=[105.0] * 30,
            entry_expiry_bars=[2] * 30,
        )
        return entries, exits, indicators, []

    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(strategy))
    adapter = FakeAdapter(pending_entry_order_types=frozenset({"stop"}))

    with caplog.at_level("WARNING"):
        asyncio.run(
            runner.run_once(
                [_deployment()],
                {"acct-1": adapter},
                now=BASE + timedelta(seconds=70),
            )
        )

    assert len(sent) == 1
    # The absolute stamp is the NOMINAL-grid conversion - bar_open +
    # (expiry_bars + 1) bars - which is the documented approximation of a
    # session-gapped window, so a reader can see the divergence rather than
    # infer it.
    assert sent[0].metadata["pending_entry_expiry_time"] == (
        BASE + timedelta(minutes=3)
    ).isoformat()
    warnings = [
        record
        for record in caplog.records
        if "bar-count expiry" in record.getMessage()
    ]
    assert len(warnings) == 1


def test_pending_type_the_adapter_lacks_is_skipped_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """#527: the capability check is per order type — an adapter declaring
    only ``limit`` must skip a stop pending loudly, not degrade it to a
    market entry or let it reach the broker."""
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(
        submit, path=path, module=_module_with(_pending_entry_strategy)
    )
    adapter = FakeAdapter(pending_entry_order_types=frozenset({"limit"}))

    with caplog.at_level("WARNING"):
        asyncio.run(
            runner.run_once(
                [_deployment()],
                {"acct-1": adapter},
                now=BASE + timedelta(seconds=70),
            )
        )

    assert sent == []
    assert any(
        "cannot carry" in record.getMessage() for record in caplog.records
    )


def test_a_no_match_exit_cancel_that_filled_refuses_the_same_bar_reentry(
    isolated_db, tmp_path
) -> None:
    """Opus bundle 129 B2: the pending FILLED between the pass's working
    read and the exit sweep's cancel, so the cancel's own listing matches
    nothing and reports every ref ``unmatched`` with nothing outstanding.
    That proves no retirement: the re-entry's hook must still see the
    vanished counted pending and refuse."""
    from live_runner.base_adapter import ControlOutcome
    from tests.helpers.adapter import PendingCancelRecordingAdapter

    class _FilledBeforeCancel(PendingCancelRecordingAdapter):
        async def cancel_orders(self, order_refs, *, symbol):
            refs = {str(ref) for ref in order_refs}
            self.cancelled.append(refs)
            self.working -= refs  # it filled: no longer working
            return ControlOutcome(unmatched=tuple(sorted(refs)))

    database, _engine, _dir = isolated_db
    deployment = _deployment()
    old_id = _persist_resting_pending(database, str(deployment.id), action="buy")
    adapter = _FilledBeforeCancel(
        {old_id, "old-bo"},
        pending_entry_order_types=frozenset({"stop", "limit"}),
        frame=_bars(),
    )
    sent = _run_with_db(
        tmp_path, adapter, deployment, _exit_and_pending_strategy, isolated_db
    )
    assert [s.metadata.get("signal_intent") for s in sent] == ["exit"], sent


@pytest.mark.parametrize("old_action", ["buy", "sell"])
def test_a_no_match_expiry_cancel_that_filled_refuses_the_same_pass_rearm(
    isolated_db, tmp_path, old_action
) -> None:
    """Opus bundle 129 B2, expiry-sweep twin: the expired pending fills just
    before the expiry cancel lists open orders, so every ref comes back
    ``unmatched`` with nothing outstanding. It stays counted and the hook
    refuses the same-pass re-arm."""
    from live_runner.base_adapter import ControlOutcome
    from tests.helpers.live_ledger import persist_pending_entry

    database, _engine, _dir = isolated_db
    deployment = _deployment()
    old_id = persist_pending_entry(
        database,
        str(deployment.id),
        account_id="acct-1",
        action=old_action,
        timestamp=BASE - timedelta(minutes=5),
        broker_order_id="old-bo",
        expiry_time="2020-01-01T00:00:00+00:00",
    )
    adapter = _broker_resting_adapter({old_id, "old-bo"})

    async def filled_then_no_match(order_refs, *, symbol):
        refs = {str(ref) for ref in order_refs}
        adapter.cancelled.append(refs)
        adapter.working -= refs  # it filled: no longer working
        return ControlOutcome(unmatched=tuple(sorted(refs)))

    adapter.cancel_orders = filled_then_no_match  # type: ignore[method-assign]

    sent = _run_with_db(
        tmp_path, adapter, deployment, _pending_entry_strategy, isolated_db
    )

    assert adapter.cancelled, "expiry sweep never cancelled"
    assert sent == [], (
        f"re-arm submitted over a may-have-filled expired pending: {sent}"
    )


def test_a_supersede_cancel_that_matched_nothing_refuses_the_entry(
    isolated_db, tmp_path
) -> None:
    """Opus bundle 130 C2: the resting pending is still working at the
    hook's fresh read but FILLS before the supersede cancel lists open
    orders, so the cancel matches nothing (every ref ``unmatched``, nothing
    outstanding). That proves no retirement: the hook refuses the new entry
    instead of submitting it beside the fill."""
    from live_runner.base_adapter import ControlOutcome

    database, _engine, _dir = isolated_db
    deployment = _deployment()
    old_id = _persist_resting_pending(database, str(deployment.id), action="buy")
    adapter = _broker_resting_adapter({old_id, "old-bo"})

    async def filled_then_no_match(order_refs, *, symbol):
        refs = {str(ref) for ref in order_refs}
        adapter.cancelled.append(refs)
        adapter.working -= refs  # it filled: no longer working
        return ControlOutcome(unmatched=tuple(sorted(refs)))

    adapter.cancel_orders = filled_then_no_match  # type: ignore[method-assign]
    sent = _run_with_db(
        tmp_path, adapter, deployment, _pending_entry_strategy, isolated_db
    )

    assert adapter.cancelled, "supersede never cancelled"
    assert sent == [], f"new pending submitted beside a filled one: {sent}"


def test_a_supersede_cancel_of_an_executed_pending_refuses_the_entry(
    isolated_db, tmp_path
) -> None:
    """Opus bundle 131 D1/D2: the counted, fill-less pending partially filled
    (or filled instead of cancelling) before the supersede cancel; the cancel
    acted on it, but its refs come back ``executed``. Its slot was freed as
    fill-less, so the hook refuses the new entry."""
    from live_runner.base_adapter import ControlOutcome

    database, _engine, _dir = isolated_db
    deployment = _deployment()
    old_id = _persist_resting_pending(database, str(deployment.id), action="buy")
    adapter = _broker_resting_adapter({old_id, "old-bo"})

    async def executed_cancel(order_refs, *, symbol):
        refs = {str(ref) for ref in order_refs}
        adapter.cancelled.append(refs)
        adapter.working -= refs
        return ControlOutcome(completed=1, executed=tuple(sorted(refs)))

    adapter.cancel_orders = executed_cancel  # type: ignore[method-assign]
    sent = _run_with_db(
        tmp_path, adapter, deployment, _pending_entry_strategy, isolated_db
    )

    assert adapter.cancelled, "supersede never cancelled"
    assert sent == [], f"new pending submitted beside an executed one: {sent}"


def test_an_executed_exit_cancel_refuses_the_same_bar_reentry(
    isolated_db, tmp_path
) -> None:
    """Opus bundle 131 D1/D2, exit-sweep twin: the exit sweep's cancel acted
    on the pending but it had executed quantity, so it is not reported as
    retired and the same-bar re-entry's hook refuses."""
    from live_runner.base_adapter import ControlOutcome
    from tests.helpers.adapter import PendingCancelRecordingAdapter

    class _ExecutedCancel(PendingCancelRecordingAdapter):
        async def cancel_orders(self, order_refs, *, symbol):
            refs = {str(ref) for ref in order_refs}
            self.cancelled.append(refs)
            self.working -= refs
            return ControlOutcome(completed=1, executed=tuple(sorted(refs)))

    database, _engine, _dir = isolated_db
    deployment = _deployment()
    old_id = _persist_resting_pending(database, str(deployment.id), action="buy")
    adapter = _ExecutedCancel(
        {old_id, "old-bo"},
        pending_entry_order_types=frozenset({"stop", "limit"}),
        frame=_bars(),
    )
    sent = _run_with_db(
        tmp_path, adapter, deployment, _exit_and_pending_strategy, isolated_db
    )
    assert [s.metadata.get("signal_intent") for s in sent] == ["exit"], sent


@pytest.mark.parametrize("old_action", ["buy", "sell"])
def test_an_executed_expiry_cancel_refuses_the_same_pass_rearm(
    isolated_db, tmp_path, old_action
) -> None:
    """Opus bundle 131 D1/D2, expiry-sweep twin."""
    from live_runner.base_adapter import ControlOutcome
    from tests.helpers.live_ledger import persist_pending_entry

    database, _engine, _dir = isolated_db
    deployment = _deployment()
    old_id = persist_pending_entry(
        database,
        str(deployment.id),
        account_id="acct-1",
        action=old_action,
        timestamp=BASE - timedelta(minutes=5),
        broker_order_id="old-bo",
        expiry_time="2020-01-01T00:00:00+00:00",
    )
    adapter = _broker_resting_adapter({old_id, "old-bo"})

    async def executed_cancel(order_refs, *, symbol):
        refs = {str(ref) for ref in order_refs}
        adapter.cancelled.append(refs)
        adapter.working -= refs
        return ControlOutcome(completed=1, executed=tuple(sorted(refs)))

    adapter.cancel_orders = executed_cancel  # type: ignore[method-assign]
    sent = _run_with_db(
        tmp_path, adapter, deployment, _pending_entry_strategy, isolated_db
    )
    assert adapter.cancelled, "expiry sweep never cancelled"
    assert sent == [], f"re-arm submitted over an executed pending: {sent}"


def _exit_and_huge_expiry_strategy(df: pd.DataFrame, params: dict[str, Any]):
    entries = pd.Series(False, index=df.index)
    exits = pd.Series(False, index=df.index)
    entries.iloc[-1] = True
    exits.iloc[-1] = True
    indicators = _indicators(
        sl_price=[95.0] * 30,
        tp_price=[110.0] * 30,
        direction=["LONG"] * 30,
        entry_stop=[105.0] * 30,
        entry_expiry_bars=[10**12] * 30,
    )
    return entries, exits, indicators, []


def test_a_bar_count_expiry_above_the_cap_skips_only_the_entry(
    isolated_db, tmp_path
) -> None:
    """Opus bundle 129 B1: an engine ``entry_expiry_bars`` above
    ``PENDING_ENTRY_MAX_EXPIRY_BARS`` overflowed the runner's
    ``pd.Timedelta`` before the gate's parser ever ran, discarding the same
    bar's exit with it. The runner skips only the pending entry."""
    from tests.helpers.adapter import PendingCancelRecordingAdapter

    database, _engine, _dir = isolated_db
    deployment = _deployment()
    old_id = _persist_resting_pending(database, str(deployment.id), action="buy")
    adapter = PendingCancelRecordingAdapter(
        {old_id, "old-bo"},
        pending_entry_order_types=frozenset({"stop", "limit"}),
        frame=_bars(),
    )
    sent = _run_with_db(
        tmp_path, adapter, deployment, _exit_and_huge_expiry_strategy, isolated_db
    )
    assert [s.metadata.get("signal_intent") for s in sent] == ["exit"], sent


def test_an_unsettled_exit_cancel_that_filled_refuses_the_same_bar_reentry(
    isolated_db, tmp_path
) -> None:
    """A bar carries an exit and a new pending entry; the #382 sweep's
    cancel races a broker-side fill and the broker answers ``unknown``
    while the order leaves the working list because it FILLED. The
    re-entry's hook must still see the vanished counted pending and
    refuse — an unsettled cancel cannot explain the disappearance."""
    from live_runner.base_adapter import ControlOutcome
    from tests.helpers.adapter import PendingCancelRecordingAdapter

    class _CancelRacesFill(PendingCancelRecordingAdapter):
        async def cancel_orders(self, order_refs, *, symbol):
            refs = {str(ref) for ref in order_refs}
            self.cancelled.append(refs)
            self.working -= refs  # it filled: no longer working
            return ControlOutcome(unknown=tuple(sorted(refs)))

    database, _engine, _dir = isolated_db
    deployment = _deployment()
    old_id = _persist_resting_pending(database, str(deployment.id), action="buy")
    adapter = _CancelRacesFill(
        {old_id, "old-bo"},
        pending_entry_order_types=frozenset({"stop", "limit"}),
        frame=_bars(),
    )
    sent = _run_with_db(
        tmp_path, adapter, deployment, _exit_and_pending_strategy, isolated_db
    )
    assert [s.metadata.get("signal_intent") for s in sent] == ["exit"], sent


def test_an_executed_target_booked_between_the_reads_still_refuses(
    isolated_db, tmp_path, monkeypatch
) -> None:
    """Opus bundle 132 E1: the pass read counted P fill-less (its slot was
    freed), P partially fills and is booked before the hook's fresh read, and
    the cancel reports it executed. The exemption for booked fills must come
    from the snapshot that freed the slot, so the hook still refuses."""
    import dataclasses

    from live_runner.base_adapter import ControlOutcome
    from live_runner.internal_strategy_runner import InternalStrategyRunner

    database, _engine, _dir = isolated_db
    deployment = _deployment()
    old_id = _persist_resting_pending(database, str(deployment.id), action="buy")
    adapter = _broker_resting_adapter({old_id, "old-bo"})

    real = InternalStrategyRunner._pending_entry_orders

    async def booked_on_fresh_read(self, *args, **kwargs):
        rows = await real(self, *args, **kwargs)
        if kwargs.get("require_working_proof") and rows is not None:
            return [dataclasses.replace(r, filled_qty=1.0) for r in rows]
        return rows

    monkeypatch.setattr(
        InternalStrategyRunner, "_pending_entry_orders", booked_on_fresh_read
    )

    async def executed_cancel(order_refs, *, symbol):
        refs = {str(ref) for ref in order_refs}
        adapter.cancelled.append(refs)
        adapter.working -= refs
        return ControlOutcome(completed=1, executed=tuple(sorted(refs)))

    adapter.cancel_orders = executed_cancel  # type: ignore[method-assign]
    sent = _run_with_db(
        tmp_path, adapter, deployment, _pending_entry_strategy, isolated_db
    )
    assert adapter.cancelled, "supersede never cancelled"
    assert sent == [], f"new pending submitted beside an executed one: {sent}"


# ── #593: hedged dead unfilled entry vs a sibling's position ─────────────────


class _OwnedResolvingAdapter(FakeAdapter):
    """Hedged FakeAdapter whose ``resolve_owned_positions`` classifies the
    book from a fixed ``OwnedPositionsResolution`` (#593)."""

    def __init__(
        self,
        *args: Any,
        resolution: Any = None,
        resolve_error: Exception | None = None,
        acct_type: Any = "hedged",
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._resolution = resolution
        self._resolve_error = resolve_error
        self._acct_type = acct_type
        self.resolve_calls: list[set[str]] = []

    async def account_type(self) -> Any:
        return self._acct_type

    resolve_attempts = 0
    positions_reads = 0
    require_lock_for_positions = False

    async def get_positions(self) -> Any:
        from live_runner.account_order_lock import account_lock_held_by_current_task

        self.positions_reads += 1
        if self.require_lock_for_positions:
            # The narrowing's reads rewrite the position maps too.
            assert account_lock_held_by_current_task("acct-1")
        return await super().get_positions()

    async def resolve_owned_positions(self, owned_entry_signal_ids: Any) -> Any:
        from live_runner.account_order_lock import account_lock_held_by_current_task

        # The adapter contract: the caller holds the account's
        # order-placement lock (the call rewrites the position maps).
        assert account_lock_held_by_current_task("acct-1")
        self.resolve_attempts += 1
        self.resolve_calls.append(set(owned_entry_signal_ids))
        if self._resolve_error is not None:
            raise self._resolve_error
        return self._resolution


def _dead_entry_rig(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    adapter: Any,
) -> tuple[list[Any], list[set[str] | None]]:
    """One dead (not working, fill-less) AAPL entry ``sig-dead`` whose order
    ``bo-dead`` the broker no longer lists; the counts read records the
    ``broker_held_symbols`` the runner hands it and returns the real count
    rule's verdict for that one entry (open iff AAPL is held)."""
    import live_runner.internal_strategy_runner as runner_mod
    from live_runner.ledger.store import LiveUnfilledEntryOrder

    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_unfilled_entry_order_refs",
        lambda deployment_id: {"bo-dead", "sig-dead"},
    )
    monkeypatch.setattr(
        runner_mod,
        "list_live_deployment_unfilled_entry_orders",
        lambda deployment_id: [
            LiveUnfilledEntryOrder(
                signal_id="sig-dead", symbol="AAPL", refs=("bo-dead", "sig-dead")
            )
        ],
    )
    seen_held: list[set[str] | None] = []

    def fake_counts(deployment_id, working_order_ids=None, broker_held_symbols=None):
        held = set(broker_held_symbols) if broker_held_symbols is not None else None
        seen_held.append(held)
        return {"AAPL": 1} if held is None or "AAPL" in held else {}

    monkeypatch.setattr(
        runner_mod, "list_live_deployment_open_entry_counts_by_symbol", fake_counts
    )
    adapter.working_ids = set()
    path = _strategy_file(tmp_path, META)
    sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_entry_strategy))
    _guard_pass(runner, [_deployment()], adapter, BASE + timedelta(seconds=70))
    return sent, seen_held


def test_hedged_dead_entry_is_not_held_by_a_siblings_position(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#593: on a proven-hedged account, a sibling deployment's AAPL position
    (proven foreign: its opener is not this deployment's dead entry) must not
    make the dead entry count as open — the next entry submits."""
    from live_runner.base_adapter import OwnedPositionsResolution

    adapter = _OwnedResolvingAdapter(
        resolution=OwnedPositionsResolution(
            owned_position_ids=(), unresolved=(), foreign_position_ids=(77,)
        )
    )
    adapter.positions = [{"symbol": "AAPL", "qty": 5.0, "position_id": 77}]

    sent, seen_held = _dead_entry_rig(tmp_path, monkeypatch, adapter)

    assert adapter.resolve_calls == [{"sig-dead"}]
    assert seen_held == [set()]
    assert len(sent) == 1


def test_hedged_dead_entry_own_position_still_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The #360 protection stays: when the position on AAPL was opened by the
    dead entry itself (filled but not yet booked) the symbol stays held."""
    from live_runner.base_adapter import OwnedPositionsResolution

    adapter = _OwnedResolvingAdapter(
        resolution=OwnedPositionsResolution(
            owned_position_ids=(77,), unresolved=(), foreign_position_ids=(78,)
        )
    )
    adapter.positions = [
        {"symbol": "AAPL", "qty": 5.0, "position_id": 77},
        {"symbol": "AAPL", "qty": 3.0, "position_id": 78},
    ]

    sent, seen_held = _dead_entry_rig(tmp_path, monkeypatch, adapter)

    assert seen_held == [{"AAPL"}]
    assert sent == []


@pytest.mark.parametrize(
    "case",
    ["unresolved", "resolve_raises", "row_without_position_id", "new_position"],
)
def test_hedged_dead_entry_unproven_foreignness_keeps_the_symbol_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Narrowing needs positive proof per position. An unresolved position,
    a failed resolution, a row with no position id, or a position the
    resolution never classified all keep the symbol-level check."""
    from live_runner.base_adapter import OwnedPositionsResolution

    resolution = OwnedPositionsResolution(
        owned_position_ids=(), unresolved=(), foreign_position_ids=(77,)
    )
    positions: list[dict[str, Any]] = [
        {"symbol": "AAPL", "qty": 5.0, "position_id": 77}
    ]
    error: Exception | None = None
    if case == "unresolved":
        # An unresolved position ON the candidate symbol is never proven
        # foreign, so the symbol stays held.
        resolution = OwnedPositionsResolution(
            owned_position_ids=(),
            unresolved=("position 78:no-opening-order",),
            foreign_position_ids=(77,),
        )
        positions.append({"symbol": "AAPL", "qty": 2.0, "position_id": 78})
    elif case == "resolve_raises":
        error = RuntimeError("order list unreadable")
    elif case == "row_without_position_id":
        positions.append({"symbol": "AAPL", "qty": 2.0})
    else:
        positions.append({"symbol": "AAPL", "qty": 2.0, "position_id": 79})
    adapter = _OwnedResolvingAdapter(resolution=resolution, resolve_error=error)
    adapter.positions = positions

    sent, seen_held = _dead_entry_rig(tmp_path, monkeypatch, adapter)

    assert seen_held == [{"AAPL"}]
    assert sent == []


@pytest.mark.parametrize("acct_type", ["netted", None])
def test_non_hedged_dead_entry_keeps_the_symbol_level_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, acct_type: Any
) -> None:
    """Netted (or unreadable) accounts keep the symbol-level check: one
    position there can merge several deployments' entries, so foreignness
    is never proven by position."""
    from live_runner.base_adapter import OwnedPositionsResolution

    adapter = _OwnedResolvingAdapter(
        resolution=OwnedPositionsResolution(
            owned_position_ids=(), unresolved=(), foreign_position_ids=(77,)
        ),
        acct_type=acct_type,
    )
    adapter.positions = [{"symbol": "AAPL", "qty": 5.0, "position_id": 77}]

    sent, seen_held = _dead_entry_rig(tmp_path, monkeypatch, adapter)

    assert adapter.resolve_calls == []
    assert seen_held == [{"AAPL"}]
    assert sent == []


def _dead_order(signal_id: str, symbol: str, *, broker_order_id: str | None = None):
    from live_runner.ledger.store import LiveUnfilledEntryOrder

    refs = (signal_id,) if broker_order_id is None else (broker_order_id, signal_id)
    return LiveUnfilledEntryOrder(signal_id=signal_id, symbol=symbol, refs=refs)


def _narrow(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    adapter: Any,
    orders: list[Any],
    held: set[str],
    working: set[str] = frozenset(),  # type: ignore[assignment]
    runner: InternalStrategyRunner | None = None,
) -> tuple[set[str], InternalStrategyRunner]:
    """Call ``_drop_proven_foreign_symbols`` directly over ``orders``."""
    import live_runner.internal_strategy_runner as runner_mod

    monkeypatch.setattr(
        runner_mod, "list_live_deployment_unfilled_entry_orders", lambda _d: orders
    )
    if runner is None:
        _, submit = _collect()
        runner = _runner(
            submit,
            path=_strategy_file(tmp_path, META),
            module=_module_with(_entry_strategy),
        )
    deployment = _deployment()
    deployment.id = uuid.UUID(int=593)
    adapter.require_lock_for_positions = True
    result = asyncio.run(
        runner._drop_proven_foreign_symbols(adapter, deployment, set(held), working)
    )
    return result, runner


def _foreign(*position_ids: int) -> Any:
    from live_runner.base_adapter import OwnedPositionsResolution

    return OwnedPositionsResolution(
        owned_position_ids=(), unresolved=(), foreign_position_ids=position_ids
    )


def test_dead_entry_narrowing_owns_every_non_working_unfilled_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owned set is every non-working unfilled entry - also one with no
    broker order id, whose fill would otherwise classify foreign. A working
    entry is not dead and is not attributed."""
    adapter = _OwnedResolvingAdapter(resolution=_foreign(77))
    adapter.positions = [{"symbol": "AAPL", "qty": 5.0, "position_id": 77}]
    orders = [
        _dead_order("sig-dead", "AAPL", broker_order_id="bo-dead"),
        _dead_order("sig-working", "AAPL", broker_order_id="bo-working"),
        _dead_order("sig-unsent", "AAPL"),
    ]

    result, _ = _narrow(
        monkeypatch, tmp_path, adapter, orders, {"AAPL"}, working={"bo-working"}
    )

    assert adapter.resolve_calls == [{"sig-dead", "sig-unsent"}]
    assert result == set()


def test_dead_entry_narrowing_keeps_a_symbol_an_unsent_entry_filled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dead entry without a broker order id is not a candidate itself, but
    its own position is owned: it never frees a sibling dead entry's
    candidate symbol."""
    from live_runner.base_adapter import OwnedPositionsResolution

    adapter = _OwnedResolvingAdapter(
        resolution=OwnedPositionsResolution(
            owned_position_ids=(77,), unresolved=(), foreign_position_ids=()
        )
    )
    adapter.positions = [{"symbol": "AAPL", "qty": 5.0, "position_id": 77}]
    orders = [
        _dead_order("sig-dead", "AAPL", broker_order_id="bo-dead"),
        _dead_order("sig-unsent", "AAPL"),
    ]

    result, _ = _narrow(monkeypatch, tmp_path, adapter, orders, {"AAPL"})

    assert adapter.resolve_calls == [{"sig-dead", "sig-unsent"}]
    assert result == {"AAPL"}


def test_dead_entry_narrowing_unresolved_elsewhere_still_frees_a_foreign_symbol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Foreignness is per-position proof: an unresolvable position on AAPL
    keeps AAPL held but does not stop an all-foreign MSFT from being freed,
    and the proof is cached (no whole-book read every minute because of one
    unattributable manual position)."""
    from live_runner.base_adapter import OwnedPositionsResolution

    adapter = _OwnedResolvingAdapter(
        resolution=OwnedPositionsResolution(
            owned_position_ids=(),
            unresolved=("position 78:no-opening-order",),
            foreign_position_ids=(77,),
        )
    )
    adapter.positions = [
        {"symbol": "MSFT", "qty": 5.0, "position_id": 77},
        {"symbol": "AAPL", "qty": 1.0, "position_id": 78},
    ]
    orders = [
        _dead_order("sig-m", "MSFT", broker_order_id="bo-m"),
        _dead_order("sig-a", "AAPL", broker_order_id="bo-a"),
    ]

    result, runner = _narrow(monkeypatch, tmp_path, adapter, orders, {"AAPL", "MSFT"})
    assert result == {"AAPL"}
    assert runner._proven_foreign_positions[str(uuid.UUID(int=593))][2] == {77}


def test_dead_entry_narrowing_backs_off_after_a_failed_attribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A raising resolve keeps the symbol and is not retried every tick."""
    import live_runner.internal_strategy_runner as runner_mod

    clock = [1000.0]
    monkeypatch.setattr(runner_mod, "_monotonic", lambda: clock[0])
    adapter = _OwnedResolvingAdapter(resolve_error=RuntimeError("order list unreadable"))
    adapter.positions = [{"symbol": "AAPL", "qty": 5.0, "position_id": 77}]
    orders = [_dead_order("sig-dead", "AAPL", broker_order_id="bo-dead")]

    first, runner = _narrow(monkeypatch, tmp_path, adapter, orders, {"AAPL"})
    clock[0] += 15.0
    second, _ = _narrow(monkeypatch, tmp_path, adapter, orders, {"AAPL"}, runner=runner)

    assert first == second == {"AAPL"}
    # The resolve raised before recording its call; count attempts instead.
    assert adapter.resolve_attempts == 1


def test_dead_entry_narrowing_skips_attribution_off_the_held_symbols(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dead entry on a symbol nobody holds cannot change the count: no
    whole-book attribution runs for it."""
    adapter = _OwnedResolvingAdapter(resolution=_foreign(77))
    adapter.positions = [{"symbol": "AAPL", "qty": 5.0, "position_id": 77}]
    orders = [_dead_order("sig-dead", "MSFT", broker_order_id="bo-dead")]

    result, _ = _narrow(monkeypatch, tmp_path, adapter, orders, {"AAPL"})

    assert adapter.resolve_calls == []
    assert adapter.positions_reads == 0
    assert result == {"AAPL"}


def test_dead_entry_narrowing_mixed_book_drops_only_the_all_foreign_symbol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from live_runner.base_adapter import OwnedPositionsResolution

    adapter = _OwnedResolvingAdapter(
        resolution=OwnedPositionsResolution(
            owned_position_ids=(78,), unresolved=(), foreign_position_ids=(77,)
        )
    )
    adapter.positions = [
        {"symbol": "AAPL", "qty": 5.0, "position_id": 77},
        {"symbol": "MSFT", "qty": 1.0, "position_id": 78},
    ]
    orders = [
        _dead_order("sig-a", "AAPL", broker_order_id="bo-a"),
        _dead_order("sig-m", "MSFT", broker_order_id="bo-m"),
    ]

    result, _ = _narrow(monkeypatch, tmp_path, adapter, orders, {"AAPL", "MSFT"})

    assert result == {"MSFT"}


@pytest.mark.parametrize(
    "positions",
    [
        [{"symbol": "AAPL", "qty": 5.0, "position_id": True}],
        [{"symbol": "AAPL", "qty": 5.0, "position_id": "1"}],
        [["AAPL", 5.0, 1]],
        {"AAPL": 5.0},
    ],
)
def test_dead_entry_narrowing_unusable_rows_keep_the_symbol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, positions: Any
) -> None:
    """A ``bool``/string id, a non-dict row or a non-list read proves
    nothing foreign."""
    adapter = _OwnedResolvingAdapter(resolution=_foreign(1))
    adapter.positions = positions
    orders = [_dead_order("sig-dead", "AAPL", broker_order_id="bo-dead")]

    result, _ = _narrow(monkeypatch, tmp_path, adapter, orders, {"AAPL"})

    assert result == {"AAPL"}


def test_dead_entry_narrowing_gives_way_on_a_busy_account_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The narrowing is optional: a lock that stays busy beyond its short
    bound keeps the symbol held instead of queuing submissions behind it."""
    import live_runner.internal_strategy_runner as runner_mod
    from live_runner.account_order_lock import account_order_placement

    monkeypatch.setattr(
        runner_mod, "_DEAD_ENTRY_ATTRIBUTION_LOCK_TIMEOUT_SECONDS", 0.05
    )
    adapter = _OwnedResolvingAdapter(resolution=_foreign(77))
    adapter.positions = [{"symbol": "AAPL", "qty": 5.0, "position_id": 77}]
    orders = [_dead_order("sig-dead", "AAPL", broker_order_id="bo-dead")]
    monkeypatch.setattr(
        runner_mod, "list_live_deployment_unfilled_entry_orders", lambda _d: orders
    )
    _, submit = _collect()
    runner = _runner(
        submit, path=_strategy_file(tmp_path, META), module=_module_with(_entry_strategy)
    )
    deployment = _deployment()

    async def scenario() -> set[str]:
        async with account_order_placement("acct-1"):
            return await runner._drop_proven_foreign_symbols(
                adapter, deployment, {"AAPL"}, set()
            )

    assert asyncio.run(scenario()) == {"AAPL"}
    assert adapter.resolve_calls == []
    # A busy lock is not a broken read: no back-off, so the next tick may
    # attribute again and free the symbol.
    assert str(deployment.id) not in runner._dead_entry_attribution_retry_at
    freed = asyncio.run(
        runner._drop_proven_foreign_symbols(adapter, deployment, {"AAPL"}, set())
    )
    assert freed == set()


def test_dead_entry_narrowing_reuses_proven_foreign_positions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A position's opener never changes: once proven foreign for the dead
    set, the next pass drops the symbol from one position read, without a
    second whole-book attribution. A new position on the symbol is not
    covered by the cache and re-attributes."""
    adapter = _OwnedResolvingAdapter(resolution=_foreign(77))
    adapter.positions = [{"symbol": "AAPL", "qty": 5.0, "position_id": 77}]
    orders = [_dead_order("sig-dead", "AAPL", broker_order_id="bo-dead")]

    first, runner = _narrow(monkeypatch, tmp_path, adapter, orders, {"AAPL"})
    second, _ = _narrow(monkeypatch, tmp_path, adapter, orders, {"AAPL"}, runner=runner)
    assert first == second == set()
    assert len(adapter.resolve_calls) == 1

    adapter.positions.append({"symbol": "AAPL", "qty": 1.0, "position_id": 79})
    adapter._resolution = _foreign(77, 79)
    third, _ = _narrow(monkeypatch, tmp_path, adapter, orders, {"AAPL"}, runner=runner)
    assert third == set()
    assert len(adapter.resolve_calls) == 2


def test_dead_entry_narrowing_backs_off_after_an_unproven_attribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the attribution leaves the symbol held (here: the dead entry's
    own unbooked fill), the whole-book read is not repeated every tick."""
    import live_runner.internal_strategy_runner as runner_mod
    from live_runner.base_adapter import OwnedPositionsResolution

    clock = [1000.0]
    monkeypatch.setattr(runner_mod, "_monotonic", lambda: clock[0])
    adapter = _OwnedResolvingAdapter(
        resolution=OwnedPositionsResolution(
            owned_position_ids=(77,), unresolved=(), foreign_position_ids=()
        )
    )
    adapter.positions = [{"symbol": "AAPL", "qty": 5.0, "position_id": 77}]
    orders = [_dead_order("sig-dead", "AAPL", broker_order_id="bo-dead")]

    first, runner = _narrow(monkeypatch, tmp_path, adapter, orders, {"AAPL"})
    clock[0] += 15.0
    second, _ = _narrow(monkeypatch, tmp_path, adapter, orders, {"AAPL"}, runner=runner)
    assert first == second == {"AAPL"}
    assert len(adapter.resolve_calls) == 1

    clock[0] += runner_mod._DEAD_ENTRY_ATTRIBUTION_RETRY_SECONDS
    _narrow(monkeypatch, tmp_path, adapter, orders, {"AAPL"}, runner=runner)
    assert len(adapter.resolve_calls) == 2


def test_dead_entry_narrowing_unreadable_ledger_keeps_the_symbol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import live_runner.internal_strategy_runner as runner_mod

    def boom(_deployment_id: str) -> list[Any]:
        raise RuntimeError("db locked")

    adapter = _OwnedResolvingAdapter(resolution=_foreign(77))
    adapter.positions = [{"symbol": "AAPL", "qty": 5.0, "position_id": 77}]
    _, submit = _collect()
    runner = _runner(
        submit, path=_strategy_file(tmp_path, META), module=_module_with(_entry_strategy)
    )
    monkeypatch.setattr(runner_mod, "list_live_deployment_unfilled_entry_orders", boom)

    result = asyncio.run(
        runner._drop_proven_foreign_symbols(adapter, _deployment(), {"AAPL"}, set())
    )

    assert result == {"AAPL"}
    assert any("dead_entry_attribution" in key[1] for key in runner._reported)


def test_dead_entry_narrowing_cache_is_keyed_on_the_dead_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A position proven foreign for dead set D is not reused once a NEW
    dead entry joins: that entry may be the position's own opener (filled
    but unbooked), so the book is attributed again for the larger set."""
    from live_runner.base_adapter import OwnedPositionsResolution

    adapter = _OwnedResolvingAdapter(resolution=_foreign(77))
    adapter.positions = [{"symbol": "AAPL", "qty": 5.0, "position_id": 77}]
    first_orders = [_dead_order("sig-a", "AAPL", broker_order_id="bo-a")]
    first, runner = _narrow(monkeypatch, tmp_path, adapter, first_orders, {"AAPL"})
    assert first == set()

    adapter._resolution = OwnedPositionsResolution(
        owned_position_ids=(77,), unresolved=(), foreign_position_ids=()
    )
    grown = [*first_orders, _dead_order("sig-b", "AAPL", broker_order_id="bo-b")]
    second, _ = _narrow(monkeypatch, tmp_path, adapter, grown, {"AAPL"}, runner=runner)

    assert adapter.resolve_calls == [{"sig-a"}, {"sig-a", "sig-b"}]
    assert second == {"AAPL"}



def test_dead_entry_narrowing_cache_is_scoped_to_the_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Position ids are per-account sequences: after a deployment is
    re-pointed to another account, a position id proven foreign on the old
    account must not free a symbol on the new one."""
    from live_runner.base_adapter import OwnedPositionsResolution

    adapter = _OwnedResolvingAdapter(resolution=_foreign(77))
    adapter.positions = [{"symbol": "AAPL", "qty": 5.0, "position_id": 77}]
    orders = [_dead_order("sig-dead", "AAPL", broker_order_id="bo-dead")]
    first, runner = _narrow(monkeypatch, tmp_path, adapter, orders, {"AAPL"})
    assert first == set()

    cache = runner._proven_foreign_positions
    (key,) = cache
    _acct, dead_ids, foreign = cache[key]
    cache[key] = ("acct-old", dead_ids, foreign)
    adapter._resolution = OwnedPositionsResolution(
        owned_position_ids=(77,), unresolved=(), foreign_position_ids=()
    )
    second, _ = _narrow(monkeypatch, tmp_path, adapter, orders, {"AAPL"}, runner=runner)

    assert len(adapter.resolve_calls) == 2
    assert second == {"AAPL"}


def test_dead_entry_narrowing_matches_crypto_pairs_across_spellings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ledger may store ``BTC/USD`` while the broker reports ``BTCUSD``
    (the ledger cap read and the cTrader adapter compare through
    ``crypto_pair_key``): a sibling's proven-foreign position must still free
    the symbol, and the caller keeps the broker's spelling."""
    adapter = _OwnedResolvingAdapter(resolution=_foreign(77))
    adapter.positions = [{"symbol": "BTCUSD", "qty": 1.0, "position_id": 77}]
    orders = [_dead_order("sig-dead", "BTC/USD", broker_order_id="bo-dead")]

    narrowed, _ = _narrow(
        monkeypatch, tmp_path, adapter, orders, {"BTCUSD", "ETHUSD"}
    )

    assert len(adapter.resolve_calls) == 1
    assert narrowed == {"ETHUSD"}


@pytest.mark.parametrize("signal_is_pending", [True, False])
@pytest.mark.parametrize("signal_action", ["buy", "sell"])
def test_the_three_supersede_call_sites_retire_the_same_pendings(
    signal_is_pending: bool, signal_action: str
) -> None:
    """#582/#630: the cap subtraction, the hook's refusal check and the actual
    cancel must retire the SAME resting pendings for every (pending | market)
    x (same | opposite side) x (fill-less | partially filled) case. A drift in
    one copy would free a cap slot the cancel never retires (an over-cap
    second lot) or retire an intent the cap still counts."""
    resting = [
        _pending_order(signal_id=f"{side}-{fill}", broker_order_id=f"bo-{side}-{fill}",
                       action=side, filled_qty=qty)
        for side in ("buy", "sell")
        for fill, qty in (("unfilled", 0.0), ("partial", 1.0))
    ]
    metadata = (
        {"pending_entry_order_type": "stop", "pending_entry_level": 105.0}
        if signal_is_pending
        else {}
    )
    signal = _daemon_signal(action=signal_action, metadata=metadata)

    counted = {
        order.signal_id
        for order in InternalStrategyRunner._superseded_counted_pendings(
            resting, is_pending_entry=signal_is_pending, action=signal_action
        )
    }
    assert InternalStrategyRunner._superseded_pending_count(
        resting, is_pending_entry=signal_is_pending, action=signal_action
    ) == len(counted)
    missing = {
        order.signal_id
        for order in InternalStrategyRunner._counted_retirable_pendings_missing(
            resting, [], signal
        )
    }
    expected = {
        order.signal_id
        for order in resting
        if signal_is_pending or order.action != signal_action
    }
    snapshot = list(resting)
    adapter = _resting_adapter(resting)
    runner = InternalStrategyRunner(
        submit_signal=lambda *args, **kwargs: None,
        load_target=lambda name: None,
        load_module=lambda p, strategies_dir=None: None,
    )
    assert asyncio.run(
        runner._retire_superseded_pending_entries(
            adapter, _deployment(), "AAPL", signal, resting
        )
    )
    cancelled_refs = set().union(*(refs for refs, _symbol in adapter.cancelled))
    retired = {
        order.signal_id for order in snapshot if order.signal_id in cancelled_refs
    }

    assert retired == expected
    # The cap and the hook only ever see the fill-less part of what is retired.
    fill_less = {sid for sid in expected if sid.endswith("-unfilled")}
    assert counted == fill_less
    assert missing == fill_less


def test_an_adapter_that_does_not_declare_its_timeframes_is_refused_not_polled() -> None:
    """#765: overriding ``get_market_data`` alone does not claim any timeframe."""
    from live_runner.base_adapter import BaseLiveAdapter
    from live_runner.internal_strategy_runner import _adapter_serves_bars
    from tests.helpers.adapter import FakeLiveAdapter

    class _UndeclaredFeed(FakeLiveAdapter):
        async def get_market_data(self, symbol: str, timeframe: str, limit: int) -> pd.DataFrame:
            raise AssertionError("an undeclared timeframe must never be polled")

    adapter = _UndeclaredFeed()
    assert type(adapter).supports_market_data_timeframe is (
        BaseLiveAdapter.supports_market_data_timeframe
    )
    assert _adapter_serves_bars(adapter, "1h") is False


# ── #605: stuck pending entries are named, once per episode ──────────────────


def _no_signal_strategy(df: pd.DataFrame, params: dict[str, Any]):
    flat = pd.Series(False, index=df.index)
    return flat, flat, {}, []


def _records(caplog, needle: str) -> list[Any]:
    return [r for r in caplog.records if needle in r.getMessage()]


def test_active_deployment_without_adapter_is_reported_once_per_outage(
    isolated_db, tmp_path, monkeypatch, caplog: pytest.LogCaptureFixture
) -> None:
    """#605 item 1: the runner cannot expire, supersede or cancel an ACTIVE
    deployment's resting pendings without an adapter. A connect gap stays
    quiet, a lasting outage is one ERROR per deployment, and the next outage
    is reported again."""
    clock = {"now": 0.0}
    deployments = [_deployment(), _deployment()]
    path = _strategy_file(tmp_path, META)
    _sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_pending_entry_strategy))
    monkeypatch.setattr(runner._no_adapter_grace, "_clock", lambda: clock["now"])
    adapter = _broker_resting_adapter(set())

    def _passes(adapters: dict[str, Any], count: int) -> list[Any]:
        caplog.clear()
        for _ in range(count):
            asyncio.run(
                runner.run_once(deployments, adapters, now=BASE + timedelta(seconds=70))
            )
            clock["now"] += 15.0
        return _records(caplog, "no connected adapter")

    ids = sorted(str(d.id) for d in deployments)
    with caplog.at_level("WARNING"):
        assert _passes({}, 4) == [], "a gap below the grace must not page"
        assert _passes({"acct-1": adapter}, 1) == []
        assert _passes({}, 4) == [], "a reconnect restarts the grace"
        outage = _passes({}, 20)
        assert _passes({"acct-1": adapter}, 1) == []
        second_outage = _passes({}, 20)
    for reports in (outage, second_outage):
        assert sorted(r.data["deployment_id"] for r in reports) == ids
        assert {r.levelname for r in reports} == {"ERROR"}
        assert {r.data["account_id"] for r in reports} == {"acct-1"}


@pytest.mark.parametrize("away", ["paused", "opted_out"])
def test_leaving_the_managed_path_ends_the_adapter_outage_episode(
    tmp_path, monkeypatch, caplog: pytest.LogCaptureFixture, away: str
) -> None:
    """#605 item 1: a deployment that is paused or opted out while the adapter
    is missing starts over when it returns - full grace, then a new report."""
    clock = {"now": 0.0}
    active = _deployment()
    changed = active.model_copy(
        update={"status": "PAUSED"}
        if away == "paused"
        else {"settings": {"internal_runner_enabled": False}}
    )
    path = _strategy_file(tmp_path, META)
    _sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_no_signal_strategy))
    monkeypatch.setattr(runner._no_adapter_grace, "_clock", lambda: clock["now"])

    def _reports(deployment: LiveDeploymentConfig, count: int) -> int:
        caplog.clear()
        for _ in range(count):
            asyncio.run(runner.run_once([deployment], {}))
            clock["now"] += 15.0
        return len(_records(caplog, "is ACTIVE but its account has no connected"))

    with caplog.at_level("ERROR"):
        assert _reports(active, 6) == 1
        assert _reports(changed, 1) == 0
        assert _reports(active, 4) == 0, "the grace must start over"
        assert _reports(active, 6) == 1, "the new episode must be reported"


def _persist_pending_qty(
    database, deployment_id: str, qty: Any, *, symbol: str, broker_order_id: str
) -> str:
    """A resting pending row whose stored quantity is ``qty`` verbatim."""
    from tests.helpers.live_ledger import persist_pending_entry

    return persist_pending_entry(
        database,
        deployment_id,
        account_id="acct-1",
        action="buy",
        timestamp=BASE - timedelta(minutes=5),
        symbol=symbol,
        broker_order_id=broker_order_id,
        requested_qty=qty,
        expiry_time=(BASE + timedelta(days=1)).isoformat(),
    )


@pytest.mark.parametrize(
    "bad_qty", ["not-a-number", 10**400, True], ids=["text", "overflow", "bool"]
)
@pytest.mark.parametrize("status", ["ACTIVE", "PAUSED"])
def test_unreadable_pending_quantity_is_alerted_once_and_stops_no_other_row(
    isolated_db, tmp_path, caplog: pytest.LogCaptureFixture, bad_qty, status
) -> None:
    """#605 item 2: a pending row with an unreadable quantity can never be
    shown to be done, so it stays listed (fail closed) - one ERROR names it,
    the row is untouched, and the other rows are still handled."""
    from live_runner.ledger.store import list_live_deployment_pending_entry_orders

    database, _engine, _dir = isolated_db
    deployment = _deployment(status=status)
    deployment_id = str(deployment.id)
    bad_id = _persist_pending_qty(
        database, deployment_id, bad_qty, symbol="AAPL", broker_order_id="bad-bo"
    )
    # MSFT is not configured: the orphan sweep (ACTIVE) or the paused sweep
    # must still retire it beside the unreadable row.
    good_id = _persist_pending_qty(
        database, deployment_id, 5.0, symbol="MSFT", broker_order_id="good-bo"
    )
    before = {
        o.signal_id: o.metadata
        for o in list_live_deployment_pending_entry_orders(deployment_id)
    }
    # The unreadable row's order is not working at the broker any more.
    adapter = _broker_resting_adapter({good_id, "good-bo"})
    path = _strategy_file(tmp_path, META)
    _sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_no_signal_strategy))

    with caplog.at_level("WARNING"):
        for _ in range(3):
            asyncio.run(
                runner.run_once(
                    [deployment],
                    {"acct-1": adapter},
                    now=BASE + timedelta(seconds=70),
                )
            )

    alerts = _records(caplog, "quantity is unreadable")
    assert [(r.levelname, r.data["signal_id"]) for r in alerts] == [("ERROR", bad_id)]
    assert alerts[0].data["symbol"] == "AAPL"
    assert adapter.cancelled == [{good_id, "good-bo"}]
    after = {
        o.signal_id: o.metadata
        for o in list_live_deployment_pending_entry_orders(deployment_id)
    }
    assert after == before


def test_a_repaired_pending_quantity_ends_the_alert_episode(
    tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    """#605 item 2: once per EPISODE - a row that becomes readable re-arms."""
    from live_runner.ledger.store import LivePendingEntryOrder

    path = _strategy_file(tmp_path, META)
    _sent, submit = _collect()
    runner = _runner(submit, path=path, module=_module_with(_no_signal_strategy))

    def _row(qty: Any) -> LivePendingEntryOrder:
        return LivePendingEntryOrder(
            signal_id="sig-1",
            broker_order_id="bo-1",
            action="buy",
            symbol="AAPL",
            metadata={"qty": qty},
            filled_qty=0.0,
        )

    with caplog.at_level("ERROR"):
        for qty in ("x", "x", 5.0, "x"):
            runner._report_unreadable_pending_qty("dep-1", [_row(qty)])
        runner._report_unreadable_pending_qty("dep-2", [])

    assert len(_records(caplog, "quantity is unreadable")) == 2
