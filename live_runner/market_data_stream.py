from __future__ import annotations

import asyncio
import threading
from collections import defaultdict, deque
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from live_runner.alpaca_adapter import resolve_alpaca_credentials
from live_runner.symbol_class import (
    UnclassifiableSymbolError,
    canonical_crypto_symbol,
    classify_symbol,
)
from shared.broker_facts import find_broker_facts
from shared.logging import get_logger
from shared.models import LiveAccountConfig, LiveDeploymentConfig
from shared.money import parse_money

logger = get_logger("live-runner")


def _is_crypto_symbol(symbol: str) -> bool:
    """True for a known crypto pair in any form; raises if unclassifiable.

    Never falls back to ``False``: an unclassifiable symbol silently routed to the stock
    feed gets no data (issue #122).
    """
    return classify_symbol(symbol) == "crypto"


def _bar_key(symbol: str) -> str:
    """Storage key for bars: crypto pairs share one canonical form (``BTC/USD``).

    An unclassifiable symbol keeps its normalized spelling, which
    :meth:`refresh_from_deployments` would have refused to subscribe. That
    acceptance is logged rather than silent: bars keyed under a symbol the
    refresh loop rejected are invisible to a canonical lookup, and an operator
    needs to see the key they were stored under (issue #122).
    """
    normalized = _normalize_symbol(symbol)
    try:
        if classify_symbol(normalized) == "crypto":
            return canonical_crypto_symbol(normalized)
    except UnclassifiableSymbolError as exc:
        logger.warning(
            "Storing market-data bars under an unclassified symbol key",
            extra={"data": {"symbol": normalized, "error": str(exc)}},
        )
    return normalized


def _normalize_symbol(symbol: str) -> str:
    return str(symbol or "").strip().upper()


def _is_connection_limit_error(error: BaseException) -> bool:
    return "connection limit exceeded" in str(error).strip().lower()


def _serialize_bar_payload(bar: Any) -> dict[str, Any]:
    """Serialize one bar; every money field is strict-parsed.

    ``volume=None`` drops the bar via the caller's ``ValueError`` handler —
    fine for Alpaca, whose ``Bar.volume`` is required, but a feed that can
    legitimately report no volume must not reuse this serializer unchanged.
    """
    symbol = _normalize_symbol(getattr(bar, "symbol", ""))
    ts = getattr(bar, "timestamp", None)
    if isinstance(ts, str):
        parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    elif isinstance(ts, datetime):
        parsed = ts if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)
    else:
        parsed = datetime.now(timezone.utc)
    return {
        "symbol": symbol,
        "timestamp": parsed.isoformat(),
        "time": float(parsed.timestamp()),
        "open": parse_money(getattr(bar, "open", None)),
        "high": parse_money(getattr(bar, "high", None)),
        "low": parse_money(getattr(bar, "low", None)),
        "close": parse_money(getattr(bar, "close", None)),
        "volume": parse_money(getattr(bar, "volume", None)),
    }


@dataclass(frozen=True)
class _CredentialKey:
    api_key: str
    secret_key: str
    paper: bool


class _StreamWorker:
    def __init__(
        self,
        *,
        kind: str,
        api_key: str,
        secret_key: str,
        paper: bool,
        bar_handler: Any,
    ) -> None:
        self.kind = kind
        self.api_key = api_key
        self.secret_key = secret_key
        self.paper = paper
        self.bar_handler = bar_handler
        self.stream: Any | None = None
        self.thread: threading.Thread | None = None
        self._running = False
        self._symbols: set[str] = set()
        self._lock = threading.Lock()

    def _create_stream(self) -> Any:
        if self.kind == "stock":
            from alpaca.data.enums import DataFeed
            from alpaca.data.live import StockDataStream

            return StockDataStream(
                self.api_key,
                self.secret_key,
                feed=DataFeed.IEX if self.paper else DataFeed.SIP,
            )
        from alpaca.data.live import CryptoDataStream

        return CryptoDataStream(self.api_key, self.secret_key)

    def start(self) -> None:
        if self._running:
            return
        self.stream = self._create_stream()
        self._running = True
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        assert self.stream is not None
        backoff = 2.0
        while self._running:
            try:
                # A failed reconnect setup leaves no stream (set to None below): the
                # except path then backs off and retries the setup, as it always did
                # when `.run()` was called on None.
                stream = self.stream
                if stream is None:
                    raise RuntimeError("market data stream is not set up")
                stream.run()
                backoff = 2.0
            except Exception as exc:  # except-kind: loop-survival
                if not self._running:
                    break
                if _is_connection_limit_error(exc):
                    logger.warning(
                        "Alpaca market data stream stopped due to websocket connection limit",
                        extra={
                            "data": {
                                "kind": self.kind,
                                "paper": self.paper,
                                "error": str(exc),
                            }
                        },
                    )
                    self._running = False
                    break
                logger.warning(
                    "Alpaca market data stream disconnected, retrying",
                    extra={
                        "data": {
                            "kind": self.kind,
                            "paper": self.paper,
                            "error": str(exc),
                            "retry_in_seconds": backoff,
                        }
                    },
                )
                try:
                    self.stream = self._create_stream()
                    with self._lock:
                        symbols = sorted(self._symbols)
                    if symbols:
                        self._subscribe_symbols(symbols)
                except Exception as setup_exc:  # except-kind: loop-survival
                    # A failed reconnect must not kill the worker: the next
                    # pass retries stream.run()/recreate on the backoff below.
                    logger.warning(
                        "Alpaca market data stream reconnect setup failed, retrying",
                        extra={
                            "data": {
                                "kind": self.kind,
                                "paper": self.paper,
                                "error": str(setup_exc),
                                "retry_in_seconds": backoff,
                            }
                        },
                    )
                    self.stream = None
                import time

                time.sleep(backoff)
                backoff = min(backoff * 2.0, 30.0)

    def _subscribe_symbols(self, symbols: list[str]) -> None:
        if not symbols or self.stream is None:
            return
        self.stream.subscribe_bars(self.bar_handler, *symbols)

    def set_symbols(self, symbols: set[str]) -> None:
        normalized = {_normalize_symbol(symbol) for symbol in symbols if _normalize_symbol(symbol)}
        with self._lock:
            self._symbols = normalized
        if self.stream is None:
            return
        if hasattr(self.stream, "unsubscribe_bars"):
            try:
                self.stream.unsubscribe_bars()
            except Exception:  # except-kind: loop-survival  # noqa: S110
                pass
        if normalized:
            self._subscribe_symbols(sorted(normalized))

    def stop(self) -> None:
        self._running = False
        stream = self.stream
        if stream is not None and hasattr(stream, "stop"):
            try:
                stream.stop()
            except Exception:  # except-kind: loop-survival  # noqa: S110
                pass


class LiveMarketDataStreamService:
    def __init__(
        self,
        *,
        max_bars_per_symbol: int = 500,
        env_values: dict[str, str] | None = None,
    ) -> None:
        self._max_bars_per_symbol = max(10, int(max_bars_per_symbol))
        self._bars: dict[str, deque[dict[str, Any]]] = defaultdict(
            lambda: deque(maxlen=self._max_bars_per_symbol)
        )
        self._workers: dict[tuple[_CredentialKey, str], _StreamWorker] = {}
        self._lock = threading.Lock()
        # C1: file-first credential source so quotes resolve the same
        # credentials as execution (never process-env while trading on file).
        self._env_values = env_values

    async def refresh_from_deployments(
        self,
        deployments: list[LiveDeploymentConfig],
        account_lookup: dict[str, LiveAccountConfig],
        *,
        env_values: dict[str, str] | None = None,
    ) -> None:
        try:
            await asyncio.to_thread(
                self._refresh_sync, deployments, account_lookup, env_values
            )
        except ModuleNotFoundError:
            logger.info(
                "alpaca-py market data stream unavailable; install alpaca-py to enable live quotes"
            )

    def _refresh_sync(
        self,
        deployments: list[LiveDeploymentConfig],
        account_lookup: dict[str, LiveAccountConfig],
        env_values: dict[str, str] | None = None,
    ) -> None:
        target_symbols: dict[tuple[_CredentialKey, str], set[str]] = defaultdict(set)
        for deployment in deployments:
            if str(deployment.status or "").upper() != "ACTIVE":
                continue
            account = account_lookup.get(deployment.account_id)
            if account is None:
                continue
            facts = find_broker_facts(account.broker)
            if facts is None or not facts.supports_market_data_stream:
                continue
            credentials = resolve_alpaca_credentials(
                account_id=account.id,
                broker_login=account.broker_login,
                env=env_values if env_values is not None else self._env_values,
            )
            if credentials is None:
                continue
            api_key, secret_key, paper = credentials
            key = _CredentialKey(api_key=api_key, secret_key=secret_key, paper=paper)
            for raw_symbol in deployment.symbols:
                symbol = _normalize_symbol(raw_symbol)
                if not symbol:
                    continue
                try:
                    stream_kind = classify_symbol(symbol)
                except UnclassifiableSymbolError as exc:
                    logger.error(
                        "Refusing to subscribe unclassifiable symbol to market data",
                        extra={
                            "data": {
                                "deployment_id": str(deployment.id),
                                "symbol": symbol,
                                "error": str(exc),
                            }
                        },
                    )
                    continue
                if stream_kind == "crypto":
                    symbol = canonical_crypto_symbol(symbol)
                target_symbols[(key, stream_kind)].add(symbol)

        # B2: decide under the lock, do network I/O outside it — stop/start/
        # set_symbols perform websocket I/O and must never hold the lock
        # (same pattern as _stop_sync below).
        with self._lock:
            worker_keys = set(self._workers.keys())
            target_keys = set(target_symbols.keys())
            stopped = [
                self._workers.pop(worker_key, None)
                for worker_key in worker_keys - target_keys
            ]
            to_start: list[tuple[tuple[_CredentialKey, str], set[str]]] = []
            to_update: list[tuple[_StreamWorker, set[str]]] = []
            for worker_key, symbols in target_symbols.items():
                worker = self._workers.get(worker_key)
                if worker is None:
                    to_start.append((worker_key, symbols))
                else:
                    to_update.append((worker, symbols))
        for worker in stopped:
            if worker is not None:
                worker.stop()
        for worker_key, symbols in to_start:
            credentials_key, stream_kind = worker_key
            worker = _StreamWorker(
                kind=stream_kind,
                api_key=credentials_key.api_key,
                secret_key=credentials_key.secret_key,
                paper=credentials_key.paper,
                bar_handler=self._on_bar,
            )
            worker.start()
            with self._lock:
                keep_new = worker_key not in self._workers
                if keep_new:
                    self._workers[worker_key] = worker
            if not keep_new:
                # Lost a concurrent refresh race — stop the spare worker.
                worker.stop()
                continue
            worker.set_symbols(symbols)
        for worker, symbols in to_update:
            worker.set_symbols(symbols)

    async def stop(self) -> None:
        await asyncio.to_thread(self._stop_sync)

    def _stop_sync(self) -> None:
        with self._lock:
            workers = list(self._workers.values())
            self._workers.clear()
        for worker in workers:
            worker.stop()

    async def get_quote_payload(self, symbol: str) -> dict[str, Any]:
        normalized = _normalize_symbol(symbol)
        if not normalized:
            return {"symbol": "", "latest": None, "bars": []}
        bars = await asyncio.to_thread(self._bars_for_symbol, _bar_key(normalized))
        latest = bars[-1] if bars else None
        return {"symbol": normalized, "latest": latest, "bars": bars}

    def _bars_for_symbol(self, symbol: str) -> list[dict[str, Any]]:
        with self._lock:
            queue = self._bars.get(symbol)
            if queue is None:
                return []
            return list(queue)

    async def ingest_manual_bars(self, bars: Iterable[dict[str, Any]]) -> None:
        await asyncio.to_thread(self._ingest_manual_bars_sync, list(bars))

    def _ingest_manual_bars_sync(self, bars: list[dict[str, Any]]) -> None:
        with self._lock:
            for bar in bars:
                symbol = _bar_key(str(bar.get("symbol") or ""))
                if not symbol:
                    continue
                queue = self._bars[symbol]
                queue.append(dict(bar))

    async def _on_bar(self, bar: Any) -> None:
        try:
            payload = _serialize_bar_payload(bar)
        except ValueError as exc:
            # A bar with an unreadable money field is refused, never stored as
            # zeros: a 0.0 close is a price a strategy could trade on.
            logger.error(
                "Dropping market-data bar with unreadable price/volume",
                exc_info=exc,
                extra={
                    "data": {
                        "symbol": _normalize_symbol(getattr(bar, "symbol", "")),
                        "error": str(exc),
                    }
                },
            )
            return
        symbol = _bar_key(payload["symbol"])
        if not symbol:
            return
        await asyncio.to_thread(self._append_bar_sync, symbol, payload)

    def _append_bar_sync(self, symbol: str, payload: dict[str, Any]) -> None:
        with self._lock:
            self._bars[symbol].append(payload)
