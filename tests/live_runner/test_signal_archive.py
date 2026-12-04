"""Tests for the append-only raw Discord signal archive (issue #308)."""

from __future__ import annotations

import asyncio
import json
import queue
import sys
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

import live_runner.daemon as daemon
import live_runner.signal_archive as sa
from live_runner.signal_archive import (
    SignalArchive,
    SignalDecisionRecorder,
    market_features_from_frame,
    received_record,
    record_signal_decision,
)
from risk import TradeSignal
from shared.models import LiveDeploymentConfig, LiveSignal


@pytest.fixture
def archive(tmp_path, monkeypatch):
    """A SignalArchive writing into a tmp DATA_DIR."""
    monkeypatch.setattr(sa._constants, "DATA_DIR", tmp_path)
    arch = SignalArchive(queue_size=64)
    yield arch
    arch.close(timeout=2.0)


@pytest.fixture
def archive_env(tmp_path, monkeypatch):
    """A tmp-DATA_DIR archive installed as the process singleton.

    Production call sites resolve the archive through ``get_signal_archive``;
    patching the module global keeps every record inside ``tmp_path``.
    """
    monkeypatch.setattr(sa._constants, "DATA_DIR", tmp_path)
    arch = SignalArchive(queue_size=256)
    monkeypatch.setattr(sa, "_ARCHIVE", arch)
    yield arch
    arch.close(timeout=2.0)


def _all_records() -> list[dict]:
    records: list[dict] = []
    for path in sorted(sa.archive_dir().glob("*.jsonl")):
        records.extend(
            json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
        )
    return records


def _read_records(arch: SignalArchive) -> list[dict]:
    assert arch.flush(timeout=5.0)
    records: list[dict] = []
    for path in sorted(sa.archive_dir().glob("*.jsonl")):
        records.extend(
            json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
        )
    return records


def test_record_writes_one_jsonl_line_per_record(archive: SignalArchive) -> None:
    archive.record({"type": "x", "logged_at": "2026-11-21T10:00:00+00:00", "n": 1})
    archive.record({"type": "x", "logged_at": "2026-11-21T10:00:01+00:00", "n": 2})
    records = _read_records(archive)
    assert [r["n"] for r in records] == [1, 2]
    assert records[0]["type"] == "x"


def test_records_split_across_utc_day_files(archive: SignalArchive) -> None:
    archive.record({"type": "x", "logged_at": "2026-11-20T23:59:00+00:00"})
    archive.record({"type": "x", "logged_at": "2026-11-21T00:01:00+00:00"})
    _read_records(archive)
    names = sorted(p.name for p in sa.archive_dir().glob("*.jsonl"))
    assert names == [
        "discord_signals-2026-11-20.jsonl",
        "discord_signals-2026-11-21.jsonl",
    ]


def test_full_queue_drops_counts_and_never_blocks(archive: SignalArchive) -> None:
    # Fill the queue faster than the writer drains by pausing it via a
    # tiny queue and many records; put_nowait must return immediately.
    small = SignalArchive(queue_size=2)
    try:
        for i in range(50):
            small.record({"type": "x", "i": i})
        assert small.dropped + small.written > 0
        assert small.stats()["queued"] <= 2
    finally:
        small.close(timeout=2.0)


def test_record_after_close_is_ignored(archive: SignalArchive) -> None:
    archive.record({"type": "x"})
    archive.close(timeout=2.0)
    before = archive.written
    archive.record({"type": "x", "late": True})
    assert archive._queue.empty()
    assert archive.written == before


def test_records_refused_after_close_are_counted(archive: SignalArchive) -> None:
    """A post-close record is dropped by design but counted: a shutdown reads
    ``closed_refused`` instead of a quiet ``pending == 0`` while the audit
    trail silently shrank."""
    archive.close(timeout=2.0)
    archive.record({"type": "x", "late": True})
    archive.record({"type": "x", "late": True})
    stats = archive.stats()
    assert stats["closed_refused"] == 2
    assert stats["pending"] == 0


def test_pending_counts_records_the_writer_has_not_finished(
    archive: SignalArchive, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``pending`` is enqueued-minus-completed on a real archive: while the
    writer is stuck inside ``_write_batch`` every accepted record still
    counts, and it returns to 0 once the writer drains. A shutdown gate that
    reads ``pending`` therefore sees real in-flight loss, not a mock."""
    release = threading.Event()
    real_write = archive._write_batch

    def _blocking_write(batch: list) -> None:
        release.wait(timeout=10)
        real_write(batch)

    monkeypatch.setattr(archive, "_write_batch", _blocking_write)
    try:
        for i in range(10):
            archive.record({"type": "x", "i": i})
        # ``completed`` cannot move while the writer is inside the blocked
        # ``_write_batch``: every accepted record is still pending.
        assert archive.stats()["pending"] == 10
        release.set()
        assert archive.flush(timeout=5.0)
        assert archive.stats()["pending"] == 0
    finally:
        release.set()


def test_completed_counts_only_under_the_state_lock(
    archive: SignalArchive, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``completed`` increments under ``_state_lock`` like ``enqueued``:
    ``pending`` is their difference, so a writer finishing a record while a
    producer holds the lock must not move ``completed`` - otherwise the pair
    can cancel out and mask a genuinely pending record as zero."""
    write_done = threading.Event()
    proceed = threading.Event()
    real_write = archive._write_batch

    def _spy_write(batch: list) -> None:
        real_write(batch)
        write_done.set()
        proceed.wait(timeout=10)

    monkeypatch.setattr(archive, "_write_batch", _spy_write)
    archive.record({"type": "x"})
    assert write_done.wait(timeout=5), "writer never reached _write_batch"
    archive._state_lock.acquire()
    try:
        proceed.set()
        # The writer is back from the spy and heading for the ``completed``
        # increment; with the lock held it must wait there.
        time.sleep(0.3)
        assert archive.completed == 0, (
            "completed moved while _state_lock was held"
        )
    finally:
        archive._state_lock.release()
        proceed.set()
    assert archive.flush(timeout=5.0)
    assert archive.stats()["pending"] == 0


def test_stats_reads_the_counters_under_the_state_lock(
    archive: SignalArchive,
) -> None:
    """``pending`` subtracts ``enqueued`` and ``completed``; both move under
    ``_state_lock``, so ``stats`` reads them under the same lock. A caller
    holding the lock must see ``stats`` wait rather than tear a snapshot
    across a concurrent increment."""
    archive._state_lock.acquire()
    result: list[dict[str, int]] = []
    try:
        reader = threading.Thread(
            target=lambda: result.append(archive.stats()), daemon=True
        )
        reader.start()
        reader.join(timeout=0.5)
        assert not result, "stats() read the counters without the state lock"
    finally:
        archive._state_lock.release()
    # Let the blocked reader finish so the fixture teardown is not racing it.
    deadline = time.monotonic() + 5
    while not result and time.monotonic() < deadline:
        time.sleep(0.01)
    assert result, "stats() never completed after the lock was released"


class _LockProbe:
    """Wraps ``archive._state_lock`` and snapshots ``enqueued``/``dropped``
    at every acquire/release, so a test can prove a counter moved *inside*
    a lock hold. Holding the lock externally cannot distinguish an
    increment inside the ``with`` block from one dedented beside it - the
    probe can: under the mutant the release snapshot still shows the old
    value and the increment lands between holds."""

    def __init__(self, archive: SignalArchive) -> None:
        self._archive = archive
        self._lock = archive._state_lock
        self.events: list[tuple[str, int, int]] = []

    def _snap(self, kind: str) -> None:
        self.events.append(
            (kind, self._archive.enqueued, self._archive.dropped)
        )

    def __enter__(self) -> "_LockProbe":
        self._lock.acquire()
        self._snap("acquire")
        return self

    def __exit__(self, *exc: object) -> None:
        self._snap("release")
        self._lock.release()

    def acquire(self) -> None:
        self._lock.acquire()
        self._snap("acquire")

    def release(self) -> None:
        self._snap("release")
        self._lock.release()


def _counter_deltas_inside_holds(
    probe: _LockProbe, *, dropped: bool
) -> list[int]:
    """``release - acquire`` for each consecutive acquire/release pair."""
    deltas: list[int] = []
    for earlier, later in zip(probe.events, probe.events[1:], strict=False):
        if earlier[0] == "acquire" and later[0] == "release":
            before = earlier[2] if dropped else earlier[1]
            after = later[2] if dropped else later[1]
            deltas.append(after - before)
    return deltas


def test_enqueued_increments_only_under_the_state_lock(
    archive: SignalArchive,
) -> None:
    """``enqueued`` moves inside the same ``_state_lock`` hold as the
    ``put_nowait``: dedented beside it, a writer finishing a record in
    that window can cancel the pair out and ``pending`` reads zero while
    a record is genuinely in flight."""
    probe = _LockProbe(archive)
    archive._state_lock = probe  # type: ignore[assignment]
    try:
        archive.record({"type": "x"})
        archive.flush(timeout=5.0)
    finally:
        archive._state_lock = probe._lock
    # ``enqueued`` is events[.][1]; some hold must show it go up by one.
    assert 1 in _counter_deltas_inside_holds(probe, dropped=False), (
        "enqueued moved outside a _state_lock hold"
    )


def test_dropped_increments_only_under_the_state_lock(
    archive: SignalArchive, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``dropped`` moves under ``_state_lock`` like every other counter:
    an unguarded ``+= 1`` in the ``queue.Full`` branch is a lost update
    waiting for the next producer storm, and the shutdown loss check diffs
    this counter."""

    def _always_full(item: object) -> None:
        raise queue.Full

    monkeypatch.setattr(archive._queue, "put_nowait", _always_full)
    probe = _LockProbe(archive)
    archive._state_lock = probe  # type: ignore[assignment]
    try:
        archive.record({"type": "x"})
        archive.flush(timeout=5.0)
    finally:
        archive._state_lock = probe._lock
    # ``dropped`` is events[.][2]; some hold must show it go up by one.
    assert 1 in _counter_deltas_inside_holds(probe, dropped=True), (
        "dropped moved outside a _state_lock hold"
    )


def test_stats_fails_loudly_on_counter_drift(archive: SignalArchive) -> None:
    """``completed`` can never legitimately exceed ``enqueued`` - both move
    under ``_state_lock`` one-for-one with the records they count. If it
    ever does, a bug is masking record loss and a ``pending`` floor of zero
    would hide it; ``stats`` must raise so the shutdown loss check fails
    closed instead of reading a clean zero."""
    archive.completed = archive.enqueued + 1
    with pytest.raises(
        sa.SignalArchiveCounterDriftError, match="counter drift"
    ):
        archive.stats()


def test_dropped_counts_every_full_queue_record_under_concurrency(
    archive: SignalArchive,
) -> None:
    """``dropped`` is a producer-side counter: concurrent ``record()`` calls
    hitting a full queue must each land their increment. An unguarded
    ``+= 1`` is a read-modify-write that loses updates, and the shutdown
    loss check diffs this counter - a lost drop is a hidden record loss."""
    for i in range(archive._queue.maxsize):
        archive._queue.put_nowait({"type": "filler", "i": i})
    # Two barrier-released storms under a tiny GIL switch interval: without
    # ``_state_lock`` around ``dropped += 1`` the read-modify-write loses
    # updates under exactly this contention - mutation testing showed a
    # single small storm does not reliably expose it on every host.
    old_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)

    def _hit_full_queue(barrier: threading.Barrier) -> None:
        barrier.wait()
        archive.record({"type": "x"})

    try:
        for _ in range(2):
            barrier = threading.Barrier(200)
            threads = [
                threading.Thread(
                    target=_hit_full_queue, args=(barrier,), daemon=True
                )
                for _ in range(200)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
    finally:
        sys.setswitchinterval(old_interval)
    assert archive.stats()["dropped"] == 400


def test_completed_counts_only_after_the_write_returns(
    archive: SignalArchive, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``completed`` must move only after ``_write_batch`` returns: a batch
    still being written is still losable, so ``pending`` has to count it.
    Incrementing first would let a shutdown read ``pending == 0`` while the
    write was still in flight - and the ``write_errors`` delta has not
    landed yet either, so the loss check would see a clean archive
    mid-write."""
    seen: dict[str, int] = {}

    def _spy_write(batch: list) -> None:
        seen["pending_during_write"] = archive.stats()["pending"]
        raise RuntimeError("boom")

    monkeypatch.setattr(archive, "_write_batch", _spy_write)
    archive.record({"type": "x"})
    deadline = time.monotonic() + 5
    while "pending_during_write" not in seen and time.monotonic() < deadline:
        time.sleep(0.01)
    assert seen["pending_during_write"] == 1, (
        "completed moved before the write returned; pending read "
        f"{seen.get('pending_during_write')!r} mid-write"
    )


def test_close_puts_the_writer_sentinel(
    archive: SignalArchive, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``close`` must enqueue the sentinel under ``_state_lock``: it is what
    wakes the writer to drain and exit. Without it the writer only notices
    ``_closed`` on its next queue poll, and a record accepted in the gap
    could be stranded past process exit."""
    archive.record({"type": "warmup"})  # start the writer thread
    seen: list[object] = []
    real_put = archive._queue.put_nowait

    def _spy(item: object) -> None:
        seen.append(item)
        real_put(item)

    monkeypatch.setattr(archive._queue, "put_nowait", _spy)
    archive.close(timeout=5.0)
    assert sa._SENTINEL in seen, "close() never enqueued the writer sentinel"
    assert archive._thread is not None
    assert not archive._thread.is_alive()


def test_a_raising_write_batch_still_completes_and_counts_write_errors(
    archive: SignalArchive, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``_write_batch`` that raises escapes before the ``completed``
    increment: without accounting, ``pending`` pins at the batch size
    forever and every later shutdown reports ``signal_archive_records_lost``
    for a loss that already happened - or worse, hides it. The batch must
    count as write errors (the loss check's delta names it) and completed,
    so ``pending`` drains and the writer keeps running."""
    calls = 0
    real_write = archive._write_batch

    def _flaky_write(batch: list) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("disk vanished mid-batch")
        real_write(batch)

    monkeypatch.setattr(archive, "_write_batch", _flaky_write)
    archive.record({"type": "x", "i": 0})
    # Wait for the first (failing) batch to be accounted before enqueueing
    # more, so the batch split is deterministic.
    deadline = time.monotonic() + 5
    while archive.stats()["write_errors"] < 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert archive.stats()["write_errors"] == 1
    for i in range(1, 4):
        archive.record({"type": "x", "i": i})
    assert archive.flush(timeout=5.0)
    stats = archive.stats()
    assert stats["pending"] == 0
    # The failed batch counted its record as a write error; the rest wrote.
    assert stats["write_errors"] == 1
    assert stats["written"] == 3


def test_unwritable_dir_counts_errors_not_raises(monkeypatch, tmp_path) -> None:
    # Point DATA_DIR at a path that cannot be created as a directory.
    blocker = tmp_path / "blocker"
    blocker.write_text("not a dir", encoding="utf-8")
    monkeypatch.setattr(sa._constants, "DATA_DIR", blocker / "data")
    arch = SignalArchive(queue_size=8)
    try:
        for i in range(5):
            arch.record({"type": "x", "i": i})
        arch.flush(timeout=5.0)
        assert arch.write_errors >= 1
    finally:
        arch.close(timeout=2.0)


def test_disabled_archive_records_nothing(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(sa._constants, "DATA_DIR", tmp_path / "off")
    monkeypatch.setenv(sa.ARCHIVE_ENABLED_ENV, "0")
    arch = SignalArchive(enabled=sa._archive_enabled_from_env())
    try:
        assert not arch.enabled
        arch.record({"type": "x"})
        arch.flush(timeout=1.0)
        assert arch.written == 0
        assert not sa.archive_dir().exists()
    finally:
        arch.close(timeout=1.0)


# -- received_record ----------------------------------------------------------


def _raw_message(**overrides):
    message = {
        "id": "123456789",
        "content": "**$AAPL** is now oversold — buy signal\nPrice: $190.50",
        "timestamp": "2026-11-21T14:30:00+00:00",
        "channel_id": "chan-1",
        "type": 0,
        "author": {"id": "author-1", "username": "ramjet_bot", "bot": True},
    }
    message.update(overrides)
    return message


def test_received_record_parsed_signal() -> None:
    parsed = SimpleNamespace(
        action="buy",
        symbol="AAPL",
        entry_price=190.5,
        stop_loss=185.0,
        take_profit=200.0,
        timeframe="1h",
        metadata={"discord_signal_type": "ram_jet_oversold_buy"},
    )
    record = received_record(
        bot_name="ramjet",
        account_id="acc-1",
        service_id="svc-1",
        message=_raw_message(),
        channel_id="chan-1",
        parsed=parsed,
        refusal=None,
        author_trusted=True,
    )
    assert record["type"] == "discord_signal_received"
    assert record["schema_version"] == 1
    assert record["discord_message_id"] == "123456789"
    assert record["discord_channel_id"] == "chan-1"
    assert record["discord_author_id"] == "author-1"
    assert record["author_username"] == "ramjet_bot"
    assert record["author_is_bot"] is True
    assert record["author_trusted"] is True
    assert record["content"].startswith("**$AAPL**")
    assert record["message_created_at"] == "2026-11-21T14:30:00+00:00"
    assert record["parse_status"] == "parsed"
    assert record["refusal_reason"] is None
    assert record["signal"]["symbol"] == "AAPL"
    assert record["signal"]["entry_price"] == 190.5
    assert record["signal"]["signal_type"] == "ram_jet_oversold_buy"
    assert record["features"]["hour_utc"] == 14
    assert record["features"]["has_explicit_stop_loss"] is True
    assert record["features"]["is_exit_signal"] is False
    # Must be JSON-serializable as-is.
    json.dumps(record)


def test_received_record_refused_signal() -> None:
    record = received_record(
        bot_name="nitro",
        account_id=None,
        service_id=None,
        message=_raw_message(
            content="Took profit on long AAPL",
            timestamp=None,
            channel_id="chan-9",
        ),
        channel_id="chan-9",
        parsed=None,
        refusal=("non_entry_rejection", "report of a completed trade, not an instruction"),
        author_trusted=False,
    )
    assert record["parse_status"] == "rejected"
    assert record["author_trusted"] is False
    assert record["refusal_reason"] == "non_entry_rejection"
    assert record["refusal_detail"].startswith("report")
    assert record["signal"] is None
    assert record["discord_channel_id"] == "chan-9"
    json.dumps(record)


# -- SignalDecisionRecorder ----------------------------------------------------


def _signal(**metadata_overrides):
    metadata = {
        "discord_message_id": "123456789",
        "discord_channel_id": "chan-1",
        "discord_author_id": "author-1",
        "discord_bot_name": "ramjet",
        "discord_signal_type": "ram_jet_oversold_buy",
        "received_at": "2026-11-20T14:00:00+00:00",
    }
    metadata.update(metadata_overrides)
    return SimpleNamespace(
        action="buy",
        symbol="AAPL",
        entry_price=190.5,
        stop_loss=185.0,
        take_profit=200.0,
        timeframe="1h",
        metadata=metadata,
    )


def _deployment(**overrides) -> LiveDeploymentConfig:
    """A real deployment model: the recorder resolves the processor through the model's
    ``signal_processor_name`` (#150), which a bare namespace does not carry."""
    options = {
        "id": "00000000-0000-0000-0000-0000000000d1",
        "strategy_name": "ramjet-live",
        "account_id": "acc-1",
        "symbols": ["AAPL"],
        "timeframe": "1h",
        "signal_config": {"signal_processor": "ramjet"},
        "settings": {},
    }
    options.update(overrides)
    return LiveDeploymentConfig(**options)


def test_decision_recorder_writes_one_record_with_features(archive: SignalArchive) -> None:
    recorder = SignalDecisionRecorder(
        trade_signal=_signal(),
        account_id="acc-1",
        deployment=_deployment(),
        archive=archive,
    )
    recorder.set_features({"atr_14": 1.5, "trend_regime": "above_sma50", "none_val": None})
    recorder.traded(detail="broker-123", broker_order_id="broker-123")
    # A second terminal call must not double-write.
    recorder.refused("late_refusal")

    records = _read_records(archive)
    assert len(records) == 1
    record = records[0]
    assert record["type"] == "discord_signal_decision"
    assert record["schema_version"] == 1
    assert record["outcome"] == "traded"
    assert record["reason"] is None
    assert record["broker_order_id"] == "broker-123"
    assert record["deployment_id"] == "00000000-0000-0000-0000-0000000000d1"
    assert record["strategy_name"] == "ramjet-live"
    assert record["signal_processor"] == "ramjet"
    assert record["discord_message_id"] == "123456789"
    assert record["features"]["atr_14"] == 1.5
    assert record["features"]["trend_regime"] == "above_sma50"
    assert "none_val" not in record["features"]
    assert record["signal_age_seconds"] is not None
    assert record["signal_age_seconds"] >= 0
    json.dumps(record)


def test_decision_recorder_refused(archive: SignalArchive) -> None:
    record_signal_decision(
        _signal(),
        account_id="acc-1",
        deployment=_deployment(),
        outcome="refused",
        reason="symbol_not_covered",
        archive=archive,
    )
    records = _read_records(archive)
    assert len(records) == 1
    assert records[0]["outcome"] == "refused"
    assert records[0]["reason"] == "symbol_not_covered"


def test_decision_recorder_reads_processor_from_settings(archive: SignalArchive) -> None:
    """Deployments may configure the processor via ``settings``, not only
    ``signal_config`` — the record must name the processor that actually ran."""
    record_signal_decision(
        _signal(),
        account_id="acc-1",
        deployment=_deployment(
            signal_config={}, settings={"signal_processor": "nitro"}
        ),
        outcome="refused",
        reason="symbol_not_covered",
        archive=archive,
    )
    records = _read_records(archive)
    assert records[0]["signal_processor"] == "nitro"


def test_decision_recorder_without_deployment(archive: SignalArchive) -> None:
    record_signal_decision(
        _signal(),
        account_id="acc-1",
        deployment=None,
        outcome="refused",
        reason="unmapped_channel",
        archive=archive,
    )
    records = _read_records(archive)
    assert records[0]["deployment_id"] is None
    assert records[0]["reason"] == "unmapped_channel"


def test_decision_recorder_never_raises_on_bad_signal(archive: SignalArchive) -> None:
    record_signal_decision(
        object(),
        account_id=None,
        deployment=None,
        outcome="refused",
        reason="x",
        archive=archive,
    )
    records = _read_records(archive)
    assert records[0]["outcome"] == "refused"


# -- market_features_from_frame -----------------------------------------------


def _frame(rows: int = 120, *, volume: bool = True) -> pd.DataFrame:
    import numpy as np

    rng = np.random.default_rng(7)
    close = 100.0 + np.cumsum(rng.normal(0, 0.5, rows))
    data = {
        "open": close - 0.1,
        "high": close + 0.4,
        "low": close - 0.4,
        "close": close,
    }
    if volume:
        data["volume"] = rng.integers(1000, 5000, rows)
    return pd.DataFrame(data, index=pd.date_range("2026-11-01", periods=rows, freq="5min"))


def test_market_features_computes_expected_keys() -> None:
    features = market_features_from_frame(_frame())
    assert features["bars"] == 120
    assert features["atr_14"] > 0
    assert 0.0 <= features["atr_14_pct_rank"] <= 1.0
    assert features["sma_20"] is not None
    assert features["sma_50"] is not None
    assert "dist_sma_20_pct" in features
    assert features["trend_regime"] in {"above_sma50", "below_sma50"}
    assert features["vwap"] is not None
    assert "dist_vwap_pct" in features
    assert "gap_pct" in features
    assert features["last_bar_time"].startswith("2026-11")
    json.dumps(features)


def test_market_features_without_volume_omits_vwap() -> None:
    features = market_features_from_frame(_frame(volume=False))
    assert "vwap" not in features
    assert "dist_vwap_pct" not in features
    assert features["atr_14"] > 0


def test_market_features_empty_and_malformed() -> None:
    assert market_features_from_frame(None) == {}
    assert market_features_from_frame(pd.DataFrame()) == {}
    assert market_features_from_frame(pd.DataFrame({"open": [1.0]})) == {}
    # Non-numeric garbage must not raise.
    bad = pd.DataFrame(
        {"open": ["x"], "high": ["y"], "low": ["z"], "close": ["w"]}
    )
    assert market_features_from_frame(bad) == {}


def _legacy_indicator_features(frame: pd.DataFrame) -> dict[str, object]:
    """Frozen copy of the pre-#317 private ATR/SMA formulas.

    ``market_features_from_frame`` now routes through
    ``shared.indicators`` (``atr_ema_span`` + ``sma``); this recomputes the
    indicator-derived keys with the exact expressions the function used
    before the swap so the parity stays pinned bit-for-bit.
    """
    work = frame.copy()
    work.columns = [str(column).strip().lower() for column in work.columns]
    for column in ("open", "high", "low", "close"):
        work[column] = pd.to_numeric(work[column], errors="coerce")
    work = work.dropna(subset=["open", "high", "low", "close"])
    if len(work) < 2:
        return {}

    high = work["high"].astype(float)
    low = work["low"].astype(float)
    close = work["close"].astype(float)
    prev_close = close.shift(1)
    true_range = pd.concat(
        [high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1
    ).max(axis=1)
    true_range = true_range.fillna(high - low)
    atr = true_range.ewm(span=14, adjust=False).mean()

    out: dict[str, object] = {"atr_14": atr.iloc[-1]}
    atr_history = atr.dropna()
    atr_last = atr.iloc[-1]
    if len(atr_history) >= 2 and pd.notna(atr_last):
        out["atr_14_pct_rank"] = float((atr_history <= atr_last).mean())
    for span in (20, 50):
        if len(work) >= span:
            out[f"sma_{span}"] = close.rolling(span).mean().iloc[-1]
    return out


@pytest.mark.parametrize("rows", [2, 5, 14, 20, 21, 50, 51, 120, 300])
def test_market_features_indicators_bit_identical_to_legacy(rows: int) -> None:
    """The shared-indicator swap must not move a single feature value."""
    import numpy as np

    rng = np.random.default_rng(rows)
    close = 100.0 + np.cumsum(rng.normal(0, 0.5, rows))
    # Flat stretches exercise degenerate TR/ATR paths, not just the walk.
    close[1::7] = close[::7][: len(close[1::7])]
    frame = pd.DataFrame(
        {
            "open": close - 0.1,
            "high": close + 0.4,
            "low": close - 0.4,
            "close": close,
            "volume": rng.integers(1000, 5000, rows),
        }
    )

    features = market_features_from_frame(frame)
    legacy = _legacy_indicator_features(frame)

    # Bit-identical: _finite only coerces to float, it does not round.
    assert features["atr_14"] == legacy["atr_14"]
    if "atr_14_pct_rank" in legacy:
        assert features["atr_14_pct_rank"] == legacy["atr_14_pct_rank"]
    for span in (20, 50):
        key = f"sma_{span}"
        if key in legacy:
            assert features[key] == legacy[key]
            expected_dist = (close[-1] - legacy[key]) / legacy[key] * 100.0
            assert features[f"dist_{key}_pct"] == expected_dist
        else:
            assert key not in features
            assert f"dist_{key}_pct" not in features
    if "sma_50" in legacy:
        dist_50 = features["dist_sma_50_pct"]
        assert features["trend_regime"] == (
            "above_sma50" if dist_50 > 0 else "below_sma50"
        )


def test_writer_exits_when_closed_and_queue_drained(tmp_path, monkeypatch) -> None:
    """close() drops its sentinel on a full queue; the writer must still exit.

    Regression: the sentinel was the only exit signal, so a full queue at
    close() left the writer thread alive forever.
    """
    monkeypatch.setattr(sa._constants, "DATA_DIR", tmp_path)
    arch = SignalArchive(queue_size=1)
    gate = threading.Event()
    real_write = arch._write_batch

    def _slow_write(batch):
        gate.wait(5.0)
        return real_write(batch)

    monkeypatch.setattr(arch, "_write_batch", _slow_write)
    try:
        arch.record({"type": "x", "logged_at": "2026-11-21T00:00:00+00:00", "n": 1})
        # Wait until the writer holds item 1 inside the gated write, then
        # fill the queue so close()'s sentinel cannot be enqueued.
        deadline = time.monotonic() + 5.0
        while not arch._queue.empty() and time.monotonic() < deadline:
            time.sleep(0.01)
        arch._queue.put_nowait(
            {"type": "x", "logged_at": "2026-11-21T00:00:01+00:00", "n": 2}
        )
        arch.close(timeout=0.2)
        gate.set()
        assert arch._thread is not None
        arch._thread.join(5.0)
        assert not arch._thread.is_alive()
        assert arch.written == 2
    finally:
        gate.set()
        arch.close(timeout=2.0)


def test_short_write_is_an_error_not_retried(archive: SignalArchive, monkeypatch) -> None:
    calls: list[int] = []

    def _short_write(fd: int, data: bytes) -> int:
        calls.append(len(data))
        return len(data) // 2

    monkeypatch.setattr(sa.os, "write", _short_write)
    archive.record({"type": "x", "logged_at": "2026-11-21T00:00:00+00:00"})
    assert archive.flush(timeout=5.0)
    assert len(calls) == 1
    assert archive.write_errors == 1
    assert archive.written == 0


def test_run_daemon_shutdown_flushes_signal_archive(
    archive_env: SignalArchive, monkeypatch, tmp_path
) -> None:
    close_calls: list[float] = []
    real_close = archive_env.close

    def _close(timeout: float = 5.0) -> None:
        close_calls.append(timeout)
        real_close(timeout=timeout)

    monkeypatch.setattr(archive_env, "close", _close)

    class _Scheduler:
        async def start(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    async def _sync_loop(*_args, **_kwargs) -> None:
        sa.get_signal_archive().record(
            {
                "type": "shutdown_flush_probe",
                "logged_at": "2026-11-21T00:00:00+00:00",
            }
        )

    async def _noop_loop(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(daemon, "_recover_failed_services", lambda: [])
    monkeypatch.setattr(daemon, "ServiceScheduler", _Scheduler)
    monkeypatch.setattr(daemon, "LiveTrailingStopManager", lambda **_kwargs: object())
    monkeypatch.setattr(daemon, "sync_deployments_loop", _sync_loop)
    monkeypatch.setattr(daemon, "sync_services_loop", _noop_loop)
    monkeypatch.setattr(daemon, "_poll_balances", _noop_loop)
    monkeypatch.setattr(daemon, "run_trailing_stops_loop", _noop_loop)
    monkeypatch.setattr(daemon, "_backfill_commissions_loop", _noop_loop)
    # The internal strategy loop runs forever by design; like the other
    # gather members it must be stubbed for run_daemon to reach shutdown.
    monkeypatch.setattr(daemon, "run_internal_strategy_loop", _noop_loop)
    monkeypatch.setattr(daemon, "run_protective_stop_maintenance_loop", _noop_loop)

    monkeypatch.setattr(daemon, "run_broker_reconciliation_loop", _noop_loop)

    asyncio.run(daemon.run_daemon(accounts_env=tmp_path / "accounts.env"))

    assert close_calls == [5.0]
    records = [
        record
        for record in _all_records()
        if record.get("type") == "shutdown_flush_probe"
    ]
    assert len(records) == 1


# -- daemon decision integration -----------------------------------------------


def _live_deployment(**overrides) -> LiveDeploymentConfig:
    options = {
        "strategy_name": "ramjet-live",
        "account_id": "acc-1",
        "symbols": ["EURUSD"],
        "timeframe": "15m",
        "signal_source": "internal",
        "signal_config": {},
        "settings": {},
    }
    options.update(overrides)
    return LiveDeploymentConfig(**options)


def _trade_signal(
    symbol: str = "AAPL",
    *,
    action: str = "buy",
    metadata: dict[str, object] | None = None,
) -> TradeSignal:
    signal_metadata = {
        "discord_message_id": "m-1",
        "discord_channel_id": "channel-1",
        "discord_author_id": "bot-1",
        "discord_bot_name": "ramjet",
        "discord_signal_type": "ram_jet_oversold_buy",
        "received_at": datetime.now(timezone.utc).isoformat(),
    }
    signal_metadata.update(metadata or {})
    return TradeSignal(
        action=action,
        symbol=symbol,
        entry_price=190.5,
        stop_loss=185.0,
        take_profit=200.0,
        timeframe="1h",
        metadata=signal_metadata,
    )



def _decision_records() -> list[dict]:
    return [
        record
        for record in _all_records()
        if record.get("type") == "discord_signal_decision"
    ]


def test_claim_and_submit_success_records_traded(
    archive_env: SignalArchive, monkeypatch
) -> None:
    deployment = _live_deployment()
    normalized = _trade_signal()
    live_signal = LiveSignal(
        deployment_id=str(deployment.id),
        symbol="AAPL",
        action="buy",
        theoretical_price=190.5,
        timestamp=datetime.now(timezone.utc),
        metadata=dict(normalized.metadata),
    )
    prepared_signal = SimpleNamespace(
        symbol="AAPL",
        action="buy",
        theoretical_price=190.5,
        metadata={
            "entry_price": 190.5,
            "stop_loss": 185.0,
            "take_profit": 200.0,
        },
    )

    async def _prepare_order(_adapter, _deployment, _signal):
        return prepared_signal, 1.0

    async def _caps_passthrough(_adapter, _deployment, _signal, *, qty, risk_config):
        # The caps have their own suite (test_live_pre_submit_caps.py); this
        # test pins the archive record, so the check is stubbed to a pass —
        # the SimpleNamespace signal/adapter doubles cannot satisfy its
        # broker reads.
        return qty

    class _Adapter:
        async def submit_order(self, _signal, qty=None):
            return "ord-42"

        async def get_quote(self, symbol):
            from live_runner.base_adapter import LiveQuote

            return LiveQuote(
                bid=190.5,
                ask=190.5,
                timestamp=datetime.now(timezone.utc),
                source="test",
            )

        async def get_pip_value(self, symbol):
            from live_runner.base_adapter import LivePipValue

            return LivePipValue(
                value=1.0,
                units_per_qty=1.0,
                conversion_rate=1.0,
                quote_asset="USD",
                account_asset="USD",
                source="test",
            )

        async def get_equity(self):
            return 100_000.0

        async def get_used_margin(self):
            return 0.0

    monkeypatch.setattr(daemon, "prepare_order_with_risk", _prepare_order)
    monkeypatch.setattr(daemon, "enforce_pre_submit_caps", _caps_passthrough)
    monkeypatch.setattr(
        daemon, "claim_live_deployment_submission", lambda *_a, **_k: True
    )
    monkeypatch.setattr(
        daemon, "release_live_deployment_submission", lambda *_a, **_k: True
    )

    decision = SignalDecisionRecorder(
        trade_signal=normalized,
        account_id="acc-1",
        deployment=deployment,
        archive=archive_env,
    )
    asyncio.run(
        daemon._prepare_claim_and_submit_signal(
            "acc-1",
            _Adapter(),
            deployment,
            normalized,
            live_signal,
            is_exit=False,
            decision=decision,
        )
    )
    archive_env.flush(timeout=5.0)
    records = [r for r in _all_records() if r["type"] == "discord_signal_decision"]
    assert len(records) == 1
    assert records[0]["outcome"] == "traded"
    assert records[0]["broker_order_id"] == "ord-42"


def test_claim_and_submit_nothing_to_exit_records_ignored(
    archive_env: SignalArchive, monkeypatch
) -> None:
    deployment = _live_deployment()
    normalized = _trade_signal()
    live_signal = LiveSignal(
        deployment_id=str(deployment.id),
        symbol="AAPL",
        action="sell",
        theoretical_price=190.5,
        timestamp=datetime.now(timezone.utc),
        metadata=dict(normalized.metadata),
    )

    async def _prepare_order(_adapter, _deployment, _signal):
        raise daemon.NothingToExitError("nothing to close", broker_qty=0.0)

    monkeypatch.setattr(daemon, "prepare_order_with_risk", _prepare_order)

    decision = SignalDecisionRecorder(
        trade_signal=normalized,
        account_id="acc-1",
        deployment=deployment,
        archive=archive_env,
    )
    asyncio.run(
        daemon._prepare_claim_and_submit_signal(
            "acc-1",
            object(),
            deployment,
            normalized,
            live_signal,
            is_exit=True,
            decision=decision,
        )
    )
    archive_env.flush(timeout=5.0)
    records = [r for r in _all_records() if r["type"] == "discord_signal_decision"]
    assert len(records) == 1
    assert records[0]["outcome"] == "ignored"
    assert records[0]["reason"] == "nothing_to_exit"


