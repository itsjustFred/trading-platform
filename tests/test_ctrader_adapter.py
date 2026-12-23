import asyncio
import math
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from live_runner.ctrader_adapter import (
    _ACCOUNT_TYPE_RETRY_SECONDS,
    _EXECUTION_RECONCILE_WAKE,
    CTraderApiError,
    CTraderAuthTerminalError,
    CTraderLiveAdapter,
    CTraderUnknownOutcomeError,
    _is_already_logged_in_error,
    _is_terminal_auth_error,
)
from live_runner.ledger import writer as ledger_writer
from shared.db import core as _db_core
from shared.money import MoneyParseError


def test_is_already_logged_in_error_detects_code() -> None:
    assert _is_already_logged_in_error("ALREADY_LOGGED_IN", "")


def test_is_already_logged_in_error_detects_message() -> None:
    assert _is_already_logged_in_error("", "Account is already logged in")


def test_is_already_logged_in_error_detects_underscored_message() -> None:
    assert _is_already_logged_in_error(
        "",
        "ALREADY_LOGGED_IN: Open API application is already authorized",
    )


def test_is_terminal_auth_error_detects_not_authorized_message() -> None:
    assert _is_terminal_auth_error("", "Trading account is not authorized")


def test_is_terminal_auth_error_detects_invalid_token_code() -> None:
    assert _is_terminal_auth_error("INVALID_TOKEN", "")


def test_is_terminal_auth_error_detects_ctrader_invalid_token_code() -> None:
    assert _is_terminal_auth_error("CH_ACCESS_TOKEN_INVALID", "")


def test_is_terminal_auth_error_ignores_transient_timeout() -> None:
    assert not _is_terminal_auth_error("TIMEOUT", "Connection timeout")


def test_connection_scoped_tcp_protocol_gives_each_connection_its_own_send_queue() -> None:
    """Regression for the shared ``TcpProtocol._send_queue`` class attribute.

    ctrader-open-api 0.9.2 keeps ``_send_queue``/``_send_task``/
    ``_lastSendMessageTime`` on the CLASS, so every protocol instance in the
    process drains one deque: with one adapter per account an AccountAuth
    request queued by one client can be written on another account's socket,
    the response then resolves on the wrong ``Client`` and the real request
    times out - the flap that left exactly one cTrader account authenticated
    per daemon start.
    """
    from ctrader_open_api import TcpProtocol

    from live_runner.ctrader_adapter import _connection_scoped_tcp_protocol

    raw_first, raw_second = TcpProtocol(), TcpProtocol()
    assert raw_first._send_queue is raw_second._send_queue

    protocol_cls = _connection_scoped_tcp_protocol()
    assert issubclass(protocol_cls, TcpProtocol)

    first, second = protocol_cls(), protocol_cls()
    assert "_send_queue" in first.__dict__
    assert "_send_queue" in second.__dict__
    assert first._send_queue is not second._send_queue

    first.send(b"alpha")
    second.send(b"beta")

    assert [entry[1] for entry in first._send_queue] == [b"alpha"]
    assert [entry[1] for entry in second._send_queue] == [b"beta"]


def test_connection_scoped_tcp_protocol_drains_only_its_own_queue() -> None:
    """``_sendStrings`` must write queued bytes on the owning connection only."""
    from live_runner.ctrader_adapter import _connection_scoped_tcp_protocol

    class _Transport:
        def __init__(self) -> None:
            self.written = b""

        def write(self, data: bytes) -> None:
            self.written += data

    first, second = _connection_scoped_tcp_protocol()(), _connection_scoped_tcp_protocol()()
    for protocol in (first, second):
        protocol.factory = SimpleNamespace(numberOfMessagesToSendPerSecond=5)
        protocol.transport = _Transport()

    first.send(b"alpha")
    second.send(b"beta")
    first._sendStrings()
    second._sendStrings()

    assert first.transport.written.endswith(b"alpha")
    assert b"beta" not in first.transport.written
    assert second.transport.written.endswith(b"beta")
    assert b"alpha" not in second.transport.written
    assert len(first._send_queue) == 0
    assert len(second._send_queue) == 0


def test_load_openapi_types_installs_connection_scoped_protocol(monkeypatch) -> None:
    """The loader must hand Twisted the per-connection protocol, not the
    upstream class carrying the process-wide shared send queue.

    ``_ensure_asyncio_twisted_reactor`` is stubbed: the reactor install was
    the only reason this test needed a subprocess, and a child process would
    have to be given a sandboxed environment explicitly
    (``tests/conftest.py``) because importing ``shared.constants``
    loads the checkout's real ``.env``.
    """
    from live_runner import ctrader_adapter as module

    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    adapter._client_class = None
    # Not a real loop: only reached if the stubbed reactor install is bypassed,
    # and ``_load_openapi_types`` never awaits on it in this test.
    adapter._loop = object()
    monkeypatch.setattr(module, "_ensure_asyncio_twisted_reactor", lambda _loop: None)

    adapter._load_openapi_types()

    from ctrader_open_api import TcpProtocol

    assert issubclass(adapter._TcpProtocol, TcpProtocol)
    assert adapter._TcpProtocol is not TcpProtocol
    first, second = adapter._TcpProtocol(), adapter._TcpProtocol()
    assert first._send_queue is not second._send_queue


def test_load_openapi_types_rejects_a_classification_set_naming_a_missing_member(
    monkeypatch,
) -> None:
    """The load-time check must fire when an explicit set names a member the
    loaded enum does not have.

    Without it a renamed or future member would only surface at request time -
    every event failing closed, or worse, a refusal passing as success. The
    reactor install is stubbed exactly like the protocol test above; the real
    ``ctrader_open_api`` messages are what make the member check meaningful.
    """
    from live_runner import ctrader_adapter as module

    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    adapter._client_class = None
    adapter._loop = object()
    monkeypatch.setattr(module, "_ensure_asyncio_twisted_reactor", lambda _loop: None)
    monkeypatch.setattr(
        module,
        "_REJECTION_EXECUTION_TYPES",
        module._REJECTION_EXECUTION_TYPES | {"ORDER_AMEND_REJECTED"},
    )

    with pytest.raises(RuntimeError, match="cannot classify"):
        adapter._load_openapi_types()


def test_upstream_tcp_protocol_layout_is_pinned() -> None:
    """Fail loudly if a ctrader-open-api upgrade changes the send internals.

    ``_connection_scoped_tcp_protocol`` re-declares ``_send_queue`` (and,
    defensively, ``_send_task``/``_lastSendMessageTime``) per instance because
    0.9.2 keeps them as class attributes. If an upgrade renames or removes
    them, this test fails so the subclass is re-reviewed instead of silently
    pinning dead attributes while upstream shares state another way.
    """
    from collections import deque

    from ctrader_open_api import TcpProtocol

    assert isinstance(TcpProtocol.__dict__.get("_send_queue"), deque)
    assert "_send_task" in TcpProtocol.__dict__
    assert "_lastSendMessageTime" in TcpProtocol.__dict__
    for name in ("send", "_sendStrings", "connectionMade", "connectionLost"):
        assert name in TcpProtocol.__dict__


def _real_proto_message_adapter(account_id: int = 46736452):
    """Adapter wired for ``_on_message`` with the real cTrader proto classes."""
    from ctrader_open_api import Protobuf
    from ctrader_open_api.messages.OpenApiCommonMessages_pb2 import ProtoMessage
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAErrorRes,
        ProtoOAExecutionEvent,
        ProtoOAOrderErrorEvent,
        ProtoOASpotEvent,
    )

    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="token",
        account_id=str(account_id),
    )
    client = object()
    adapter._client = client
    adapter._heartbeat_payload_type = -1
    adapter._spot_payload_type = ProtoOASpotEvent().payloadType
    adapter._execution_payload_type = ProtoOAExecutionEvent().payloadType
    adapter._error_payload_type = ProtoOAErrorRes().payloadType
    adapter._order_error_payload_type = ProtoOAOrderErrorEvent().payloadType
    adapter._Protobuf = Protobuf
    return adapter, client, ProtoMessage


def _wire_payload(ProtoMessage, payload):
    return ProtoMessage(
        payload=payload.SerializeToString(), payloadType=payload.payloadType
    )


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        bits = value & 0x7F
        value >>= 7
        out.append(bits | 0x80 if value else bits)
        if not value:
            return bytes(out)


def _disconnect_event_without_account_id(ProtoMessage, payload_type: int):
    """Real wire bytes for ``ProtoOAAccountDisconnectEvent`` with
    ``ctidTraderAccountId`` ABSENT.

    The field is proto2-required, so ``SerializeToString`` refuses to emit a
    message that never set it - but the broker can still send those bytes and
    python protobuf decodes them with the field reading back as ``0``. Only
    field 1 (``payloadType``, varint) is encoded here.
    """
    return ProtoMessage(payload=b"\x08" + _varint(payload_type), payloadType=payload_type)


def test_on_message_drops_events_for_a_different_account(caplog) -> None:
    """An event naming another ``ctidTraderAccountId`` must not be queued,
    persisted or latched under this adapter's account.

    Defence in depth behind the per-connection send queue: if a payload for
    account A ever lands on account B's connection again (a future
    multiplexed transport, another library quirk), B drops it instead of
    booking A's fill against B's ``account_config_id``.
    """
    import logging

    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAErrorRes,
        ProtoOAExecutionEvent,
        ProtoOAOrderErrorEvent,
        ProtoOASpotEvent,
    )
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAOrder,
        ProtoOAOrderStatus,
        ProtoOAOrderType,
        ProtoOATradeData,
        ProtoOATradeSide,
    )

    adapter, client, ProtoMessage = _real_proto_message_adapter()
    foreign_account = 11111111

    foreign_payloads = [
        ProtoOAExecutionEvent(
            ctidTraderAccountId=foreign_account,
            executionType=2,
            order=ProtoOAOrder(
                orderId=45678,
                tradeData=ProtoOATradeData(
                    symbolId=1, volume=1000, tradeSide=ProtoOATradeSide.BUY
                ),
                orderType=ProtoOAOrderType.MARKET,
                orderStatus=ProtoOAOrderStatus.ORDER_STATUS_ACCEPTED,
            ),
        ),
        ProtoOASpotEvent(ctidTraderAccountId=foreign_account, symbolId=1),
        ProtoOAOrderErrorEvent(
            ctidTraderAccountId=foreign_account,
            errorCode="TRADING_BAD_VOLUME",
            description="bad volume",
            orderId=45678,
        ),
        ProtoOAErrorRes(
            ctidTraderAccountId=foreign_account,
            errorCode="TRADING_ACCOUNT_IS_NOT_AUTHORIZED",
            description="Trading account is not authorized",
        ),
    ]

    with caplog.at_level(logging.WARNING, logger="live-runner"):
        for payload in foreign_payloads:
            adapter._on_message(client, _wire_payload(ProtoMessage, payload))
            adapter._on_message(client, _wire_payload(ProtoMessage, payload))

    assert adapter._execution_queue.empty()
    assert adapter._terminal_auth_failure_reason == ""
    assert adapter._terminal_auth_failure_code == ""
    drops = [
        record
        for record in caplog.records
        if "different account" in record.getMessage()
    ]
    # SpotEvent is the only rate-limited type (a quote drip cannot flood the
    # log); every other dropped payload is logged each time so a lost
    # fill/rejection on the foreign account leaves a trace with its ids.
    spot_type = ProtoOASpotEvent().payloadType
    counts: dict[int, int] = {}
    for record in drops:
        counts[record.data["payload_type"]] = counts.get(record.data["payload_type"], 0) + 1
    assert counts[spot_type] == 1
    for payload in foreign_payloads:
        expected = 1 if payload.payloadType == spot_type else 2
        assert counts[payload.payloadType] == expected
    assert len(drops) == 1 + 2 * (len(foreign_payloads) - 1)
    assert all(record.data["payload_account_id"] == foreign_account for record in drops)

    by_type = {record.data["payload_type"]: record.data for record in drops}
    assert by_type[ProtoOAExecutionEvent().payloadType]["orderId"] == 45678
    assert by_type[ProtoOAOrderErrorEvent().payloadType]["orderId"] == 45678
    assert (
        by_type[ProtoOAErrorRes().payloadType]["errorCode"]
        == "TRADING_ACCOUNT_IS_NOT_AUTHORIZED"
    )


def test_on_message_accepts_payloads_for_its_own_account() -> None:
    from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOAExecutionEvent

    adapter, client, ProtoMessage = _real_proto_message_adapter()

    adapter._on_message(
        client,
        _wire_payload(
            ProtoMessage,
            ProtoOAExecutionEvent(ctidTraderAccountId=46736452, executionType=2),
        ),
    )

    assert not adapter._execution_queue.empty()


def test_on_message_accepts_error_res_without_account_id(caplog) -> None:
    """``ProtoOAErrorRes.ctidTraderAccountId`` is optional; unset must not be
    treated as foreign (it reads back as ``0``, never a real account id)."""
    import logging

    from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOAErrorRes

    adapter, client, ProtoMessage = _real_proto_message_adapter()

    with caplog.at_level(logging.WARNING, logger="live-runner"):
        adapter._on_message(
            client,
            _wire_payload(
                ProtoMessage,
                ProtoOAErrorRes(errorCode="SOME_ERROR", description="boom"),
            ),
        )

    assert any("API error response" in record.getMessage() for record in caplog.records)
    assert not any("different account" in record.getMessage() for record in caplog.records)


class _StubRefreshTokenReq:
    def __init__(self) -> None:
        self.refreshToken = ""


class _StubRefreshTokenRes:
    accessToken = "new_access"
    refreshToken = "new_refresh"
    expiresIn = 2628000


class _StubAccountAuthReq:
    def __init__(self) -> None:
        self.ctidTraderAccountId = 0
        self.accessToken = ""


class _StubAccountAuthRes:
    pass


def _lifecycle_event_adapter(account_id: int = 46736452):
    """Adapter wired for the server lifecycle events with real proto classes."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountDisconnectEvent,
        ProtoOAAccountsTokenInvalidatedEvent,
    )

    adapter, client, ProtoMessage = _real_proto_message_adapter(account_id)
    adapter._account_disconnect_payload_type = ProtoOAAccountDisconnectEvent().payloadType
    adapter._accounts_token_invalidated_payload_type = (
        ProtoOAAccountsTokenInvalidatedEvent().payloadType
    )
    adapter._connected = True
    adapter._authenticated = True
    adapter._connected_event.set()
    return adapter, client, ProtoMessage


def _assert_session_dropped_for_reconnect(adapter) -> None:
    """Both lifecycle events must leave nothing that can submit on the dead session."""
    assert adapter._client is None
    assert adapter._connected is False
    assert adapter._authenticated is False
    assert adapter._connected_event.is_set() is False
    assert adapter._terminal_auth_failure_reason == ""
    assert adapter._terminal_auth_failure_code == ""


def test_on_message_account_disconnect_event_drops_session_for_reconnect(caplog) -> None:
    """A server-side account disconnect is transient: the session state is
    dropped so the next ``connect()`` re-authenticates, and no terminal auth
    latch is set."""
    import logging

    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountDisconnectEvent,
    )

    adapter, client, ProtoMessage = _lifecycle_event_adapter()

    with caplog.at_level(logging.WARNING, logger="trading.live-runner"):
        adapter._on_message(
            client,
            _wire_payload(
                ProtoMessage,
                ProtoOAAccountDisconnectEvent(ctidTraderAccountId=46736452),
            ),
        )

    _assert_session_dropped_for_reconnect(adapter)
    assert any(
        "disconnect" in record.getMessage().lower() for record in caplog.records
    )


def test_on_message_account_disconnect_event_ignores_foreign_account(caplog) -> None:
    """A disconnect event naming another account must not touch this session."""
    import logging

    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountDisconnectEvent,
    )

    adapter, client, ProtoMessage = _lifecycle_event_adapter()

    with caplog.at_level(logging.DEBUG, logger="trading.live-runner"):
        adapter._on_message(
            client,
            _wire_payload(
                ProtoMessage,
                ProtoOAAccountDisconnectEvent(ctidTraderAccountId=11111111),
            ),
        )

    assert adapter._client is client
    assert adapter._connected is True
    assert adapter._authenticated is True
    assert any(
        record.levelname == "DEBUG" and "different account" in record.getMessage()
        for record in caplog.records
    )
    assert not any(
        record.levelname == "WARNING" and "disconnect" in record.getMessage().lower()
        for record in caplog.records
    )


def test_on_message_accounts_token_invalidated_event_drops_session(caplog) -> None:
    """A server-side token invalidation drops the authenticated session so the
    next connect re-auths through the existing refresh flow."""
    import logging

    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountsTokenInvalidatedEvent,
    )

    adapter, client, ProtoMessage = _lifecycle_event_adapter()

    with caplog.at_level(logging.WARNING, logger="trading.live-runner"):
        adapter._on_message(
            client,
            _wire_payload(
                ProtoMessage,
                ProtoOAAccountsTokenInvalidatedEvent(
                    ctidTraderAccountIds=[46736452],
                    reason="token revoked",
                ),
            ),
        )

    _assert_session_dropped_for_reconnect(adapter)
    assert any(
        "token revoked" in record.getMessage() for record in caplog.records
    )


def test_on_message_accounts_token_invalidated_event_ignores_foreign_accounts(
    caplog,
) -> None:
    """A token-invalidation event that does not name this account is ignored."""
    import logging

    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountsTokenInvalidatedEvent,
    )

    adapter, client, ProtoMessage = _lifecycle_event_adapter()

    with caplog.at_level(logging.DEBUG, logger="trading.live-runner"):
        adapter._on_message(
            client,
            _wire_payload(
                ProtoMessage,
                ProtoOAAccountsTokenInvalidatedEvent(
                    ctidTraderAccountIds=[11111111, 22222222],
                    reason="token revoked",
                ),
            ),
        )

    assert adapter._client is client
    assert adapter._connected is True
    assert adapter._authenticated is True
    assert any(
        record.levelname == "DEBUG" and "different account" in record.getMessage()
        for record in caplog.records
    )
    assert not any(
        record.levelname == "WARNING" and "invalidated" in record.getMessage().lower()
        for record in caplog.records
    )


def test_on_message_accounts_token_invalidated_event_without_account_ids_fails_closed(
    caplog,
) -> None:
    """An invalidation event that names no account cannot be proven foreign;
    the safe direction is to drop the session and re-auth."""
    import logging

    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountsTokenInvalidatedEvent,
    )

    adapter, client, ProtoMessage = _lifecycle_event_adapter()

    with caplog.at_level(logging.WARNING, logger="trading.live-runner"):
        adapter._on_message(
            client,
            _wire_payload(
                ProtoMessage,
                ProtoOAAccountsTokenInvalidatedEvent(reason="token revoked"),
            ),
        )

    _assert_session_dropped_for_reconnect(adapter)


def _stub_successful_reconnect(adapter, monkeypatch) -> list[str]:
    """Wire ``connect()`` to a fake transport that authenticates immediately."""
    calls: list[str] = []

    client = SimpleNamespace(running=False)

    def start_service() -> None:
        client.running = True
        adapter._on_connected(client)

    client.startService = start_service

    async def authenticate() -> None:
        calls.append("authenticate")
        adapter._authenticated = True
        adapter._symbol_name_to_id = {"EURUSD": 1}

    async def reconcile(*, max_signals: int = 200) -> int:
        calls.append("reconcile")
        return 0

    monkeypatch.setattr(adapter, "_load_openapi_types", lambda: None)
    monkeypatch.setattr(adapter, "_create_client", lambda: client)
    monkeypatch.setattr(adapter, "_authenticate", authenticate)
    monkeypatch.setattr(adapter, "reconcile_executions", reconcile)
    return calls


def test_connect_after_disconnect_event_reauthenticates(monkeypatch) -> None:
    """The transient disconnect must be recovered by the ordinary connect
    path: fresh transport, ``_authenticate`` re-run, session restored."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountDisconnectEvent,
    )

    adapter, client, ProtoMessage = _lifecycle_event_adapter()
    calls = _stub_successful_reconnect(adapter, monkeypatch)

    adapter._on_message(
        client,
        _wire_payload(
            ProtoMessage,
            ProtoOAAccountDisconnectEvent(ctidTraderAccountId=46736452),
        ),
    )
    _assert_session_dropped_for_reconnect(adapter)

    asyncio.run(adapter.connect())

    assert calls == ["authenticate", "reconcile"]
    assert adapter._authenticated is True
    assert adapter._connected is True
    assert adapter._client is not None


def test_connect_after_token_invalidation_reauthenticates(monkeypatch) -> None:
    """After a token-invalidation event the next connect() re-auths through
    the same path; the refresh itself happens inside account-auth recovery."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountsTokenInvalidatedEvent,
    )

    adapter, client, ProtoMessage = _lifecycle_event_adapter()
    calls = _stub_successful_reconnect(adapter, monkeypatch)

    adapter._on_message(
        client,
        _wire_payload(
            ProtoMessage,
            ProtoOAAccountsTokenInvalidatedEvent(
                ctidTraderAccountIds=[46736452], reason="token revoked"
            ),
        ),
    )
    _assert_session_dropped_for_reconnect(adapter)

    asyncio.run(adapter.connect())

    assert calls == ["authenticate", "reconcile"]
    assert adapter._authenticated is True


def test_submit_order_after_token_invalidation_fails_closed_before_sending(
    monkeypatch,
) -> None:
    """An order submitted after a token-invalidation event must never reach
    the dead session: the refusal is provably pre-request, so the caller does
    not have to treat the outcome as unknown."""
    import uuid
    from datetime import datetime, timezone

    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountsTokenInvalidatedEvent,
    )

    from live_runner import ctrader_adapter as module
    from live_runner.base_adapter import is_order_not_submitted
    from shared.models import LiveSignal

    adapter, client, ProtoMessage = _lifecycle_event_adapter()
    adapter._symbol_name_to_id = {"EURUSD": 1}

    adapter._on_message(
        client,
        _wire_payload(
            ProtoMessage,
            ProtoOAAccountsTokenInvalidatedEvent(
                ctidTraderAccountIds=[46736452], reason="token revoked"
            ),
        ),
    )
    assert adapter._authenticated is False
    assert adapter._client is None

    monkeypatch.setattr(module, "get_live_signal_broker_order_id", lambda _sid: "")

    async def _fail_connect() -> None:
        raise CTraderAuthTerminalError(
            "cTrader token refresh failed", error_code="INVALID_TOKEN"
        )

    adapter.connect = _fail_connect

    async def _unexpected_send(*_args, **_kwargs):
        raise AssertionError(
            "order request reached the broker after a token-invalidation event"
        )

    adapter._send_request_with_refresh_retry = _unexpected_send

    signal = LiveSignal(
        id=uuid.uuid4(),
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime(2026, 11, 26, tzinfo=timezone.utc),
        metadata={"qty": 1.0},
    )

    submit = adapter.submit_order(signal, qty=1.0)
    with pytest.raises(CTraderAuthTerminalError) as excinfo:
        asyncio.run(submit)

    assert is_order_not_submitted(excinfo.value)


def test_on_message_account_disconnect_event_without_account_id_drops_session() -> None:
    """``ctidTraderAccountId`` is proto2-required, but the wire can still
    carry the event without it; python protobuf decodes the missing value as
    ``0`` - never a real account id - so it is treated like an own-account
    disconnect, not foreign."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountDisconnectEvent,
    )

    adapter, client, ProtoMessage = _lifecycle_event_adapter()

    adapter._on_message(
        client,
        _disconnect_event_without_account_id(
            ProtoMessage, ProtoOAAccountDisconnectEvent().payloadType
        ),
    )

    _assert_session_dropped_for_reconnect(adapter)


def test_on_message_account_disconnect_event_with_negative_account_id_drops_session() -> (
    None
):
    """A negative ``ctidTraderAccountId`` cannot be proven foreign, so the
    singular helper clamps it to ``0`` (unset) like the repeated-id helper:
    the event is treated as an own-account disconnect, not ignored."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountDisconnectEvent,
    )

    adapter, client, ProtoMessage = _lifecycle_event_adapter()

    adapter._on_message(
        client,
        _wire_payload(
            ProtoMessage,
            ProtoOAAccountDisconnectEvent(ctidTraderAccountId=-5),
        ),
    )

    _assert_session_dropped_for_reconnect(adapter)


def test_on_message_accounts_token_invalidated_event_with_zero_id_drops_session() -> None:
    """``ctidTraderAccountIds=[0]`` carries no real account id: like the
    singular helper's unset-``0``, it must not be treated as foreign."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountsTokenInvalidatedEvent,
    )

    adapter, client, ProtoMessage = _lifecycle_event_adapter()

    adapter._on_message(
        client,
        _wire_payload(
            ProtoMessage,
            ProtoOAAccountsTokenInvalidatedEvent(
                ctidTraderAccountIds=[0], reason="token revoked"
            ),
        ),
    )

    _assert_session_dropped_for_reconnect(adapter)


def test_on_message_accounts_token_invalidated_event_with_negative_id_drops_session() -> (
    None
):
    """``ctidTraderAccountIds=[-7]`` drops the non-positive entry like ``0``,
    leaving no foreign id: the event must still tear the session down."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountsTokenInvalidatedEvent,
    )

    adapter, client, ProtoMessage = _lifecycle_event_adapter()

    adapter._on_message(
        client,
        _wire_payload(
            ProtoMessage,
            ProtoOAAccountsTokenInvalidatedEvent(
                ctidTraderAccountIds=[-7], reason="token revoked"
            ),
        ),
    )

    _assert_session_dropped_for_reconnect(adapter)


def test_token_invalidation_during_own_refresh_keeps_session(tmp_path) -> None:
    """While this adapter's own token refresh is in flight, the invalidation
    event for the OLD token must not tear the session down: the refresh path
    re-authenticates on this same connection, and a teardown here would turn
    a recoverable submit into an unknown outcome."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountsTokenInvalidatedEvent,
    )

    adapter, client, ProtoMessage = _lifecycle_event_adapter()
    adapter.accounts_env_path = tmp_path / ".accounts.env"
    adapter.access_token = "old_access"
    adapter.refresh_token = "old_refresh"
    adapter._session_access_token = "old_access"

    refresh_started = asyncio.Event()
    finish_refresh = asyncio.Event()

    class _RefreshReq:
        def __init__(self) -> None:
            self.refreshToken = ""

    class _RefreshRes:
        accessToken = "new_access"
        refreshToken = "new_refresh"
        expiresIn = 2628000

    async def _fake_send(request, **_kwargs):
        assert isinstance(request, _RefreshReq)
        refresh_started.set()
        await finish_refresh.wait()
        return _RefreshRes()

    adapter._ProtoOARefreshTokenReq = _RefreshReq
    adapter._ProtoOARefreshTokenRes = _RefreshRes
    adapter._send_request = _fake_send

    async def _run() -> None:
        refresh_task = asyncio.create_task(adapter._refresh_access_token())
        await refresh_started.wait()
        adapter._on_message(
            client,
            _wire_payload(
                ProtoMessage,
                ProtoOAAccountsTokenInvalidatedEvent(
                    ctidTraderAccountIds=[46736452], reason="token refreshed"
                ),
            ),
        )
        assert adapter._client is client
        assert adapter._connected is True
        assert adapter._authenticated is True
        finish_refresh.set()
        assert await refresh_task is True
        assert adapter.access_token == "new_access"

    asyncio.run(_run())


def test_token_invalidation_after_refresh_reauth_and_resend_keeps_session(
    tmp_path,
) -> None:
    """Ordering: order fails auth -> refresh -> re-auth -> order resent ->
    the OLD token's invalidation event arrives late. The session that was
    re-authenticated after our own refresh must survive."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountsTokenInvalidatedEvent,
    )

    adapter, client, ProtoMessage = _lifecycle_event_adapter()
    adapter.accounts_env_path = tmp_path / ".accounts.env"
    adapter.access_token = "old_access"
    adapter.refresh_token = "old_refresh"
    adapter._session_access_token = "old_access"

    class _RefreshReq:
        def __init__(self) -> None:
            self.refreshToken = ""

    class _RefreshRes:
        accessToken = "new_access"
        refreshToken = "new_refresh"
        expiresIn = 2628000

    class _AccountAuthReq:
        def __init__(self) -> None:
            self.ctidTraderAccountId = 0
            self.accessToken = ""

    class _AccountAuthRes:
        pass

    order_request = object()
    sent: list[object] = []

    async def _fake_send(request, **_kwargs):
        sent.append(request)
        if isinstance(request, _RefreshReq):
            return _RefreshRes()
        if isinstance(request, _AccountAuthReq):
            return _AccountAuthRes()
        if sent.count(order_request) == 1:
            raise CTraderApiError("CH_ACCESS_TOKEN_INVALID", "expired")
        return "order_response"

    adapter._ProtoOARefreshTokenReq = _RefreshReq
    adapter._ProtoOARefreshTokenRes = _RefreshRes
    adapter._ProtoOAAccountAuthReq = _AccountAuthReq
    adapter._ProtoOAAccountAuthRes = _AccountAuthRes
    adapter._send_request = _fake_send

    async def _run() -> None:
        response = await adapter._send_request_with_refresh_retry(order_request)
        assert response == "order_response"
        assert adapter.access_token == "new_access"
        assert adapter._session_access_token == "new_access"
        adapter._on_message(
            client,
            _wire_payload(
                ProtoMessage,
                ProtoOAAccountsTokenInvalidatedEvent(
                    ctidTraderAccountIds=[46736452], reason="token refreshed"
                ),
            ),
        )
        assert adapter._client is client
        assert adapter._connected is True
        assert adapter._authenticated is True

    asyncio.run(_run())


def test_token_invalidation_between_refresh_and_reauth_keeps_session(
    tmp_path,
) -> None:
    """Ordering: order fails auth -> refresh completes -> the invalidation
    event for the OLD token arrives while the re-auth ``AccountAuthReq`` is
    still awaiting its response. The rotation+re-auth is still in flight, so
    the session must survive; tearing down here would orphan the pending
    re-auth and turn a recoverable submit into an unknown outcome."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountsTokenInvalidatedEvent,
    )

    adapter, client, ProtoMessage = _lifecycle_event_adapter()
    adapter.accounts_env_path = tmp_path / ".accounts.env"
    adapter.access_token = "old_access"
    adapter.refresh_token = "old_refresh"
    adapter._session_access_token = "old_access"

    order_request = object()
    sent: list[object] = []
    auth_gate = asyncio.Event()

    async def _fake_send(request, **_kwargs):
        sent.append(request)
        if request is order_request:
            if sent.count(order_request) == 1:
                raise CTraderApiError("CH_ACCESS_TOKEN_INVALID", "expired")
            return "order_response"
        if isinstance(request, _StubRefreshTokenReq):
            return _StubRefreshTokenRes()
        if isinstance(request, _StubAccountAuthReq):
            await auth_gate.wait()
            return _StubAccountAuthRes()
        raise AssertionError(f"unexpected request: {type(request).__name__}")

    adapter._ProtoOARefreshTokenReq = _StubRefreshTokenReq
    adapter._ProtoOARefreshTokenRes = _StubRefreshTokenRes
    adapter._ProtoOAAccountAuthReq = _StubAccountAuthReq
    adapter._ProtoOAAccountAuthRes = _StubAccountAuthRes
    adapter._send_request = _fake_send

    async def _run() -> object:
        task = asyncio.create_task(
            adapter._send_request_with_refresh_retry(order_request)
        )
        for _ in range(1000):
            if any(isinstance(r, _StubAccountAuthReq) for r in sent):
                break
            await asyncio.sleep(0)
        assert any(isinstance(r, _StubAccountAuthReq) for r in sent), (
            "re-auth request was never sent"
        )
        adapter._on_message(
            client,
            _wire_payload(
                ProtoMessage,
                ProtoOAAccountsTokenInvalidatedEvent(
                    ctidTraderAccountIds=[46736452], reason="token refreshed"
                ),
            ),
        )
        assert adapter._client is client
        assert adapter._connected is True
        assert adapter._authenticated is True
        auth_gate.set()
        return await task

    assert asyncio.run(_run()) == "order_response"


def test_token_invalidation_during_reauth_does_not_adopt_sibling_pair(
    tmp_path,
) -> None:
    """Between refresh completion and the AccountAuthRes the refresh lock is
    already released but ``_own_token_rotation_in_flight`` is still set. An
    invalidation event landing in that window must not adopt a sibling's
    persisted pair: mutating ``access_token`` mid-rotation would desync it
    from the token the in-flight AccountAuthReq carries."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountsTokenInvalidatedEvent,
    )

    adapter, client, ProtoMessage = _lifecycle_event_adapter()
    env_path = tmp_path / ".accounts.env"
    env_path.write_text(
        "CTRADER_ACCESS_TOKEN=old_access\nCTRADER_REFRESH_TOKEN=old_refresh\n",
        encoding="utf-8",
    )
    adapter.accounts_env_path = env_path
    adapter.access_token = "old_access"
    adapter.refresh_token = "old_refresh"
    adapter._session_access_token = "old_access"

    order_request = object()
    sent: list[object] = []
    auth_gate = asyncio.Event()

    async def _fake_send(request, **_kwargs):
        sent.append(request)
        if request is order_request:
            if sent.count(order_request) == 1:
                raise CTraderApiError("CH_ACCESS_TOKEN_INVALID", "expired")
            return "order_response"
        if isinstance(request, _StubRefreshTokenReq):
            return _StubRefreshTokenRes()
        if isinstance(request, _StubAccountAuthReq):
            # A sibling rotates and persists its pair while our re-auth is
            # still awaiting the response.
            env_path.write_text(
                "CTRADER_ACCESS_TOKEN=sibling_access\n"
                "CTRADER_REFRESH_TOKEN=sibling_refresh\n",
                encoding="utf-8",
            )
            await auth_gate.wait()
            return _StubAccountAuthRes()
        raise AssertionError(f"unexpected request: {type(request).__name__}")

    adapter._ProtoOARefreshTokenReq = _StubRefreshTokenReq
    adapter._ProtoOARefreshTokenRes = _StubRefreshTokenRes
    adapter._ProtoOAAccountAuthReq = _StubAccountAuthReq
    adapter._ProtoOAAccountAuthRes = _StubAccountAuthRes
    adapter._send_request = _fake_send

    async def _run() -> object:
        task = asyncio.create_task(
            adapter._send_request_with_refresh_retry(order_request)
        )
        for _ in range(1000):
            if any(isinstance(r, _StubAccountAuthReq) for r in sent):
                break
            await asyncio.sleep(0)
        assert any(isinstance(r, _StubAccountAuthReq) for r in sent), (
            "re-auth request was never sent"
        )
        adapter._on_message(
            client,
            _wire_payload(
                ProtoMessage,
                ProtoOAAccountsTokenInvalidatedEvent(
                    ctidTraderAccountIds=[46736452], reason="token refreshed"
                ),
            ),
        )
        # The in-flight rotation keeps its own credentials: no sibling
        # adoption, no teardown.
        assert adapter.access_token != "sibling_access"
        assert adapter._client is client
        assert adapter._connected is True
        auth_gate.set()
        return await task

    assert asyncio.run(_run()) == "order_response"
    assert adapter.access_token != "sibling_access"
    assert adapter._session_access_token == adapter.access_token
    assert adapter._session_access_token == "new_access"


def test_concurrent_rotations_keep_invalidation_skip_until_last_finishes(
    tmp_path,
) -> None:
    """Two requests can hit an auth error at once and run overlapping
    rotations. ``_own_token_rotation_in_flight`` is a depth counter: the
    first rotation's ``finally`` must not clear the second's marker, or an
    invalidation event during the surviving rotation would be treated as a
    fresh invalidation and tear down the live session."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountsTokenInvalidatedEvent,
    )

    adapter, client, ProtoMessage = _lifecycle_event_adapter()
    env_path = tmp_path / ".accounts.env"
    env_path.write_text(
        "CTRADER_ACCESS_TOKEN=old_access\nCTRADER_REFRESH_TOKEN=old_refresh\n",
        encoding="utf-8",
    )
    adapter.accounts_env_path = env_path
    adapter.access_token = "old_access"
    adapter.refresh_token = "old_refresh"
    adapter._session_access_token = "old_access"

    sent: list[object] = []
    gate_a = asyncio.Event()
    gate_b = asyncio.Event()
    auth_reqs = 0

    async def _fake_send(request, **_kwargs):
        nonlocal auth_reqs
        sent.append(request)
        if isinstance(request, _StubRefreshTokenReq):
            return _StubRefreshTokenRes()
        if isinstance(request, _StubAccountAuthReq):
            auth_reqs += 1
            if auth_reqs == 1:
                await gate_a.wait()
            else:
                await gate_b.wait()
            return _StubAccountAuthRes()
        raise AssertionError(f"unexpected request: {type(request).__name__}")

    adapter._ProtoOARefreshTokenReq = _StubRefreshTokenReq
    adapter._ProtoOARefreshTokenRes = _StubRefreshTokenRes
    adapter._ProtoOAAccountAuthReq = _StubAccountAuthReq
    adapter._ProtoOAAccountAuthRes = _StubAccountAuthRes
    adapter._send_request = _fake_send

    async def _wait_for_auth_reqs(count: int) -> None:
        for _ in range(1000):
            if auth_reqs >= count:
                return
            await asyncio.sleep(0)
        raise AssertionError(f"expected {count} re-auth requests, got {auth_reqs}")

    async def _run() -> None:
        task_a = asyncio.create_task(
            adapter._rotate_token_pair_and_reauthenticate(
                failed_access_token="old_access"
            )
        )
        await _wait_for_auth_reqs(1)
        task_b = asyncio.create_task(
            adapter._rotate_token_pair_and_reauthenticate(
                failed_access_token="old_access"
            )
        )
        await _wait_for_auth_reqs(2)
        assert adapter._own_token_rotation_in_flight == 2

        # Rotation A completes while B is still re-authenticating.
        gate_a.set()
        assert await task_a is True
        assert adapter._own_token_rotation_in_flight == 1

        # Neutralise the grace window so ONLY the in-flight marker can
        # protect the session from this event.
        adapter._token_pair_rotated_at = 0.0
        adapter._on_message(
            client,
            _wire_payload(
                ProtoMessage,
                ProtoOAAccountsTokenInvalidatedEvent(
                    ctidTraderAccountIds=[46736452], reason="token refreshed"
                ),
            ),
        )
        assert adapter._client is client
        assert adapter._connected is True

        gate_b.set()
        assert await task_b is True
        assert adapter._own_token_rotation_in_flight == 0

    asyncio.run(_run())


def test_stale_session_request_reauthenticates_without_spending_refresh(
    tmp_path,
) -> None:
    """Request path: the adapter holds a persisted pair the session never
    authenticated with (``access_token != _session_access_token``) - e.g. our
    own rotation's refresh succeeded but its re-auth failed, leaving the
    session up on the old token. The next request's auth error must NOT send
    a ``RefreshTokenReq``: the shared single-use refresh token would rotate
    the pair AGAIN and invalidate every sibling session. Re-authentication
    with the current pair is enough."""
    env_path = tmp_path / ".accounts.env"
    env_path.write_text(
        "CTRADER_ACCESS_TOKEN=cur_access\nCTRADER_REFRESH_TOKEN=cur_refresh\n",
        encoding="utf-8",
    )
    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="cur_access",
        refresh_token="cur_refresh",
        account_id="46736452",
        accounts_env_path=env_path,
    )
    adapter._session_access_token = "old_session_token"
    adapter._connected = True
    adapter._authenticated = True
    adapter._ProtoOARefreshTokenReq = _StubRefreshTokenReq
    adapter._ProtoOARefreshTokenRes = _StubRefreshTokenRes
    adapter._ProtoOAAccountAuthReq = _StubAccountAuthReq
    adapter._ProtoOAAccountAuthRes = _StubAccountAuthRes
    sent: list[object] = []
    calls = {"n": 0}

    class _Req:
        pass

    async def _send(request, **_kw):
        sent.append(request)
        if isinstance(request, _Req):
            calls["n"] += 1
            if calls["n"] == 1:
                raise CTraderApiError("ACCOUNT_NOT_AUTHORIZED", "not authorized")
            return "ok"
        if isinstance(request, _StubRefreshTokenReq):
            return _StubRefreshTokenRes()
        if isinstance(request, _StubAccountAuthReq):
            return _StubAccountAuthRes()
        raise AssertionError(type(request).__name__)

    adapter._send_request = _send
    assert (
        asyncio.run(
            adapter._send_request_with_refresh_retry(_Req(), timeout_seconds=1)
        )
        == "ok"
    )
    assert not any(isinstance(r, _StubRefreshTokenReq) for r in sent), sent
    assert adapter._session_access_token == "cur_access"


def test_rotation_reauth_notes_the_token_the_auth_request_carried(
    tmp_path,
) -> None:
    """If a sibling adopts a newer persisted pair while our re-auth request
    is in flight, ``_session_access_token`` must record the token the
    ``AccountAuthReq`` actually carried - not whatever ``access_token``
    happens to hold when the response lands. Recording the wrong token
    would make the session look dead (or alive) to the invalidation
    skip-reason for the wrong reason."""
    env_path = tmp_path / ".accounts.env"
    env_path.write_text(
        "CTRADER_ACCESS_TOKEN=file_access\nCTRADER_REFRESH_TOKEN=file_refresh\n",
        encoding="utf-8",
    )
    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="old_access",
        refresh_token="old_refresh",
        account_id="46736452",
        accounts_env_path=env_path,
    )
    adapter._session_access_token = "old_session_token"
    adapter._ProtoOARefreshTokenReq = _StubRefreshTokenReq
    adapter._ProtoOARefreshTokenRes = _StubRefreshTokenRes
    adapter._ProtoOAAccountAuthReq = _StubAccountAuthReq
    adapter._ProtoOAAccountAuthRes = _StubAccountAuthRes
    auth_reqs: list[_StubAccountAuthReq] = []

    async def _send(request, **_kw):
        if isinstance(request, _StubAccountAuthReq):
            auth_reqs.append(request)
            # A sibling rotation lands mid-flight: the pair changes under
            # the in-flight re-auth.
            adapter.access_token = "sibling_access"
            adapter.refresh_token = "sibling_refresh"
            return _StubAccountAuthRes()
        raise AssertionError(type(request).__name__)

    adapter._send_request = _send
    assert asyncio.run(adapter._rotate_token_pair_and_reauthenticate()) is True
    assert len(auth_reqs) == 1
    assert auth_reqs[0].accessToken == "file_access"
    assert adapter._session_access_token == "file_access"


def test_symbol_load_records_session_access_token_without_auth_res() -> None:
    """The ALREADY_LOGGED_IN path never confirms an ``AccountAuthRes``, so
    ``_load_symbols_into_cache`` is what records which access token the
    session runs on. Without the note, a later sibling rotation would leave
    ``_session_access_token`` empty and the invalidation skip-reason could
    not tell a dead session from a live one."""
    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="session_access",
        account_id="1",
    )

    class _SymbolsReq:
        pass

    class _SymbolsRes:
        symbol: list[object] = []

    adapter._ProtoOASymbolsListReq = _SymbolsReq
    adapter._ProtoOASymbolsListRes = _SymbolsRes

    async def _send(_request, **_kw):
        return _SymbolsRes()

    adapter._send_request_with_refresh_retry = _send

    asyncio.run(adapter._load_symbols_into_cache())

    assert adapter._authenticated is True
    assert adapter._session_access_token == "session_access"


def test_token_invalidation_for_current_token_without_recent_rotation_drops_session(
    tmp_path,
) -> None:
    """When the session token IS the current access token and no rotation
    just happened, the invalidation is real: the session must be dropped."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountsTokenInvalidatedEvent,
    )

    adapter, client, ProtoMessage = _lifecycle_event_adapter()
    adapter.accounts_env_path = tmp_path / ".accounts.env"
    adapter.access_token = "token"
    adapter._session_access_token = "token"
    adapter._token_pair_rotated_at = 0.0

    adapter._on_message(
        client,
        _wire_payload(
            ProtoMessage,
            ProtoOAAccountsTokenInvalidatedEvent(
                ctidTraderAccountIds=[46736452], reason="token revoked"
            ),
        ),
    )

    _assert_session_dropped_for_reconnect(adapter)


def test_token_invalidation_adopts_newer_persisted_pair_and_drops_session(
    tmp_path, caplog
) -> None:
    """A sibling adapter rotated the shared token pair; this adapter's
    invalidation event means cTrader terminated THIS account's session, so
    the dead session must be dropped even though the persisted pair was
    adopted. Keeping it would let the next request spend the shared
    single-use refresh token and rotate the pair again for every sibling."""
    import logging

    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountsTokenInvalidatedEvent,
    )

    env_path = tmp_path / ".accounts.env"
    env_path.write_text(
        "CTRADER_ACCESS_TOKEN=file_access\nCTRADER_REFRESH_TOKEN=file_refresh\n",
        encoding="utf-8",
    )
    adapter, client, ProtoMessage = _lifecycle_event_adapter()
    adapter.accounts_env_path = env_path
    adapter.access_token = "old_access"
    adapter.refresh_token = "old_refresh"
    adapter._session_access_token = "old_access"

    with caplog.at_level(logging.INFO, logger="live-runner"):
        adapter._on_message(
            client,
            _wire_payload(
                ProtoMessage,
                ProtoOAAccountsTokenInvalidatedEvent(
                    ctidTraderAccountIds=[46736452], reason="token refreshed"
                ),
            ),
        )

    # The persisted pair is adopted so the reconnect re-authenticates with
    # the fresh credentials, but the session itself is dead and dropped.
    assert adapter.access_token == "file_access"
    assert adapter.refresh_token == "file_refresh"
    _assert_session_dropped_for_reconnect(adapter)


def test_token_invalidation_adopted_pair_reauths_without_refresh(
    tmp_path, monkeypatch
) -> None:
    """Sibling rotation end-to-end: invalidation event -> adopt persisted
    pair + teardown -> next connect re-authenticates with the ADOPTED access
    token and never sends a ``RefreshTokenReq`` (the shared refresh token
    may already be consumed; spending it would rotate the pair again and
    invalidate every sibling)."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountsTokenInvalidatedEvent,
    )

    env_path = tmp_path / ".accounts.env"
    env_path.write_text(
        "CTRADER_ACCESS_TOKEN=file_access\nCTRADER_REFRESH_TOKEN=file_refresh\n",
        encoding="utf-8",
    )
    adapter, client, ProtoMessage = _lifecycle_event_adapter()
    adapter.accounts_env_path = env_path
    adapter.access_token = "old_access"
    adapter.refresh_token = "old_refresh"
    adapter._session_access_token = "old_access"

    adapter._on_message(
        client,
        _wire_payload(
            ProtoMessage,
            ProtoOAAccountsTokenInvalidatedEvent(
                ctidTraderAccountIds=[46736452], reason="token refreshed"
            ),
        ),
    )
    _assert_session_dropped_for_reconnect(adapter)
    assert adapter.access_token == "file_access"

    sent: list[object] = []

    class _AppAuthReq:
        pass

    class _AppAuthRes:
        pass

    class _SymbolsReq:
        pass

    class _SymbolsRes:
        symbol: list[object] = []

    async def _fake_send(request, **_kwargs):
        sent.append(request)
        if isinstance(request, _AppAuthReq):
            return _AppAuthRes()
        if isinstance(request, _StubAccountAuthReq):
            return _StubAccountAuthRes()
        if isinstance(request, _SymbolsReq):
            return _SymbolsRes()
        raise AssertionError(
            f"unexpected request reached the broker: {type(request).__name__}"
        )

    adapter._ProtoOAApplicationAuthReq = _AppAuthReq
    adapter._ProtoOAApplicationAuthRes = _AppAuthRes
    adapter._ProtoOAAccountAuthReq = _StubAccountAuthReq
    adapter._ProtoOAAccountAuthRes = _StubAccountAuthRes
    adapter._ProtoOARefreshTokenReq = _StubRefreshTokenReq
    adapter._ProtoOARefreshTokenRes = _StubRefreshTokenRes
    adapter._ProtoOASymbolsListReq = _SymbolsReq
    adapter._ProtoOASymbolsListRes = _SymbolsRes
    adapter._send_request = _fake_send

    new_client = SimpleNamespace(running=False)

    def _start_service() -> None:
        new_client.running = True
        adapter._on_connected(new_client)

    new_client.startService = _start_service

    async def _reconcile(*, max_signals: int = 200) -> int:
        return 0

    monkeypatch.setattr(adapter, "_load_openapi_types", lambda: None)
    monkeypatch.setattr(adapter, "_create_client", lambda: new_client)
    monkeypatch.setattr(adapter, "reconcile_executions", _reconcile)

    asyncio.run(adapter.connect())

    account_auth_reqs = [r for r in sent if isinstance(r, _StubAccountAuthReq)]
    assert len(account_auth_reqs) == 1
    assert account_auth_reqs[0].accessToken == "file_access"
    assert not any(isinstance(r, _StubRefreshTokenReq) for r in sent)
    assert adapter._session_access_token == "file_access"


def test_every_session_death_path_clears_rotation_state() -> None:
    """``_teardown_client``, ``_on_disconnected`` and ``disconnect()`` must
    all drop ``_session_access_token`` and ``_own_token_rotation_in_flight``:
    a stale value left behind would let the invalidation skip-reason treat a
    genuine event as our own rotation echo and never tear the dead session
    down."""

    async def _run() -> None:
        for death in ("teardown", "transport", "disconnect"):
            adapter = CTraderLiveAdapter(
                app_id="app",
                app_secret="secret",
                access_token="token",
                account_id="1",
            )
            adapter._loop = asyncio.get_running_loop()
            adapter._client = object()
            adapter._connected = True
            adapter._authenticated = True
            adapter._session_access_token = "session_token"
            adapter._own_token_rotation_in_flight = 1

            if death == "teardown":
                adapter._teardown_client()
            elif death == "transport":
                adapter._on_disconnected(adapter._client, "lost")
            else:
                await adapter.disconnect()

            assert adapter._session_access_token == "", death
            assert adapter._own_token_rotation_in_flight == 0, death

    asyncio.run(_run())


def test_token_invalidation_self_heals_latched_flag_on_dead_session() -> None:
    """``_own_token_rotation_in_flight`` and ``_session_access_token`` only
    mean something while a session is connected. If a session-death path
    ever leaves them behind, the invalidation handler must clear both (via
    ``_self_heal_rotation_marker_on_dead_session``) instead of letting a
    latched counter - or a stale session token matching the grace branch -
    suppress every later invalidation event forever. The skip-reason check
    itself stays pure: it reports the latched counter rather than clearing
    it."""
    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    adapter._connected = True
    adapter._own_token_rotation_in_flight = 1
    assert adapter._token_invalidation_skip_reason() is not None

    adapter._connected = False
    adapter._own_token_rotation_in_flight = 1
    adapter._session_access_token = "token"
    adapter._self_heal_rotation_marker_on_dead_session()
    assert adapter._own_token_rotation_in_flight == 0
    assert adapter._session_access_token == ""
    assert adapter._token_invalidation_skip_reason() is None


def test_negative_rotation_counter_does_not_count_as_in_flight() -> None:
    """``_own_token_rotation_in_flight`` is a depth counter clamped at 0 by
    the rotation ``finally``, but the predicate must not rely on that clamp
    alone: ``bool(-1)`` is True, so a negative count would suppress every
    later invalidation event forever. ``> 0`` keeps a corrupted counter on
    the safe side (treated as no rotation in flight)."""
    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    adapter._connected = True
    adapter._own_token_rotation_in_flight = -1
    assert adapter._token_rotation_in_flight() is False
    assert adapter._token_invalidation_skip_reason() is None


def test_token_invalidation_self_heals_stale_session_token_on_dead_session() -> None:
    """A death path that clears the counter but leaves ``_session_access_token``
    would still let the grace branch skip a genuine invalidation: the stale
    token equals ``access_token`` and a recent ``_token_pair_rotated_at``
    makes the event look like our own rotation echo. The self-heal drops the
    stale token too, so the dead session is torn down."""
    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    adapter._connected = False
    adapter._session_access_token = "token"
    adapter._token_pair_rotated_at = time.monotonic()
    assert adapter._token_invalidation_skip_reason() is not None

    adapter._self_heal_rotation_marker_on_dead_session()
    assert adapter._session_access_token == ""
    assert adapter._token_invalidation_skip_reason() is None


def test_token_invalidation_self_heals_latched_flag_during_handling() -> None:
    """End-to-end: a latched ``_own_token_rotation_in_flight`` on a dead
    session must not let the invalidation handler skip a genuine event.
    The handler self-heals the marker before the skip check, so the dead
    session is still torn down."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountsTokenInvalidatedEvent,
    )

    adapter, client, ProtoMessage = _lifecycle_event_adapter()
    adapter._connected = False
    adapter._own_token_rotation_in_flight = 1
    adapter._session_access_token = adapter.access_token

    adapter._on_message(
        client,
        _wire_payload(
            ProtoMessage,
            ProtoOAAccountsTokenInvalidatedEvent(
                ctidTraderAccountIds=[46736452], reason="token revoked"
            ),
        ),
    )

    _assert_session_dropped_for_reconnect(adapter)
    assert adapter._own_token_rotation_in_flight == 0
    assert adapter._session_access_token == ""


def test_token_invalidation_own_rotation_grace_has_a_sane_floor() -> None:
    """The grace window must stay larger than cTrader's invalidation-event
    delivery latency: a late echo for the OLD token arriving after our
    re-auth must not tear down the re-authenticated session. cTrader
    publishes no bound, so pin a conservative floor well above observed
    delivery."""
    from live_runner import ctrader_adapter as module

    assert module._TOKEN_INVALIDATION_OWN_ROTATION_GRACE_SECONDS >= 30.0
    # ...but bounded: an event for a genuinely revoked token must not be
    # suppressed indefinitely by a stale ``_token_pair_rotated_at``.
    assert module._TOKEN_INVALIDATION_OWN_ROTATION_GRACE_SECONDS <= 120.0


def test_refresh_adopts_persisted_pair_without_spending_refresh_token(tmp_path) -> None:
    """Before spending a refresh token, the adapter re-reads the accounts env
    file: a pair a sibling already rotated is adopted, and no
    ``RefreshTokenReq`` is sent (the persisted refresh token may already have
    been consumed by the sibling's own rotation)."""
    env_path = tmp_path / ".accounts.env"
    env_path.write_text(
        "CTRADER_ACCESS_TOKEN=file_access\nCTRADER_REFRESH_TOKEN=file_refresh\n",
        encoding="utf-8",
    )
    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="old_access",
        refresh_token="old_refresh",
        account_id="46736452",
        accounts_env_path=env_path,
    )

    class _RefreshReq:
        def __init__(self) -> None:
            self.refreshToken = ""

    class _RefreshRes:
        accessToken = "unused"
        refreshToken = "unused"
        expiresIn = 1

    async def _unexpected_send(*_args, **_kwargs):
        raise AssertionError(
            "refresh request sent although a newer pair was already persisted"
        )

    adapter._ProtoOARefreshTokenReq = _RefreshReq
    adapter._ProtoOARefreshTokenRes = _RefreshRes
    adapter._send_request = _unexpected_send

    assert asyncio.run(adapter._refresh_access_token()) is True
    assert adapter.access_token == "file_access"
    assert adapter.refresh_token == "file_refresh"


def test_concurrent_adapter_refreshes_share_one_refresh_request(tmp_path) -> None:
    """Two adapters sharing one token pair must never spend the same
    single-use refresh token concurrently: the shared per-file lock
    serializes them, and the second adopts the pair the first persisted."""
    env_path = tmp_path / ".accounts.env"
    env_path.write_text(
        "CTRADER_ACCESS_TOKEN=old_access\nCTRADER_REFRESH_TOKEN=old_refresh\n",
        encoding="utf-8",
    )

    class _RefreshReq:
        def __init__(self) -> None:
            self.refreshToken = ""

    class _RefreshRes:
        accessToken = "new_access"
        refreshToken = "new_refresh"
        expiresIn = 2628000

    refresh_sends: list[str] = []

    def _make_adapter(account_id: int) -> CTraderLiveAdapter:
        adapter = CTraderLiveAdapter(
            app_id="app",
            app_secret="secret",
            access_token="old_access",
            refresh_token="old_refresh",
            account_id=str(account_id),
            accounts_env_path=env_path,
        )
        adapter._ProtoOARefreshTokenReq = _RefreshReq
        adapter._ProtoOARefreshTokenRes = _RefreshRes
        return adapter

    adapter_a = _make_adapter(11111111)
    adapter_b = _make_adapter(22222222)

    a_refresh_started = asyncio.Event()
    b_refresh_started = asyncio.Event()

    original_b_refresh = adapter_b._refresh_access_token

    async def _b_refresh_started_wrapper(*args, **kwargs):
        b_refresh_started.set()
        return await original_b_refresh(*args, **kwargs)

    adapter_b._refresh_access_token = _b_refresh_started_wrapper

    async def _send_a(request, **_kwargs):
        assert isinstance(request, _RefreshReq)
        refresh_sends.append(request.refreshToken)
        a_refresh_started.set()
        # Hold the shared refresh lock until adapter B has entered its own
        # ``_refresh_access_token`` and is contending for it - otherwise B
        # could finish after A and merely adopt the persisted pair without
        # ever exercising the lock.
        await b_refresh_started.wait()
        return _RefreshRes()

    async def _send_b(*_args, **_kwargs):
        raise AssertionError("second adapter must not send a refresh request")

    adapter_a._send_request = _send_a
    adapter_b._send_request = _send_b

    async def _run() -> list[bool]:
        task_a = asyncio.create_task(adapter_a._refresh_access_token())
        await a_refresh_started.wait()
        task_b = asyncio.create_task(adapter_b._refresh_access_token())
        return list(await asyncio.gather(task_a, task_b))

    assert asyncio.run(_run()) == [True, True]
    assert refresh_sends == ["old_refresh"]
    for adapter in (adapter_a, adapter_b):
        assert adapter.access_token == "new_access"
        assert adapter.refresh_token == "new_refresh"
    contents = env_path.read_text(encoding="utf-8")
    assert "CTRADER_ACCESS_TOKEN=new_access" in contents
    assert "CTRADER_REFRESH_TOKEN=new_refresh" in contents


def test_teardown_wakes_execution_listener() -> None:
    """A torn-down session must wake ``listen_executions`` immediately so it
    reconnects and reconciles, not sleep out the 30 s queue timeout."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountDisconnectEvent,
    )

    adapter, client, ProtoMessage = _lifecycle_event_adapter()

    adapter._on_message(
        client,
        _wire_payload(
            ProtoMessage,
            ProtoOAAccountDisconnectEvent(ctidTraderAccountId=46736452),
        ),
    )

    assert adapter._execution_queue.get_nowait() is _EXECUTION_RECONCILE_WAKE


def test_teardown_errbacks_in_flight_request_deferreds() -> None:
    """Upstream clears pending response Deferreds without errbacking them on
    disconnect; teardown must fail them promptly with a connection-lost error
    instead of letting each caller wait out its own response timeout."""
    from live_runner.ctrader_adapter import CTraderConnectionLostError

    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )

    class _Deferred:
        def __init__(self) -> None:
            self.errbacks: list[BaseException] = []

        def errback(self, exc: BaseException) -> None:
            self.errbacks.append(exc)

    deferred = _Deferred()
    client = SimpleNamespace(_responseDeferreds={"msg-1": deferred})
    adapter._client = client

    adapter._teardown_client()

    assert len(deferred.errbacks) == 1
    assert isinstance(deferred.errbacks[0], CTraderConnectionLostError)


def test_listener_reconnect_delay_after_teardown_is_bounded() -> None:
    """``listen_executions`` reconnects immediately after a teardown-wake;
    without a minimum interval a broker that keeps dropping the session
    right after auth would produce an unbounded reconnect loop. The delay
    helper caps it and expires once the interval has passed."""
    from live_runner import ctrader_adapter as module

    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )

    assert adapter._listener_reconnect_delay_seconds() == 0.0

    adapter._teardown_client()
    delay = adapter._listener_reconnect_delay_seconds()
    assert 0.0 < delay <= module._LISTENER_RECONNECT_MIN_INTERVAL_SECONDS

    adapter._last_session_teardown_at = (
        time.monotonic() - module._LISTENER_RECONNECT_MIN_INTERVAL_SECONDS - 1.0
    )
    assert adapter._listener_reconnect_delay_seconds() == 0.0


def test_on_disconnected_sets_listener_reconnect_floor() -> None:
    """A plain transport loss (``_on_disconnected``, not a session
    teardown) must also record the teardown time, or the listener's
    minimum reconnect interval would not apply after transport drops and
    a broker that keeps dropping right after auth could spin
    connect/auth/disconnect unbounded."""
    from live_runner import ctrader_adapter as module

    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    client = object()
    adapter._client = client
    adapter._connected = True

    adapter._on_disconnected(client, "connection lost")

    delay = adapter._listener_reconnect_delay_seconds()
    assert 0.0 < delay <= module._LISTENER_RECONNECT_MIN_INTERVAL_SECONDS


def test_listener_sleeps_reconnect_floor_before_connecting(monkeypatch) -> None:
    """``listen_executions`` must actually SLEEP the remaining reconnect
    floor before calling ``connect()`` - the delay helper being correct is
    not enough if the loop never awaits it. A broker that keeps dropping
    the session right after auth would otherwise spin
    connect/auth/disconnect with no floor."""
    from live_runner import ctrader_adapter as module

    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    adapter._teardown_client()
    expected_delay = adapter._listener_reconnect_delay_seconds()
    assert expected_delay > 0.0

    events: list[tuple[str, float]] = []
    real_sleep = asyncio.sleep

    async def _fake_sleep(delay, *args, **kwargs):
        events.append(("sleep", delay))
        await real_sleep(0)

    async def _fake_connect():
        events.append(("connect", 0.0))
        # Terminal auth failure makes the listener return cleanly after
        # the first reconnect attempt.
        raise CTraderAuthTerminalError("terminal for test")

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    monkeypatch.setattr(adapter, "connect", _fake_connect)

    asyncio.run(adapter.listen_executions())

    assert [name for name, _ in events] == ["sleep", "connect"]
    slept = events[0][1]
    assert slept == pytest.approx(expected_delay, abs=0.5)
    assert 0.0 < slept <= module._LISTENER_RECONNECT_MIN_INTERVAL_SECONDS


def test_on_disconnected_errbacks_in_flight_request_deferreds() -> None:
    """A plain transport loss (``_on_disconnected``, not a session teardown)
    must fail in-flight requests promptly with a connection-lost error.
    Upstream ``Client._disconnected`` clears ``_responseDeferreds`` BEFORE
    invoking our callback, so the adapter tracks pending deferreds itself -
    otherwise each caller would wait out its own response timeout."""
    from live_runner.ctrader_adapter import CTraderConnectionLostError

    async def _run() -> BaseException:
        adapter = CTraderLiveAdapter(
            app_id="app", app_secret="secret", access_token="token", account_id="1"
        )
        adapter._loop = asyncio.get_running_loop()

        class _Deferred:
            def __init__(self, loop) -> None:
                self._future = loop.create_future()
                self.errbacks: list[BaseException] = []

            def asFuture(self, _loop):
                return self._future

            def errback(self, exc: BaseException) -> None:
                self.errbacks.append(exc)
                if not self._future.done():
                    self._future.set_exception(exc)

        deferred = _Deferred(adapter._loop)

        class _Client:
            _responseDeferreds: dict = {}

            def send(self, _request, **_kwargs):
                return deferred

        client = _Client()
        adapter._client = client
        adapter._connected = True

        send_task = asyncio.create_task(
            adapter._send_request(object(), timeout_seconds=15)
        )
        for _ in range(1000):
            if adapter._in_flight_request_deferreds:
                break
            await asyncio.sleep(0)
        assert deferred in adapter._in_flight_request_deferreds

        adapter._on_disconnected(client, "connection lost")

        assert len(deferred.errbacks) == 1
        assert isinstance(deferred.errbacks[0], CTraderConnectionLostError)
        with pytest.raises(CTraderConnectionLostError):
            await send_task
        return deferred.errbacks[0]

    asyncio.run(_run())


def test_fail_in_flight_requests_tolerates_errback_failures(caplog) -> None:
    """A deferred whose ``errback`` raises must not stop the remaining
    in-flight requests from being failed; the failure is counted and
    warned so the awaiters' own timeout is not a silent surprise."""
    import logging

    from live_runner.ctrader_adapter import CTraderConnectionLostError

    async def _run() -> None:
        adapter = CTraderLiveAdapter(
            app_id="app", app_secret="secret", access_token="token", account_id="1"
        )
        adapter._loop = asyncio.get_running_loop()

        class _Deferred:
            called = False

            def __init__(self, *, fail: bool = False) -> None:
                self._fail = fail
                self.errbacks: list[BaseException] = []

            def errback(self, exc: BaseException) -> None:
                if self._fail:
                    raise RuntimeError("errback boom")
                self.errbacks.append(exc)

        bad = _Deferred(fail=True)
        good = _Deferred()
        adapter._in_flight_request_deferreds.update({bad, good})

        with caplog.at_level(logging.WARNING, logger="trading.live-runner"):
            adapter._fail_in_flight_requests()

        assert len(good.errbacks) == 1
        assert isinstance(good.errbacks[0], CTraderConnectionLostError)
        assert adapter._in_flight_request_deferreds == set()
        assert any(
            "Could not errback 1 in-flight" in record.getMessage()
            for record in caplog.records
        )

    asyncio.run(_run())


def test_fail_in_flight_requests_tolerates_unexpected_response_deferreds(
    caplog,
) -> None:
    """A ctrader-open-api bump that reshapes ``_responseDeferreds`` (here a
    non-iterable) must not abort teardown: adapter-tracked deferreds are
    still errbacked and the enumeration miss is warned, not silent."""
    import logging

    from live_runner.ctrader_adapter import CTraderConnectionLostError

    async def _run() -> None:
        adapter = CTraderLiveAdapter(
            app_id="app", app_secret="secret", access_token="token", account_id="1"
        )
        adapter._loop = asyncio.get_running_loop()

        class _Deferred:
            called = False
            errbacks: list[BaseException] = []

            def errback(self, exc: BaseException) -> None:
                self.errbacks.append(exc)

        deferred = _Deferred()
        adapter._in_flight_request_deferreds.add(deferred)

        class _Client:
            # Not a mapping and not iterable: enumerating it raises.
            _responseDeferreds = 42

        with caplog.at_level(logging.WARNING, logger="trading.live-runner"):
            adapter._fail_in_flight_requests(client=_Client())

        assert len(deferred.errbacks) == 1
        assert isinstance(deferred.errbacks[0], CTraderConnectionLostError)
        assert any(
            "Could not enumerate in-flight" in record.getMessage()
            for record in caplog.records
        )

    asyncio.run(_run())


def test_send_request_fails_fast_when_teardown_lands_during_send() -> None:
    """If ``_fail_in_flight_requests`` runs inside ``client.send`` (a teardown
    or transport loss landing in the send→track window), the new deferred is
    invisible to that pass; ``_send_request`` must fail it promptly rather
    than let the caller wait out its response timeout."""
    from live_runner.ctrader_adapter import CTraderConnectionLostError

    async def _run() -> None:
        adapter = CTraderLiveAdapter(
            app_id="app", app_secret="secret", access_token="token", account_id="1"
        )
        adapter._loop = asyncio.get_running_loop()

        class _Deferred:
            called = False

            def __init__(self) -> None:
                self.errbacks: list[BaseException] = []

            def asFuture(self, _loop):
                raise AssertionError("deferred must be failed before await")

            def errback(self, exc: BaseException) -> None:
                self.called = True
                self.errbacks.append(exc)

        deferred = _Deferred()

        class _Client:
            _responseDeferreds: dict = {}

            def send(self, _request, **_kwargs):
                # Simulate teardown failing the previous batch while this
                # send is in flight.
                adapter._fail_in_flight_requests()
                return deferred

        adapter._client = _Client()

        with pytest.raises(CTraderConnectionLostError):
            await adapter._send_request(object(), timeout_seconds=15)

        assert deferred.called
        assert isinstance(deferred.errbacks[0], CTraderConnectionLostError)
        assert adapter._in_flight_request_deferreds == set()

    asyncio.run(_run())


def test_fail_in_flight_requests_warns_when_client_lacks_response_deferreds(
    caplog,
) -> None:
    """A ctrader-open-api bump that removes ``_responseDeferreds`` entirely
    must still errback adapter-tracked deferreds AND log a warning - the
    missed client-side enumeration cannot be silent."""
    import logging

    from live_runner.ctrader_adapter import CTraderConnectionLostError

    async def _run() -> None:
        adapter = CTraderLiveAdapter(
            app_id="app", app_secret="secret", access_token="token", account_id="1"
        )
        adapter._loop = asyncio.get_running_loop()

        class _Deferred:
            called = False
            errbacks: list[BaseException] = []

            def errback(self, exc: BaseException) -> None:
                self.called = True
                self.errbacks.append(exc)

        deferred = _Deferred()
        adapter._in_flight_request_deferreds.add(deferred)

        class _Client:
            pass  # no _responseDeferreds attribute at all

        with caplog.at_level(logging.WARNING, logger="trading.live-runner"):
            adapter._fail_in_flight_requests(client=_Client())

        assert deferred.called
        assert isinstance(deferred.errbacks[0], CTraderConnectionLostError)
        assert any(
            "exposes no _responseDeferreds" in record.getMessage()
            for record in caplog.records
        )

    asyncio.run(_run())


def test_on_disconnected_flags_reconciliation_and_wakes_listener() -> None:
    """A plain transport loss can hide missed executions exactly like a
    session teardown: the listener must be woken and broker reconciliation
    flagged now, not after its 30 s queue timeout."""
    from live_runner.ctrader_adapter import _EXECUTION_RECONCILE_WAKE

    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    adapter._connected = True
    adapter._authenticated = True
    client = object()
    adapter._client = client
    adapter._reconciliation_required = False

    adapter._on_disconnected(client, "connection lost")

    assert adapter._reconciliation_required is True
    assert adapter._execution_queue.get_nowait() is _EXECUTION_RECONCILE_WAKE


def test_disconnect_with_pending_execution_work_flags_reconciliation() -> None:
    """``disconnect()`` swaps in a fresh execution queue and clears the
    unresolved-event store; any work that was pending must not be lost
    silently - broker reconciliation is flagged for the next listener run."""

    async def _run() -> None:
        adapter = CTraderLiveAdapter(
            app_id="app", app_secret="secret", access_token="token", account_id="1"
        )
        adapter._execution_queue.put_nowait(object())
        adapter._reconciliation_required = False

        await adapter.disconnect()

        assert adapter._reconciliation_required is True
        assert adapter._reconciliation_retry_at == 0.0

        idle = CTraderLiveAdapter(
            app_id="app", app_secret="secret", access_token="token", account_id="1"
        )
        idle._reconciliation_required = False
        await idle.disconnect()
        assert idle._reconciliation_required is False

    asyncio.run(_run())


def test_disconnect_errbacks_in_flight_request_deferreds() -> None:
    """``disconnect()`` must fail pending request deferreds with
    ``CTraderConnectionLostError``: ``_on_disconnected`` cannot cover this
    path because ``self._client`` is already None when it would run, so
    without the explicit errback each caller would wait out its own
    response timeout."""
    from live_runner.ctrader_adapter import CTraderConnectionLostError

    async def _run() -> None:
        adapter = CTraderLiveAdapter(
            app_id="app", app_secret="secret", access_token="token", account_id="1"
        )

        class _Deferred:
            def __init__(self) -> None:
                self.errbacks: list[BaseException] = []
                self.called = False

            def errback(self, exc: BaseException) -> None:
                self.called = True
                self.errbacks.append(exc)

        deferred = _Deferred()
        client = SimpleNamespace(
            _responseDeferreds={"msg-1": deferred}, running=False
        )
        adapter._client = client

        await adapter.disconnect()

        assert len(deferred.errbacks) == 1
        assert isinstance(deferred.errbacks[0], CTraderConnectionLostError)

    asyncio.run(_run())


def test_fail_in_flight_requests_skips_already_called_deferreds() -> None:
    """A deferred that already resolved must not be errbacked: Twisted's
    ``errback`` on a called Deferred raises ``AlreadyCalledError``. The
    ``called`` check is what keeps teardown from churning through
    resolved requests."""
    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )

    class _Deferred:
        def __init__(self, called: bool) -> None:
            self.called = called
            self.errbacks: list[BaseException] = []

        def errback(self, exc: BaseException) -> None:
            self.errbacks.append(exc)

    resolved = _Deferred(called=True)
    pending = _Deferred(called=False)
    client = SimpleNamespace(
        _responseDeferreds={"msg-1": resolved, "msg-2": pending}
    )

    adapter._fail_in_flight_requests(client)

    assert resolved.errbacks == []
    assert len(pending.errbacks) == 1


def test_send_request_untracks_deferred_after_await_settles() -> None:
    """``_in_flight_request_deferreds`` must not retain a deferred after its
    await settles: a slow leak of resolved deferreds would grow the set
    until the next teardown and make ``_fail_in_flight_requests`` errback
    requests that already completed."""
    async def _run():
        adapter = CTraderLiveAdapter(
            app_id="app",
            app_secret="secret",
            access_token="token",
            account_id="1",
        )
        adapter._loop = asyncio.get_running_loop()
        deferreds: list[object] = []

        class _Deferred:
            def asFuture(self, loop):
                future = loop.create_future()
                future.set_exception(RuntimeError("send failed"))
                return future

        class _Client:
            def send(self, _request, **_kwargs):
                deferred = _Deferred()
                deferreds.append(deferred)
                return deferred

        adapter._client = _Client()
        with pytest.raises(RuntimeError, match="send failed"):
            await adapter._send_request(object(), timeout_seconds=15)
        assert deferreds
        assert adapter._in_flight_request_deferreds == set()

    asyncio.run(_run())


def test_submit_awaiting_when_disconnect_event_arrives_ends_unknown(
    tmp_path, monkeypatch
) -> None:
    """A submit whose order request is awaiting a broker response when the
    account session is torn down must end UNKNOWN: the request may already
    have reached the broker, so the failure is neither provably
    not-submitted nor a broker refusal."""
    import uuid
    from datetime import datetime, timezone

    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountDisconnectEvent,
        ProtoOANewOrderReq,
    )
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAOrderType,
        ProtoOATimeInForce,
        ProtoOATradeSide,
    )

    from live_runner import ctrader_adapter as module
    from live_runner.base_adapter import BrokerOrderRejectedError, is_order_not_submitted
    from live_runner.ctrader_adapter import CTraderConnectionLostError
    from shared.models import LiveSignal

    adapter, _object_client, ProtoMessage = _lifecycle_event_adapter()
    adapter.accounts_env_path = tmp_path / ".accounts.env"
    adapter._symbol_name_to_id = {"EURUSD": 1}
    adapter._ProtoOANewOrderReq = ProtoOANewOrderReq
    adapter._ProtoOAOrderType = ProtoOAOrderType
    adapter._ProtoOATradeSide = ProtoOATradeSide
    adapter._ProtoOATimeInForce = ProtoOATimeInForce

    class _Deferred:
        def __init__(self, loop) -> None:
            self._future = loop.create_future()

        def asFuture(self, _loop):
            return self._future

        def errback(self, exc: BaseException) -> None:
            if not self._future.done():
                self._future.set_exception(exc)

    class _Client:
        def __init__(self, loop) -> None:
            self._loop = loop
            self._responseDeferreds: dict[str, _Deferred] = {}
            self.sent: list[object] = []

        def send(self, request, **kwargs):
            deferred = _Deferred(self._loop)
            self._responseDeferreds[kwargs.get("clientMsgId")] = deferred
            self.sent.append(request)
            return deferred

    monkeypatch.setattr(module, "get_live_signal_broker_order_id", lambda _sid: "")
    monkeypatch.setattr(module, "get_live_signal_timestamp", lambda _sid: None)
    monkeypatch.setattr(
        module, "save_live_signal", lambda signal: (str(signal.id), True)
    )

    signal = LiveSignal(
        id=uuid.uuid4(),
        deployment_id="dep-1",
        symbol="EURUSD",
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime(2026, 11, 26, tzinfo=timezone.utc),
        metadata={"stop_loss": 1.05, "take_profit": 1.2},
    )

    async def _run() -> BaseException:
        adapter._loop = asyncio.get_running_loop()
        client = _Client(adapter._loop)
        adapter._client = client
        submit_task = asyncio.create_task(adapter.submit_order(signal, qty=1.0))
        for _ in range(1000):
            if client.sent:
                break
            await asyncio.sleep(0.01)
        assert client.sent, "order request was never sent"
        adapter._on_message(
            client,
            _wire_payload(
                ProtoMessage,
                ProtoOAAccountDisconnectEvent(ctidTraderAccountId=46736452),
            ),
        )
        with pytest.raises(Exception) as excinfo:
            await submit_task
        return excinfo.value

    exc = asyncio.run(_run())

    assert isinstance(exc, CTraderConnectionLostError)
    assert not is_order_not_submitted(exc)
    assert not isinstance(exc, BrokerOrderRejectedError)


def test_send_request_stamps_client_msg_id_and_failed_await() -> None:
    """The clientMsgId on the wire is account-scoped, process-unique and
    names the request type, and a failed await is stamped so the NO RESPONSE
    log can identify what was lost."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOANewOrderReq

    async def _run():
        adapter = CTraderLiveAdapter(
            app_id="app",
            app_secret="secret",
            access_token="token",
            account_id="1",
        )
        adapter._loop = asyncio.get_running_loop()
        sent = {}

        class _Deferred:
            def asFuture(self, _loop):
                future = _loop.create_future()
                future.set_exception(Exception(15, "Deferred"))
                return future

        class _Client:
            def send(self, _request, **kwargs):
                sent.update(kwargs)
                return _Deferred()

        adapter._client = _Client()
        try:
            await adapter._send_request(ProtoOANewOrderReq(), timeout_seconds=15)
        except Exception as exc:
            return adapter, sent, exc
        raise AssertionError("expected the deferred failure to propagate")

    _adapter, sent, exc = asyncio.run(_run())

    # ``<ctidTraderAccountId>-<per-adapter token>-<PayloadType>-<seq>``
    client_msg_id_parts = sent["clientMsgId"].split("-")
    assert client_msg_id_parts[0] == "1"
    assert client_msg_id_parts[1]
    assert client_msg_id_parts[2] == "ProtoOANewOrderReq"
    assert client_msg_id_parts[3] == "1"
    assert sent["responseTimeoutInSeconds"] == 15
    assert exc.ctrader_request_payload_type == "ProtoOANewOrderReq"
    assert exc.ctrader_client_msg_id == sent["clientMsgId"]


def test_client_msg_ids_are_unique_across_adapters() -> None:
    """Two adapters must never mint the same ``clientMsgId`` for the same
    request sequence - upstream ``Client._received`` resolves pending
    Deferreds by clientMsgId alone, so a collision would let one account's
    response satisfy the other's identical pending request."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOANewOrderReq

    class _SendFailed(Exception):
        pass

    async def _run():
        ids: list[str] = []

        class _Deferred:
            def asFuture(self, _loop):
                future = _loop.create_future()
                future.set_exception(_SendFailed("send failed"))
                return future

        class _Client:
            def send(self, _request, **kwargs):
                ids.append(kwargs["clientMsgId"])
                return _Deferred()

        for _ in range(2):
            adapter = CTraderLiveAdapter(
                app_id="app",
                app_secret="secret",
                access_token="token",
                account_id="1",
            )
            adapter._loop = asyncio.get_running_loop()
            adapter._client = _Client()
            with pytest.raises(_SendFailed):
                await adapter._send_request(ProtoOANewOrderReq(), timeout_seconds=15)
        return ids

    first_id, second_id = asyncio.run(_run())

    assert first_id != second_id
    # Both are account-scoped even though the adapters share account "1".
    assert first_id.startswith("1-")
    assert second_id.startswith("1-")


def test_send_request_rejects_foreign_account_response(caplog) -> None:
    """A response whose ``ctidTraderAccountId`` names another account must
    raise and log ERROR - upstream resolves it by clientMsgId without ever
    passing through the ``_on_message`` foreign-account guard."""
    import logging

    from ctrader_open_api import Protobuf
    from ctrader_open_api.messages.OpenApiCommonMessages_pb2 import ProtoMessage
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAErrorRes,
        ProtoOANewOrderReq,
    )

    async def _run():
        adapter = CTraderLiveAdapter(
            app_id="app",
            app_secret="secret",
            access_token="token",
            account_id="46736452",
        )
        adapter._loop = asyncio.get_running_loop()
        adapter._Protobuf = Protobuf
        adapter._ProtoOAErrorRes = ProtoOAErrorRes

        class _Deferred:
            def asFuture(self, _loop):
                future = _loop.create_future()
                future.set_result(
                    _wire_payload(
                        ProtoMessage,
                        ProtoOAErrorRes(
                            ctidTraderAccountId=11111111,
                            errorCode="SOME_ERROR",
                            description="foreign",
                        ),
                    )
                )
                return future

        class _Client:
            def send(self, _request, **kwargs):
                return _Deferred()

        adapter._client = _Client()
        try:
            await adapter._send_request(ProtoOANewOrderReq(), timeout_seconds=15)
        except Exception as exc:
            return exc
        raise AssertionError("expected the foreign-account response to be rejected")

    with caplog.at_level(logging.ERROR, logger="live-runner"):
        exc = asyncio.run(_run())

    assert isinstance(exc, RuntimeError)
    assert "foreign account 11111111" in str(exc)
    assert any(
        record.levelno >= logging.ERROR and "different account" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.parametrize(
    "response_kind",
    ["application_auth", "account_auth", "error_without_account"],
)
def test_send_request_accepts_app_level_and_own_account_responses(
    response_kind: str,
) -> None:
    """App-level and own-account responses must survive the foreign-account
    guard; an ``ErrorRes`` without an account id is an API error, not a
    foreign-account ``RuntimeError``."""
    from ctrader_open_api import Protobuf
    from ctrader_open_api.messages.OpenApiCommonMessages_pb2 import ProtoMessage
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAAccountAuthRes,
        ProtoOAApplicationAuthRes,
        ProtoOAErrorRes,
        ProtoOANewOrderReq,
    )

    account_id = 46736452
    if response_kind == "application_auth":
        payload = ProtoOAApplicationAuthRes()
    elif response_kind == "account_auth":
        payload = ProtoOAAccountAuthRes(ctidTraderAccountId=account_id)
    else:
        payload = ProtoOAErrorRes(errorCode="X")

    async def _run():
        adapter = CTraderLiveAdapter(
            app_id="app",
            app_secret="secret",
            access_token="token",
            account_id=str(account_id),
        )
        adapter._loop = asyncio.get_running_loop()
        adapter._Protobuf = Protobuf
        adapter._ProtoOAErrorRes = ProtoOAErrorRes

        class _Deferred:
            def asFuture(self, _loop):
                future = _loop.create_future()
                future.set_result(_wire_payload(ProtoMessage, payload))
                return future

        class _Client:
            def send(self, _request, **kwargs):
                return _Deferred()

        adapter._client = _Client()
        try:
            return await adapter._send_request(ProtoOANewOrderReq(), timeout_seconds=15)
        except Exception as exc:
            return exc

    result = asyncio.run(_run())

    if response_kind == "error_without_account":
        assert type(result) is CTraderApiError
        assert result.error_code == "X"
    else:
        assert result == payload


def test_send_request_logs_timeout_with_request_identity(caplog) -> None:
    """A timed-out request logs its payload type and clientMsgId at the point
    of failure, for orders included - not only via the final connect-failure
    NO RESPONSE line."""
    import logging

    from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOANewOrderReq

    class _DeferredTimeout(Exception):
        """Same ``(seconds, "Deferred")`` shape Twisted's response timeout has."""

        def __init__(self) -> None:
            super().__init__(15, "Deferred")

    async def _run():
        adapter = CTraderLiveAdapter(
            app_id="app",
            app_secret="secret",
            access_token="token",
            account_id="1",
        )
        adapter._loop = asyncio.get_running_loop()
        sent = {}

        class _Deferred:
            def asFuture(self, _loop):
                future = _loop.create_future()
                future.set_exception(_DeferredTimeout())
                return future

        class _Client:
            def send(self, _request, **kwargs):
                sent.update(kwargs)
                return _Deferred()

        adapter._client = _Client()
        with pytest.raises(_DeferredTimeout):
            await adapter._send_request(ProtoOANewOrderReq(), timeout_seconds=15)
        return sent

    with caplog.at_level(logging.WARNING, logger="live-runner"):
        sent = asyncio.run(_run())

    record = next(
        r for r in caplog.records if "timed out with no response" in r.getMessage()
    )
    assert record.data["request_payload_type"] == "ProtoOANewOrderReq"
    assert record.data["client_msg_id"] == sent["clientMsgId"]
    assert record.data["response_timeout_s"] == 15


def test_no_response_log_names_the_lost_request(caplog) -> None:
    """The final connect-failure NO RESPONSE line must name the request that
    was lost - the duplicate-submission risk the review flagged when 16.9k
    NO RESPONSE lines named only the account."""
    import logging

    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    exc = Exception(15, "Deferred")
    exc.ctrader_request_payload_type = "ProtoOANewOrderReq"
    exc.ctrader_client_msg_id = "1-abc123def456-ProtoOANewOrderReq-7"

    with caplog.at_level(logging.INFO, logger="live-runner"):
        adapter._log_connect_failure(exc, str(exc), str(exc).lower())

    record = next(r for r in caplog.records if "NO RESPONSE" in r.getMessage())
    assert record.data["request_payload_type"] == "ProtoOANewOrderReq"
    assert record.data["client_msg_id"] == "1-abc123def456-ProtoOANewOrderReq-7"


def test_adapter_uses_strict_canonical_demo_switch(monkeypatch) -> None:
    monkeypatch.setenv("CTRADER_DEMO", "false")

    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="token",
        account_id="46736452",
    )

    assert adapter.demo is False


def test_adapter_rejects_invalid_canonical_demo_switch(monkeypatch) -> None:
    monkeypatch.setenv("CTRADER_DEMO", "tru")

    with pytest.raises(ValueError, match="CTRADER_DEMO"):
        CTraderLiveAdapter(
            app_id="app",
            app_secret="secret",
            access_token="token",
            account_id="46736452",
        )


def test_connect_override_limits_attempts(monkeypatch) -> None:
    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="token",
        account_id="46736452",
        connect_max_attempts=1,
        connect_timeout_seconds=0.01,
    )
    attempts = 0

    class _Client:
        running = False

        def startService(self) -> None:
            nonlocal attempts
            attempts += 1

    monkeypatch.setattr(adapter, "_load_openapi_types", lambda: None)
    monkeypatch.setattr(adapter, "_create_client", lambda: _Client())

    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(adapter.connect())

    assert attempts == 1


def test_connect_reconciliation_failure_is_retried_without_reconnect(monkeypatch) -> None:
    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="token",
        account_id="46736452",
        connect_max_attempts=1,
    )
    client = SimpleNamespace(running=False)

    def start_service() -> None:
        client.running = True
        adapter._on_connected(client)

    client.startService = start_service
    create_calls = 0

    def create_client():
        nonlocal create_calls
        create_calls += 1
        return client

    async def authenticate() -> None:
        adapter._authenticated = True

    async def fail_reconciliation(*, max_signals: int = 200) -> int:
        raise RuntimeError("temporary reconciliation failure")

    monkeypatch.setattr(adapter, "_load_openapi_types", lambda: None)
    monkeypatch.setattr(adapter, "_create_client", create_client)
    monkeypatch.setattr(adapter, "_authenticate", authenticate)
    monkeypatch.setattr(adapter, "reconcile_executions", fail_reconciliation)

    asyncio.run(adapter.connect())

    assert create_calls == 1
    assert adapter._connected is True
    assert adapter._authenticated is True
    assert adapter._reconciliation_required is True
    assert adapter._reconciliation_retry_at == 0.0

    async def succeed_reconciliation(*, max_signals: int = 200) -> int:
        return 0

    monkeypatch.setattr(adapter, "reconcile_executions", succeed_reconciliation)
    asyncio.run(adapter._run_pending_reconciliation(2))

    assert create_calls == 1
    assert adapter._reconciliation_required is False


def test_on_message_marks_terminal_auth_failure_for_not_authorized() -> None:
    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="token",
        account_id="46736452",
    )
    adapter._heartbeat_payload_type = -1
    adapter._execution_payload_type = -2
    adapter._error_payload_type = 100
    adapter._order_error_payload_type = -3
    adapter._Protobuf = SimpleNamespace(
        extract=lambda _message: SimpleNamespace(
            errorCode="TRADING_ACCOUNT_IS_NOT_AUTHORIZED",
            description="Trading account is not authorized",
        )
    )

    adapter._on_message(None, SimpleNamespace(payloadType=100))

    assert adapter._terminal_auth_failure_code == "TRADING_ACCOUNT_IS_NOT_AUTHORIZED"
    assert "not authorized" in adapter._terminal_auth_failure_reason.lower()


def test_on_message_keeps_terminal_state_clear_for_already_logged_in() -> None:
    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="token",
        account_id="46736452",
    )
    adapter._heartbeat_payload_type = -1
    adapter._execution_payload_type = -2
    adapter._error_payload_type = 101
    adapter._order_error_payload_type = -3
    adapter._Protobuf = SimpleNamespace(
        extract=lambda _message: SimpleNamespace(
            errorCode="ALREADY_LOGGED_IN",
            description="Open API application is already authorized",
        )
    )

    adapter._on_message(None, SimpleNamespace(payloadType=101))

    assert adapter._terminal_auth_failure_code == ""
    assert adapter._terminal_auth_failure_reason == ""


def test_execution_queue_overflow_requests_broker_reconciliation() -> None:
    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    current_client = object()
    payload = SimpleNamespace(executionType=1)
    adapter._client = current_client
    adapter._execution_payload_type = 200
    adapter._heartbeat_payload_type = -1
    adapter._Protobuf = SimpleNamespace(extract=lambda _message: payload)
    adapter._execution_queue = asyncio.Queue(maxsize=1)
    adapter._execution_queue.put_nowait(object())

    adapter._on_message(current_client, SimpleNamespace(payloadType=200))

    assert adapter._reconciliation_required is True


def test_failed_execution_event_is_requeued_and_reconciled() -> None:
    from live_runner import ctrader_adapter as module

    adapter = module.CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    event = object()

    assert adapter._requeue_execution_event(event) is True
    assert adapter._execution_queue.get_nowait() is event
    assert adapter._reconciliation_required is True
    assert adapter._execution_retry_counts[id(event)] == 1


def test_listener_requeues_a_failed_execution_before_retry(monkeypatch) -> None:
    from live_runner import ctrader_adapter as module

    adapter = module.CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    adapter._connected = True
    adapter._authenticated = True
    event = object()
    attempts = 0

    async def _persist(received):
        nonlocal attempts
        assert received is event
        attempts += 1
        if attempts == 1:
            raise RuntimeError("temporary mapping failure")
        raise asyncio.CancelledError

    async def _reconcile(*, max_signals: int = 200) -> int:
        return 0

    async def _sleep(_seconds):
        return None

    monkeypatch.setattr(adapter, "_persist_execution_event", _persist)
    monkeypatch.setattr(adapter, "reconcile_executions", _reconcile)
    monkeypatch.setattr(module.asyncio, "sleep", _sleep)
    adapter._execution_queue.put_nowait(event)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(adapter.listen_executions())

    assert attempts == 2
    assert adapter._execution_retry_counts[id(event)] == 1


def test_execution_event_requeue_is_bounded_and_defers_to_reconciliation() -> None:
    from live_runner import ctrader_adapter as module

    adapter = module.CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    event = object()
    for _ in range(module.EXECUTION_RETRY_LIMIT + 1):
        adapter._requeue_execution_event(event)
        while not adapter._execution_queue.empty():
            adapter._execution_queue.get_nowait()

    assert len(adapter._unresolved_execution_events) == 1
    assert adapter._unresolved_execution_events[0] is event
    assert adapter._reconciliation_required is True


def test_listener_fails_closed_when_execution_requeue_is_exhausted(monkeypatch) -> None:
    from live_runner import ctrader_adapter as module

    adapter = module.CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    adapter._connected = True
    adapter._authenticated = True
    event = object()
    attempts = 0

    async def _persist(_event):
        nonlocal attempts
        attempts += 1
        raise RuntimeError("temporary fill persistence failure")

    async def _sleep(_seconds):
        return None

    monkeypatch.setattr(adapter, "_persist_execution_event", _persist)
    monkeypatch.setattr(module.asyncio, "sleep", _sleep)
    adapter._execution_queue.put_nowait(event)

    with pytest.raises(RuntimeError, match="exhausted its retry budget"):
        asyncio.run(adapter.listen_executions())

    assert attempts == module.EXECUTION_RETRY_LIMIT + 1
    assert adapter._unresolved_execution_events[-1] is event
    assert adapter._reconciliation_required is True


def test_successful_reconciliation_does_not_discard_unresolved_events(monkeypatch) -> None:
    from live_runner import ctrader_adapter as module

    adapter = module.CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    event = object()
    adapter._reconciliation_required = True
    adapter._unresolved_execution_events.append(event)
    adapter._execution_queue = asyncio.Queue(maxsize=1)
    adapter._execution_queue.put_nowait(object())

    async def _reconcile(*, max_signals: int = 200) -> int:
        return 0

    monkeypatch.setattr(adapter, "reconcile_executions", _reconcile)
    asyncio.run(adapter._run_pending_reconciliation(2))

    assert adapter._reconciliation_required is True
    assert list(adapter._unresolved_execution_events) == [event]


def test_stale_execution_callback_cannot_request_reconciliation() -> None:
    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    current_client = object()
    adapter._client = current_client
    adapter._execution_payload_type = 200
    adapter._heartbeat_payload_type = -1
    adapter._Protobuf = SimpleNamespace(extract=lambda _message: object())
    adapter._execution_queue = asyncio.Queue(maxsize=1)
    adapter._execution_queue.put_nowait(object())

    adapter._on_message(object(), SimpleNamespace(payloadType=200))

    assert adapter._reconciliation_required is False


def test_execution_payload_decode_failure_requires_reconciliation() -> None:
    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    current_client = object()
    adapter._client = current_client
    adapter._execution_payload_type = 200
    adapter._heartbeat_payload_type = -1

    def extract(_message):
        raise ValueError("undecodable execution payload")

    adapter._Protobuf = SimpleNamespace(extract=extract)
    # Seed a positive retry time so the == 0.0 reset below is observable.
    adapter._reconciliation_retry_at = time.monotonic() + 100

    adapter._on_message(current_client, SimpleNamespace(payloadType=200))

    assert adapter._reconciliation_required is True
    assert adapter._reconciliation_retry_at == 0.0
    # The listener is woken through a sentinel so reconciliation is not left
    # waiting out the 30 s queue timeout.
    assert adapter._execution_queue.get_nowait() is _EXECUTION_RECONCILE_WAKE


def test_symbol_props_fetch_failure_fails_closed() -> None:
    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )

    async def fail_send(_request, *, timeout_seconds: int = 15):
        raise RuntimeError("symbol props unavailable")

    adapter._send_request_with_refresh_retry = fail_send

    with pytest.raises(RuntimeError, match="symbol props unavailable"):
        asyncio.run(adapter._load_symbol_props_into_cache({"EURUSD": 1}))

    assert adapter._symbol_props == {}


def test_symbol_props_unexpected_response_fails_closed() -> None:
    """A non-ProtoOASymbolByIdRes reply must abort auth, not use fallback scales."""
    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )

    async def wrong_send(_request, *, timeout_seconds: int = 15):
        return object()

    adapter._send_request_with_refresh_retry = wrong_send

    with pytest.raises(RuntimeError, match="Unexpected symbol-props response"):
        asyncio.run(adapter._load_symbol_props_into_cache({"EURUSD": 1}))

    assert adapter._symbol_props == {}


def test_unmapped_execution_fill_is_not_acknowledged_as_persisted(monkeypatch) -> None:
    from live_runner import ctrader_adapter as module

    adapter = module.CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    adapter._ProtoOAExecutionType = SimpleNamespace(ORDER_FILLED=1, ORDER_PARTIAL_FILL=2)
    event = SimpleNamespace(
        executionType=1,
        order=SimpleNamespace(orderId=45678, clientOrderId=""),
        deal=None,
        HasField=lambda field: field == "order",
    )
    monkeypatch.setattr(module, "find_live_signal_id_by_broker_order_id", lambda *_args: None)

    with pytest.raises(ValueError, match="could not be mapped"):
        asyncio.run(adapter._persist_execution_event(event))


def test_listener_keeps_processing_queue_when_reconciliation_fails(monkeypatch) -> None:
    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    adapter._connected = True
    adapter._authenticated = True
    adapter._reconciliation_required = True
    event = object()
    attempts = 0
    persisted: list[object] = []

    async def reconcile_executions(*, max_signals: int = 200) -> int:
        nonlocal attempts
        assert max_signals == 200
        attempts += 1
        raise RuntimeError("temporary broker failure")

    async def persist_execution(received: object) -> None:
        persisted.append(received)
        raise asyncio.CancelledError

    adapter._execution_queue.put_nowait(event)
    monkeypatch.setattr(adapter, "reconcile_executions", reconcile_executions)
    monkeypatch.setattr(adapter, "_persist_execution_event", persist_execution)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(adapter.listen_executions())

    assert attempts == 1
    assert persisted == [event]
    assert adapter._reconciliation_required is True
    assert adapter._reconciliation_retry_at > 0


def test_listener_clears_reconciliation_flag_after_success(monkeypatch) -> None:
    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    adapter._connected = True
    adapter._authenticated = True
    adapter._reconciliation_required = True
    event = object()
    attempts = 0

    async def reconcile_executions(*, max_signals: int = 200) -> int:
        nonlocal attempts
        assert max_signals == 200
        attempts += 1
        return 0

    async def persist_execution(_event: object) -> None:
        raise asyncio.CancelledError

    adapter._execution_queue.put_nowait(event)
    monkeypatch.setattr(adapter, "reconcile_executions", reconcile_executions)
    monkeypatch.setattr(adapter, "_persist_execution_event", persist_execution)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(adapter.listen_executions())

    assert attempts == 1
    assert adapter._reconciliation_required is False
    assert adapter._reconciliation_retry_at == 0.0


def test_write_env_key_uses_portable_lock_around_atomic_replace(monkeypatch, tmp_path) -> None:
    from live_runner import ctrader_adapter as module

    env_path = tmp_path / ".accounts.env"
    env_path.write_text("CTRADER_ACCESS_TOKEN=old\nUNCHANGED=value\n", encoding="utf-8")
    events: list[str] = []
    replacement: tuple[Path, Path] | None = None
    active_lock = None
    real_replace = module.os.replace

    class _TrackingLock:
        def __init__(self, lock_file: str) -> None:
            self.path = Path(lock_file)
            self.active = False

        def __enter__(self):
            self.active = True
            events.append("lock-enter")
            return self

        def __exit__(self, *_args) -> None:
            self.active = False
            events.append("lock-exit")

    @contextmanager
    def tracking_lock(handle):
        nonlocal active_lock
        active_lock = _TrackingLock(handle.name)
        active_lock.active = True
        events.append("lock-enter")
        try:
            yield
        finally:
            active_lock.active = False
            events.append("lock-exit")

    def tracked_replace(source: Path, destination: Path) -> None:
        nonlocal replacement
        assert active_lock is not None
        assert active_lock.active
        replacement = (Path(source), Path(destination))
        events.append("replace")
        real_replace(source, destination)

    monkeypatch.setattr(module, "_exclusive_file_lock", tracking_lock)
    monkeypatch.setattr(module.os, "replace", tracked_replace)

    module._write_env_key(env_path, "CTRADER_ACCESS_TOKEN", "new")

    assert active_lock is not None
    assert active_lock.path == env_path.with_name(f"{env_path.name}.lock")
    assert events == ["lock-enter", "replace", "lock-exit"]
    assert replacement is not None
    source, destination = replacement
    assert source.parent == env_path.parent
    assert source.name.startswith(f".{env_path.name}.")
    assert source.suffix == ".tmp"
    assert destination == env_path.resolve()
    assert env_path.read_text(encoding="utf-8") == (
        "CTRADER_ACCESS_TOKEN=new\nUNCHANGED=value\n"
    )


def test_refresh_access_token_updates_runtime_and_dotenv(tmp_path) -> None:
    env_path = tmp_path / ".accounts.env"
    env_path.write_text(
        "CTRADER_ACCESS_TOKEN=old\nCTRADER_REFRESH_TOKEN=old_refresh\n",
        encoding="utf-8",
    )
    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="old",
        refresh_token="old_refresh",
        account_id="46736452",
        accounts_env_path=env_path,
    )

    class _RefreshReq:
        def __init__(self) -> None:
            self.refreshToken = ""

    class _RefreshRes:
        accessToken = "new_access"
        refreshToken = "new_refresh"
        expiresIn = 2628000

    async def _fake_send(request, **_kwargs):
        assert isinstance(request, _RefreshReq)
        assert request.refreshToken == "old_refresh"
        return _RefreshRes()

    adapter._ProtoOARefreshTokenReq = _RefreshReq
    adapter._ProtoOARefreshTokenRes = _RefreshRes
    adapter._send_request = _fake_send

    assert asyncio.run(adapter._refresh_access_token()) is True
    assert adapter.access_token == "new_access"
    assert adapter.refresh_token == "new_refresh"
    contents = env_path.read_text(encoding="utf-8")
    assert "CTRADER_ACCESS_TOKEN=new_access" in contents
    assert "CTRADER_REFRESH_TOKEN=new_refresh" in contents


def test_stale_client_callbacks_cannot_change_current_connection_state() -> None:
    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    current_client = object()
    stale_client = object()
    adapter._client = current_client

    adapter._on_connected(stale_client)
    assert adapter._connected is False
    assert adapter._connected_event.is_set() is False

    adapter._connected = True
    adapter._authenticated = True
    adapter._connected_event.set()
    adapter._on_disconnected(stale_client, "late disconnect")
    assert adapter._connected is True
    assert adapter._authenticated is True
    assert adapter._connected_event.is_set() is True


def test_send_request_with_refresh_retry_retries_once_after_token_refresh() -> None:
    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="old",
        refresh_token="refresh",
        account_id="46736452",
    )
    calls: list[object] = []
    request = object()
    response = object()

    async def _fake_send(sent_request, **_kwargs):
        calls.append(sent_request)
        if len(calls) == 1:
            raise CTraderApiError("CH_ACCESS_TOKEN_INVALID", "expired")
        return response

    async def _fake_refresh(**_kwargs):
        adapter.access_token = "new"
        return True

    adapter._send_request = _fake_send
    adapter._refresh_access_token = _fake_refresh

    assert asyncio.run(adapter._send_request_with_refresh_retry(request)) is response
    assert calls == [request, request]


def test_delayed_old_token_error_does_not_rotate_refresh_token_twice(tmp_path) -> None:
    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="old_access",
        refresh_token="old_refresh",
        account_id="46736452",
        accounts_env_path=tmp_path / ".accounts.env",
    )
    both_requests_started = asyncio.Event()
    first_refresh_complete = asyncio.Event()
    request_attempts: dict[object, int] = {}
    first_attempts_started = 0
    class RefreshRequest:
        def __init__(self) -> None:
            self.refreshToken = ""

    class RefreshResponse:
        accessToken = "new_access"
        refreshToken = "new_refresh"
        expiresIn = 2628000

    refresh_requests: list[str] = []
    request_a = object()
    request_b = object()

    async def send_request(request, **_kwargs):
        nonlocal first_attempts_started
        if isinstance(request, RefreshRequest):
            refresh_requests.append(request.refreshToken)
            first_refresh_complete.set()
            return RefreshResponse()
        attempt = request_attempts.get(request, 0) + 1
        request_attempts[request] = attempt
        if attempt > 1:
            return request
        first_attempts_started += 1
        if first_attempts_started == 2:
            both_requests_started.set()
        await both_requests_started.wait()
        if request is request_a:
            raise CTraderApiError("CH_ACCESS_TOKEN_INVALID", "expired old token")
        await first_refresh_complete.wait()
        raise CTraderApiError("CH_ACCESS_TOKEN_INVALID", "delayed old token error")

    adapter._ProtoOARefreshTokenReq = RefreshRequest
    adapter._ProtoOARefreshTokenRes = RefreshResponse
    adapter._send_request = send_request

    async def run_requests():
        return await asyncio.gather(
            adapter._send_request_with_refresh_retry(request_a),
            adapter._send_request_with_refresh_retry(request_b),
        )

    assert asyncio.run(run_requests()) == [request_a, request_b]
    assert refresh_requests == ["old_refresh"]


def test_waiter_does_not_treat_failed_token_refresh_as_success(tmp_path) -> None:
    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="old_access",
        refresh_token="old_refresh",
        account_id="46736452",
        accounts_env_path=tmp_path / ".accounts.env",
    )

    class RefreshRequest:
        def __init__(self) -> None:
            self.refreshToken = ""

    class InvalidRefreshResponse:
        accessToken = ""
        refreshToken = ""

    refresh_attempts = 0

    async def send_request(request, **_kwargs):
        nonlocal refresh_attempts
        if isinstance(request, RefreshRequest):
            refresh_attempts += 1
            return InvalidRefreshResponse()
        raise AssertionError("Only refresh requests are expected")

    adapter._ProtoOARefreshTokenReq = RefreshRequest
    adapter._ProtoOARefreshTokenRes = InvalidRefreshResponse
    adapter._send_request = send_request

    async def refresh_twice():
        return await asyncio.gather(
            adapter._refresh_access_token(failed_access_token="old_access"),
            adapter._refresh_access_token(failed_access_token="old_access"),
        )

    assert asyncio.run(refresh_twice()) == [False, False]
    assert refresh_attempts == 2
    assert adapter.access_token == "old_access"
    assert adapter.refresh_token == "old_refresh"


def test_auth_refresh_rebuilds_account_auth_request_with_new_access_token() -> None:
    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="old_access",
        refresh_token="refresh",
        account_id="46736452",
    )
    sent_tokens: list[str] = []

    class _AccountAuthReq:
        def __init__(self) -> None:
            self.ctidTraderAccountId = 0
            self.accessToken = ""

    class _AccountAuthRes:
        pass

    adapter._ProtoOAAccountAuthReq = _AccountAuthReq
    adapter._ProtoOAAccountAuthRes = _AccountAuthRes

    async def _fake_send(request, **_kwargs):
        sent_tokens.append(request.accessToken)
        if len(sent_tokens) == 1:
            raise CTraderApiError("CH_ACCESS_TOKEN_INVALID", "expired")
        return _AccountAuthRes()

    async def _fake_refresh():
        adapter.access_token = "new_access"
        return True

    adapter._send_request = _fake_send
    adapter._refresh_access_token = _fake_refresh

    async def _run() -> object:
        try:
            return await adapter._send_account_auth_request(timeout_seconds=15)
        except CTraderApiError as exc:
            assert _is_terminal_auth_error(exc.error_code, str(exc))
            assert await adapter._refresh_access_token()
            return await adapter._send_account_auth_request(timeout_seconds=15)

    assert isinstance(asyncio.run(_run()), _AccountAuthRes)
    assert sent_tokens == ["old_access", "new_access"]


def test_connect_cancellation_tears_down_started_client(monkeypatch) -> None:
    async def _run() -> tuple[CTraderLiveAdapter, int]:
        adapter = CTraderLiveAdapter(
            app_id="app",
            app_secret="secret",
            access_token="token",
            account_id="46736452",
            connect_max_attempts=1,
            connect_timeout_seconds=60,
        )
        client_started = asyncio.Event()
        stop_calls = 0

        class _Client:
            running = False

            def startService(self) -> None:
                self.running = True
                client_started.set()

            def stopService(self) -> None:
                nonlocal stop_calls
                stop_calls += 1
                self.running = False

        monkeypatch.setattr(adapter, "_load_openapi_types", lambda: None)
        monkeypatch.setattr(adapter, "_create_client", lambda: _Client())

        connect_task = asyncio.create_task(adapter.connect())
        await asyncio.wait_for(client_started.wait(), timeout=0.1)
        connect_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await connect_task
        return adapter, stop_calls

    adapter, stop_calls = asyncio.run(_run())

    assert stop_calls == 1
    assert adapter._client is None
    assert adapter._connected is False
    assert adapter._authenticated is False
    assert adapter._connected_event.is_set() is False


def test_disconnect_times_out_instead_of_hanging() -> None:
    async def _run() -> CTraderLiveAdapter:
        adapter = CTraderLiveAdapter(
            app_id="app",
            app_secret="secret",
            access_token="token",
            account_id="46736452",
        )
        adapter._loop = asyncio.get_running_loop()
        adapter._connected = True
        adapter._authenticated = True

        class _NeverCompletes:
            def asFuture(self, loop):
                return loop.create_future()

        class _Client:
            running = True

            def stopService(self):
                return _NeverCompletes()

        adapter._client = _Client()
        await adapter.disconnect()
        return adapter

    adapter = asyncio.run(_run())

    assert adapter._client is None
    assert adapter._connected is False
    assert adapter._authenticated is False


def test_get_balance_marks_terminal_auth_failure_for_not_authorized() -> None:
    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="token",
        account_id="46736452",
    )
    adapter._connected = True
    adapter._authenticated = True

    class _TraderReq:
        def __init__(self) -> None:
            self.ctidTraderAccountId = 0

    adapter._ProtoOATraderReq = _TraderReq
    adapter._ProtoOATraderRes = type("_TraderRes", (), {})

    async def _raise_auth_error(*_args, **_kwargs):
        raise CTraderApiError(
            error_code="TRADING_ACCOUNT_IS_NOT_AUTHORIZED",
            description="Trading account is not authorized",
        )

    adapter._send_request = _raise_auth_error

    with pytest.raises(CTraderAuthTerminalError):
        asyncio.run(adapter.get_balance())

    assert adapter._terminal_auth_failure_code == "TRADING_ACCOUNT_IS_NOT_AUTHORIZED"
    assert "not authorized" in adapter._terminal_auth_failure_reason.lower()


# ── Fill identity: two real fills must not collapse onto one dedupe key ──────────────────────
#
# The adapter used to derive the key from `(order, timestamp, volume)` whenever the broker sent
# no deal id. Two genuine equal-sized fills on one order therefore produced the *same* key, and
# the second was logged as a duplicate and dropped - the position ended up short with a log line
# arguing against it. These tests drive the real persistence path against a throwaway database,
# because the defect only exists once the key reaches the unique index.


def _seed_signal(database, signal_id: str, *, broker_order_id: str = "45678") -> None:
    from datetime import datetime, timezone

    with _db_core.get_session() as session:
        session.add(database.LiveAccountModel(id="acc-1", broker="ctrader", name="acc-1"))
        session.add(
            database.LiveDeploymentModel(
                id="acc-1",
                strategy_name="fill-identity",
                account_id="acc-1",
                symbols_json=["EURUSD"],
                timeframe="1m",
            )
        )
        session.add(
            database.LiveSignalModel(
                id=signal_id,
                deployment_id="acc-1",
                symbol="EURUSD",
                action="BUY",
                theoretical_price=1.2345,
                source="internal",
                broker_order_id=broker_order_id,
                timestamp=datetime.now(timezone.utc),
            )
        )
        session.commit()


def _execution_adapter():
    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="46736452"
    )
    adapter.account_config_id = "acc-1"
    adapter._ProtoOAExecutionType = SimpleNamespace(ORDER_FILLED=1, ORDER_PARTIAL_FILL=2)
    adapter._symbol_name_to_id = {"EURUSD": 1}
    adapter._order_id_to_symbol[45678] = "EURUSD"
    return adapter


def _fill_event(
    *,
    signal_id: str,
    deal_id: int,
    volume: int = 500_000,
    timestamp: int = 1_700_000_000_000,
):
    """A fill whose deal carries the broker's per-fill id."""
    return SimpleNamespace(
        executionType=1,
        order=None,
        deal=SimpleNamespace(
            dealId=deal_id,
            orderId=45678,
            symbolId=1,
            filledVolume=volume,
            executionPrice=1.2345,
            executionTimestamp=timestamp,
            commission=0.0,
        ),
        HasField=lambda field: field == "deal",
    )


def _order_fill_event(*, signal_id: str, executed_volume: int, timestamp: int = 1_700_000_000_000):
    """An order-level fill: no deal, so the only quantity is the order's cumulative volume."""
    return SimpleNamespace(
        executionType=2,
        order=SimpleNamespace(
            orderId=45678,
            clientOrderId=signal_id,
            executedVolume=executed_volume,
            utcLastUpdateTimestamp=timestamp,
        ),
        deal=None,
        HasField=lambda field: field == "order",
    )


def _rows(database) -> list[tuple[str | None, int | None, float]]:
    import sqlite3

    conn = sqlite3.connect(f"file:{_db_core.DB_PATH}?mode=ro", uri=True)
    try:
        return list(
            conn.execute(
                "SELECT dedupe_key, broker_fill_id, filled_qty FROM live_executions ORDER BY rowid"
            )
        )
    finally:
        conn.close()


def test_two_distinct_fills_with_equal_size_and_timestamp_are_two_rows(isolated_db) -> None:
    """**The blocker.** Equal size, same millisecond, one order - only the broker id separates them.

    Both fills must be stored. Before the fix the second one's key collided with the first and
    `save_live_execution` refused it as a duplicate that it was not.
    """
    database = isolated_db[0]
    signal_id = "11111111-1111-4111-8111-111111111111"
    _seed_signal(database, signal_id)
    adapter = _execution_adapter()

    asyncio.run(adapter._persist_execution_event(_fill_event(signal_id=signal_id, deal_id=1001)))
    asyncio.run(adapter._persist_execution_event(_fill_event(signal_id=signal_id, deal_id=1002)))

    rows = _rows(database)
    assert [row[0] for row in rows] == ["ctrader:deal:1001", "ctrader:deal:1002"], rows
    assert [row[1] for row in rows] == [1001, 1002], rows
    assert sum(row[2] for row in rows) == pytest.approx(1000.0)


def test_a_redelivered_fill_is_stored_once(isolated_db) -> None:
    """The other half: the same fill arriving twice must not be counted twice."""
    database = isolated_db[0]
    signal_id = "22222222-2222-4222-8222-222222222222"
    _seed_signal(database, signal_id)
    adapter = _execution_adapter()

    event = _fill_event(signal_id=signal_id, deal_id=1003)
    asyncio.run(adapter._persist_execution_event(event))
    asyncio.run(adapter._persist_execution_event(event))

    rows = _rows(database)
    assert len(rows) == 1, rows
    assert rows[0][1] == 1003
    assert rows[0][2] == pytest.approx(500.0)


def test_an_order_level_fill_is_identified_by_the_cumulative_volume(isolated_db) -> None:
    """With no deal id, identity comes from the order's cumulative executed volume.

    That number strictly increases per fill, so two genuine fills are distinguishable, and the
    persistence cap keeps the second row at the increment rather than re-storing the total.
    """
    database = isolated_db[0]
    signal_id = "33333333-3333-4333-8333-333333333333"
    _seed_signal(database, signal_id)
    adapter = _execution_adapter()

    asyncio.run(
        adapter._persist_execution_event(
            _order_fill_event(signal_id=signal_id, executed_volume=500_000)
        )
    )
    asyncio.run(
        adapter._persist_execution_event(
            _order_fill_event(signal_id=signal_id, executed_volume=1_000_000)
        )
    )

    rows = _rows(database)
    assert len(rows) == 2, rows
    assert rows[0][0] == "ctrader:order:45678:cum:500000"
    assert rows[1][0] == "ctrader:order:45678:cum:1000000"
    assert [row[2] for row in rows] == [pytest.approx(500.0), pytest.approx(500.0)], (
        "the order's executedVolume is cumulative; storing it whole would double-count the "
        "first fill"
    )
    assert sum(row[2] for row in rows) == pytest.approx(1000.0)


def test_a_redelivered_order_level_fill_adds_nothing(isolated_db) -> None:
    database = isolated_db[0]
    signal_id = "44444444-4444-4444-8444-444444444444"
    _seed_signal(database, signal_id)
    adapter = _execution_adapter()

    event = _order_fill_event(signal_id=signal_id, executed_volume=500_000)
    asyncio.run(adapter._persist_execution_event(event))
    asyncio.run(adapter._persist_execution_event(event))

    rows = _rows(database)
    assert len(rows) == 1, rows
    assert rows[0][2] == pytest.approx(500.0)


def test_a_fill_with_no_identity_at_all_is_refused_not_collided() -> None:
    """No deal id, no cumulative volume, no timestamp: the key cannot separate two fills.

    Inventing one would either lose a real fill (a colliding key) or double-count a redelivery
    (a unique key per event). The event is refused so it is retained for reconciliation, which
    reads deals that do carry ids.
    """
    deal = SimpleNamespace(dealId=0)
    with pytest.raises(ValueError, match="no deal id, no cumulative order volume and no timestamp"):
        ledger_writer.ctrader_fill_dedupe_key(
            deal,
            order_id=123,
            timestamp_ms=0,
            filled_volume=500.0,
            order_cumulative_volume=0.0,
        )


def test_the_fallback_key_separates_every_component_it_carries() -> None:
    """A timestamp-only fallback still has to separate two fills that differ in any component."""
    base = ledger_writer.ctrader_fill_dedupe_key(
        SimpleNamespace(dealId=0),
        order_id=123,
        timestamp_ms=1000,
        filled_volume=500.0,
    )
    assert base == "ctrader:order:123:1000:500"
    for changed in (
        ledger_writer.ctrader_fill_dedupe_key(
            SimpleNamespace(dealId=0), order_id=124, timestamp_ms=1000, filled_volume=500.0
        ),
        ledger_writer.ctrader_fill_dedupe_key(
            SimpleNamespace(dealId=0), order_id=123, timestamp_ms=2000, filled_volume=500.0
        ),
        ledger_writer.ctrader_fill_dedupe_key(
            SimpleNamespace(dealId=0), order_id=123, timestamp_ms=1000, filled_volume=501.0
        ),
    ):
        assert changed != base, f"a distinct fill produced the same key {base}"


def test_a_deal_that_grows_is_amended_not_dropped(isolated_db) -> None:
    """A dealId repeated with a larger quantity is the broker amending the fill.

    `ProtoOADeal.filledVolume` can grow for a deal already reported. Dropping the repeat as a
    duplicate freezes the stored quantity at its first-seen value and loses the rest of the
    fill, which is what the plain insert path did.
    """
    database = isolated_db[0]
    signal_id = "55555555-5555-4555-8555-555555555555"
    _seed_signal(database, signal_id)
    adapter = _execution_adapter()

    event = SimpleNamespace(
        executionType=1,
        order=SimpleNamespace(
            orderId=45678,
            clientOrderId=signal_id,
            executedVolume=500_000,
            utcLastUpdateTimestamp=1_700_000_000_000,
        ),
        deal=SimpleNamespace(
            dealId=2001,
            orderId=45678,
            symbolId=1,
            filledVolume=300_000,
            executionPrice=1.2345,
            executionTimestamp=1_700_000_000_000,
            commission=0.0,
        ),
        HasField=lambda field: field == "order",
    )
    amended = SimpleNamespace(**{**event.__dict__})
    amended.deal = SimpleNamespace(
        dealId=2001,
        orderId=45678,
        symbolId=1,
        filledVolume=500_000,
        executionPrice=1.2345,
        executionTimestamp=1_700_000_000_000,
        commission=0.0,
    )

    asyncio.run(adapter._persist_execution_event(event))
    asyncio.run(adapter._persist_execution_event(amended))

    rows = _rows(database)
    assert len(rows) == 1, rows
    assert rows[0][0] == "ctrader:deal:2001"
    assert rows[0][2] == pytest.approx(500.0), (
        "the amendment was dropped, so the stored quantity is stuck at its first-seen value"
    )


# ── Execution price: 0.0 is not a price ──────────────────────────────────────────────────────
#
# `_resolve_execution_price` returns 0.0 as its "could not be read" sentinel, so an omitted
# price, an explicitly-sent zero and a genuine zero all stored the same value. The classifier
# below is what makes the three countable, and it is persisted beside the price.


def _deal_with_price(price: float | None):
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOADeal

    deal = ProtoOADeal()
    if price is not None:
        deal.executionPrice = price
    return deal


def test_a_real_price_is_observed() -> None:
    deal = _deal_with_price(261.7)

    assert CTraderLiveAdapter._execution_price_presence(order=None, deal=deal) == "observed"
    assert CTraderLiveAdapter._resolve_execution_price(order=None, deal=deal) == pytest.approx(
        261.7
    )


def test_a_price_of_exactly_zero_is_sent_but_unusable() -> None:
    """The case that looks like a price. `0.0` must never be classified as observed."""
    deal = _deal_with_price(0.0)

    assert deal.HasField("executionPrice") is True
    assert CTraderLiveAdapter._execution_price_presence(order=None, deal=deal) == "sent_bad"
    assert CTraderLiveAdapter._resolve_execution_price(order=None, deal=deal) == 0.0


def test_an_omitted_price_is_absent_not_zero() -> None:
    """`optional double` carries presence, so an unset field is distinguishable from a sent 0."""
    deal = _deal_with_price(None)

    assert deal.HasField("executionPrice") is False
    assert CTraderLiveAdapter._execution_price_presence(order=None, deal=deal) == "absent"


@pytest.mark.parametrize("price", [-1.0, float("nan"), float("inf")])
def test_an_unusable_price_is_never_returned_as_the_price(price: float) -> None:
    """A negative or non-finite price used to pass `if value:` - NaN did, and poisoned averages."""
    deal = _deal_with_price(price)

    assert CTraderLiveAdapter._execution_price_presence(order=None, deal=deal) == "sent_bad"
    assert CTraderLiveAdapter._resolve_execution_price(order=None, deal=deal) == 0.0


def test_the_deal_price_wins_over_the_order_price() -> None:
    """Precedence, and the verdict follows the source that answered."""
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOAOrder

    order = ProtoOAOrder()
    order.executionPrice = 1.0
    deal = _deal_with_price(2.0)

    assert CTraderLiveAdapter._resolve_execution_price(order=order, deal=deal) == pytest.approx(
        2.0
    )
    assert CTraderLiveAdapter._execution_price_presence(order=order, deal=deal) == "observed"


def test_the_verdict_is_persisted_beside_the_price(isolated_db) -> None:
    """The column is only worth having if the fill path writes it."""
    database = isolated_db[0]
    signal_id = "66666666-6666-4666-8666-666666666666"
    _seed_signal(database, signal_id)
    adapter = _execution_adapter()

    def _fill(deal_id: int, price: float | None):
        from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOADeal

        deal = ProtoOADeal()
        deal.dealId = deal_id
        deal.orderId = 45678
        deal.symbolId = 1
        deal.filledVolume = 500_000
        deal.executionTimestamp = 1_700_000_000_000
        if price is not None:
            deal.executionPrice = price
        return SimpleNamespace(
            executionType=1,
            order=None,
            deal=deal,
            HasField=lambda field: field == "deal",
        )

    asyncio.run(adapter._persist_execution_event(_fill(3001, 261.7)))
    asyncio.run(adapter._persist_execution_event(_fill(3002, 0.0)))
    asyncio.run(adapter._persist_execution_event(_fill(3003, None)))

    import sqlite3

    conn = sqlite3.connect(f"file:{_db_core.DB_PATH}?mode=ro", uri=True)
    try:
        rows = list(
            conn.execute(
                "SELECT broker_fill_id, actual_price, actual_price_observed "
                "FROM live_executions ORDER BY rowid"
            )
        )
    finally:
        conn.close()

    assert rows == [(3001, 261.7, "observed"), (3002, 0.0, "sent_bad"), (3003, 0.0, "absent")], (
        rows
    )


def test_the_column_is_additive_nullable_and_has_no_default(isolated_db) -> None:
    """No verdict is not a verdict of `observed`, so the column must be nullable and defaultless."""
    import sqlite3

    conn = sqlite3.connect(f"file:{_db_core.DB_PATH}?mode=ro", uri=True)
    try:
        columns = {row[1]: row for row in conn.execute("PRAGMA table_info(live_executions)")}
    finally:
        conn.close()

    assert "actual_price_observed" in columns, (
        "live_executions has no actual_price_observed column, so a 0.0 price stays "
        "indistinguishable from an omitted one"
    )
    notnull, default = columns["actual_price_observed"][3], columns["actual_price_observed"][4]
    assert notnull == 0, "existing rows have no verdict and must be allowed to stay NULL"
    assert default is None, (
        "a database default would fabricate a verdict for rows nobody classified"
    )


def test_the_migration_adds_the_column_and_is_idempotent(isolated_db) -> None:
    """Staged by dropping the column, so this exercises the ALTER rather than `create_all`."""
    import sqlite3

    db_path = _db_core.DB_PATH
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("ALTER TABLE live_executions DROP COLUMN actual_price_observed")
        conn.commit()
        missing = "actual_price_observed" not in {
            row[1] for row in conn.execute("PRAGMA table_info(live_executions)")
        }
    finally:
        conn.close()
    assert missing, "could not stage a table without the column, so this proves nothing"

    with _db_core.get_engine().connect() as writable:
        _db_core._add_live_executions_actual_price_observed(writable)
        writable.commit()
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        after = {row[1] for row in conn.execute("PRAGMA table_info(live_executions)")}
    finally:
        conn.close()
    assert "actual_price_observed" in after, "the migration did not add the column"

    with _db_core.get_engine().connect() as writable:
        _db_core._add_live_executions_actual_price_observed(writable)
        writable.commit()


# ── Connection auth state ────────────────────────────────────────────────────────────────────


def test_a_new_connection_cannot_inherit_authentication() -> None:
    """A connect event means a socket that has not been authenticated yet.

    `_authenticate` short-circuits on `_authenticated and _symbol_name_to_id`, and a dozen gates
    - including the order paths - test `not self._authenticated`. A stale True plus a populated
    symbol cache would let a trade go out on a connection the broker never authenticated.
    """
    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    client = object()
    adapter._client = client
    adapter._connected = True
    adapter._authenticated = True
    adapter._symbol_name_to_id = {"EURUSD": 1}
    adapter._already_logged_in_notified = True

    adapter._on_connected(client)

    assert adapter._connected is True, "the connection is real; only the auth state is stale"
    assert adapter._authenticated is False
    assert adapter._already_logged_in_notified is False


def test_a_blanked_demo_switch_is_refused_not_defaulted() -> None:
    """`resolve_env_value` keeps "blanked" distinct from "absent"; the adapter must too.

    With `default=False` the same blank would select live trading silently.
    """
    with pytest.raises(ValueError, match="CTRADER_DEMO"):
        CTraderLiveAdapter(
            app_id="app",
            app_secret="secret",
            access_token="token",
            account_id="1",
            env_values={"CTRADER_DEMO": ""},
        )


def test_an_absent_demo_switch_still_defaults_to_demo(monkeypatch) -> None:
    monkeypatch.delenv("CTRADER_DEMO", raising=False)

    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1", env_values={}
    )

    assert adapter.demo is True


def test_an_explicit_demo_argument_beats_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("CTRADER_DEMO", "true")

    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1", demo=False
    )

    assert adapter.demo is False


# ── Connect-failure classification ──────────────────────────────────────────────────────────


def test_a_deferred_response_timeout_is_not_reported_as_authentication(caplog) -> None:
    """`(15, 'Deferred')` is Twisted's response timeout, not a credential problem.

    It contains neither "token" nor "timeout", so it used to fall into the fallback that named
    authentication - once per retry, forever, for a token that worked.
    """
    import logging

    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    exc = Exception(15, "Deferred")

    with caplog.at_level(logging.INFO, logger="live-runner"):
        adapter._log_connect_failure(exc, str(exc), str(exc).lower())

    messages = [record.getMessage() for record in caplog.records]
    assert any("NO RESPONSE" in message and "15s" in message for message in messages), messages
    assert not any("authentication" in message.lower() for message in messages), (
        "a response timeout was reported as an authentication problem"
    )


def test_a_similar_message_is_not_claimed_as_a_response_timeout() -> None:
    from live_runner.ctrader_adapter import _classify_deferred_response_timeout

    assert _classify_deferred_response_timeout(Exception(), "(15, 'Deferred')") == (True, 15)
    assert _classify_deferred_response_timeout(Exception(), "(15, 'Other')") == (False, None)
    assert _classify_deferred_response_timeout(Exception(), "error 15 Deferred") == (False, None)


def test_an_unclassified_failure_does_not_name_a_cause(caplog) -> None:
    import logging

    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )

    with caplog.at_level(logging.INFO, logger="live-runner"):
        adapter._log_connect_failure(RuntimeError("x"), "something new", "something new")

    joined = " ".join(record.getMessage() for record in caplog.records)
    assert "NOT CLASSIFIED" in joined
    assert "auth" not in joined.lower().replace("not classified", ""), (
        "the fallback guessed a cause, which is what sent operators to refresh a working token"
    )


def test_an_unreadable_cumulative_volume_is_not_treated_as_a_quantity() -> None:
    """`executedVolume` feeds the persistence cap and the dedupe key, so only a real fill counts.

    An unset protobuf field reads back as `0.0`, and a broker bug could send a negative or a
    NaN. Returning those verbatim would let a `0` cumulative produce the key
    `...:cum:0` and hand `save_live_execution_up_to_cumulative` a cap of zero - both are
    "no readable quantity" and must collapse to `0.0` so the caller takes its no-cumulative path.
    """
    assert CTraderLiveAdapter._resolve_order_cumulative_volume(None) == 0.0
    assert CTraderLiveAdapter._resolve_order_cumulative_volume(SimpleNamespace()) == 0.0
    assert (
        CTraderLiveAdapter._resolve_order_cumulative_volume(
            SimpleNamespace(executedVolume=0)
        )
        == 0.0
    )
    assert (
        CTraderLiveAdapter._resolve_order_cumulative_volume(
            SimpleNamespace(executedVolume=-500_000)
        )
        == 0.0
    )
    assert (
        CTraderLiveAdapter._resolve_order_cumulative_volume(
            SimpleNamespace(executedVolume=float("nan"))
        )
        == 0.0
    )
    assert (
        CTraderLiveAdapter._resolve_order_cumulative_volume(
            SimpleNamespace(executedVolume=float("inf"))
        )
        == 0.0
    )
    assert (
        CTraderLiveAdapter._resolve_order_cumulative_volume(
            SimpleNamespace(executedVolume=500_000)
        )
        == 500_000.0
    )


def test_an_unparseable_cumulative_volume_raises_instead_of_lifting_the_cap() -> None:
    """#721: ``executedVolume="not-a-number"`` used to collapse to ``0.0``, the "no cumulative
    stated" answer, so the persistence cap and the dedupe key silently dropped it."""
    order = SimpleNamespace(executedVolume="not-a-number")
    with pytest.raises(MoneyParseError):
        CTraderLiveAdapter._resolve_order_cumulative_volume(order)
    with pytest.raises(MoneyParseError):
        CTraderLiveAdapter._stated_order_cumulative_volume(order)


def test_requested_qty_is_unknown_not_zero_when_the_trade_volume_is_unreadable() -> None:
    """``requested_qty`` is informational: an unreadable (or non-finite) requested volume is
    the same "unknown" as an absent one, never a fabricated size (#721)."""
    adapter = _execution_adapter()
    for bad in ("junk", math.inf, math.nan, 0, -5, None):
        order = SimpleNamespace(tradeData=SimpleNamespace(volume=bad))
        assert adapter._requested_order_qty(order, "EURUSD") is None, bad


# ─── Reconciliation parity with the stream path, and commission scaling ──────


def _reconcile_adapter():
    adapter = _execution_adapter()
    adapter._ProtoOADealStatus = SimpleNamespace(FILLED=2, PARTIALLY_FILLED=3)
    return adapter


def _recovered_deal(deal_id: int, volume: int, **extra):
    return SimpleNamespace(
        dealId=deal_id,
        dealStatus=2,
        orderId=45678,
        symbolId=1,
        filledVolume=volume,
        executionPrice=1.2345,
        executionTimestamp=1_700_000_000_000 + deal_id,
        utcLastUpdateTimestamp=0,
        commission=0,
        **extra,
    )


def _reconcile(adapter, signal_id: str, deals, cumulative: int | None) -> int:
    from uuid import UUID

    order = SimpleNamespace(executedVolume=cumulative) if cumulative is not None else None
    details = SimpleNamespace(order=[order] if order is not None else [], deal=list(deals))
    return asyncio.run(
        adapter._persist_recovered_deals(
            signal_id=signal_id,
            signal_uuid=UUID(signal_id),
            broker_order_id="45678",
            details_res=details,
        )
    )


def test_reconciliation_grows_a_deal_amended_to_a_larger_volume(isolated_db) -> None:
    """Same dealId, larger filled volume: the stored quantity grows once, nothing double counts."""
    database = isolated_db[0]
    signal_id = "55555555-5555-4555-8555-555555555555"
    _seed_signal(database, signal_id)
    adapter = _reconcile_adapter()

    assert _reconcile(adapter, signal_id, [_recovered_deal(2001, 400_000)], 400_000) == 1
    assert _reconcile(adapter, signal_id, [_recovered_deal(2001, 1_000_000)], 1_000_000) == 1
    # A repeat of the amended state is a redelivery.
    assert _reconcile(adapter, signal_id, [_recovered_deal(2001, 1_000_000)], 1_000_000) == 0

    rows = _rows(database)
    assert [row[0] for row in rows] == ["ctrader:deal:2001"], rows
    assert rows[0][2] == pytest.approx(1000.0)


def test_reconciliation_heals_an_out_of_order_stream(isolated_db) -> None:
    """Deal 2 (cumulative 1,000,000) arrives before deal 1 (cumulative 400,000).

    The stream path stores deal 2's 600 and then cannot fit deal 1 under the older, lower
    cumulative, so only 600 of 1000 is stored. Reconciliation re-reads the order with its final
    cumulative and stores the missing 400 - once.
    """
    database = isolated_db[0]
    signal_id = "66666666-6666-4666-8666-666666666666"
    _seed_signal(database, signal_id)
    adapter = _execution_adapter()

    def _event(deal_id: int, deal_volume: int, cumulative: int):
        event = _fill_event(signal_id=signal_id, deal_id=deal_id, volume=deal_volume)
        event.order = SimpleNamespace(
            orderId=45678, clientOrderId=signal_id, executedVolume=cumulative
        )
        return event

    asyncio.run(adapter._persist_execution_event(_event(3002, 600_000, 1_000_000)))
    asyncio.run(adapter._persist_execution_event(_event(3001, 400_000, 400_000)))
    assert sum(row[2] for row in _rows(database)) == pytest.approx(600.0), (
        "the premise of the scenario changed: the stale event was expected to be skipped"
    )

    healer = _reconcile_adapter()
    deals = [_recovered_deal(3001, 400_000), _recovered_deal(3002, 600_000)]
    assert _reconcile(healer, signal_id, deals, 1_000_000) == 1
    assert sum(row[2] for row in _rows(database)) == pytest.approx(1000.0)
    # Running it again changes nothing.
    assert _reconcile(healer, signal_id, deals, 1_000_000) == 0
    assert sum(row[2] for row in _rows(database)) == pytest.approx(1000.0)


def _commission_rows(database) -> list[float]:
    import sqlite3

    conn = sqlite3.connect(f"file:{_db_core.DB_PATH}?mode=ro", uri=True)
    try:
        return [row[0] for row in conn.execute("SELECT commission FROM live_executions")]
    finally:
        conn.close()


def test_stream_commission_is_scaled_by_the_deals_money_digits(isolated_db) -> None:
    """`ProtoOADeal.commission` is int64 minor units: 350 with moneyDigits=2 is 3.50."""
    database = isolated_db[0]
    signal_id = "77777777-7777-4777-8777-777777777777"
    _seed_signal(database, signal_id)
    adapter = _execution_adapter()
    event = _fill_event(signal_id=signal_id, deal_id=4001)
    event.deal.commission = -350
    event.deal.moneyDigits = 2

    asyncio.run(adapter._persist_execution_event(event))

    # cTrader reports a charge as a negative cash flow; it is stored as a positive cost.
    assert _commission_rows(database) == [pytest.approx(3.5)]


def test_reconciled_commission_is_scaled_by_the_deals_money_digits(isolated_db) -> None:
    database = isolated_db[0]
    signal_id = "88888888-8888-4888-8888-888888888888"
    _seed_signal(database, signal_id)
    adapter = _reconcile_adapter()

    deal = _recovered_deal(5001, 500_000, moneyDigits=5)
    deal.commission = -350_000

    assert _reconcile(adapter, signal_id, [deal], None) == 1
    assert _commission_rows(database) == [pytest.approx(3.5)]


def test_commission_scaling_uses_real_protobuf_presence() -> None:
    """With a real `ProtoOADeal`, an unset commission is zero and needs no moneyDigits."""
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOADeal

    from live_runner.ctrader_adapter import _deal_commission

    assert _deal_commission(None) == 0.0
    assert _deal_commission(ProtoOADeal()) == 0.0
    deal = ProtoOADeal(commission=-1234, moneyDigits=3)
    # A charge (negative broker sign) is a positive cost; a rebate maps to None
    # ("fee unknown") so the fill is stored rather than refused by the write guard.
    assert _deal_commission(deal) == pytest.approx(1.234)
    assert _deal_commission(ProtoOADeal(commission=1234, moneyDigits=3)) is None
    # A genuine moneyDigits of 0 is honoured, not replaced by the default.
    assert _deal_commission(ProtoOADeal(commission=-7, moneyDigits=0)) == pytest.approx(7.0)
    zero = _deal_commission(ProtoOADeal())
    assert zero == 0.0
    assert str(zero) == "0.0"  # never -0.0


def test_money_digits_fallback_is_logged(caplog) -> None:
    from live_runner.base_adapter import DEFAULT_MONEY_DIGITS, money_digits_from_trader

    with caplog.at_level("WARNING"):
        digits = money_digits_from_trader(SimpleNamespace())
    assert digits == DEFAULT_MONEY_DIGITS
    assert any("moneyDigits" in record.getMessage() for record in caplog.records), (
        "the fallback to the default scale was silent"
    )


# ── get_max_leverage (#240/#302) ──────────────────────────────────────────────


def _leverage_adapter() -> CTraderLiveAdapter:
    """A connected, authenticated adapter with the leverage proto types bound.

    ``_fetch_trader`` is stubbed to a trader with zeroed leverage fields so
    the account leg resolves to ``None`` without a broker call; tests that
    need a readable account override it via ``_stub_trader``.
    """
    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="token",
        account_id="46736452",
    )
    adapter._connected = True
    adapter._authenticated = True
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAGetDynamicLeverageByIDReq,
        ProtoOAGetDynamicLeverageByIDRes,
    )

    adapter._ProtoOAGetDynamicLeverageByIDReq = ProtoOAGetDynamicLeverageByIDReq
    adapter._ProtoOAGetDynamicLeverageByIDRes = ProtoOAGetDynamicLeverageByIDRes
    _stub_trader(adapter, SimpleNamespace(leverageInCents=0, maxLeverage=0))
    return adapter


def _dynamic_leverage_response(*tier_leverages: int):
    """A ``ProtoOAGetDynamicLeverageByIDRes`` whose tiers carry raw proto values.

    ``ProtoOADynamicLeverageTier.leverage`` is in cents (1:200 -> 20000), the
    same convention as ``ProtoOATrader.leverageInCents``.
    """
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAGetDynamicLeverageByIDRes,
    )

    response = ProtoOAGetDynamicLeverageByIDRes()
    for index, leverage in enumerate(tier_leverages):
        tier = response.leverage.tiers.add()
        tier.volume = (index + 1) * 1_000_000
        tier.leverage = leverage
    return response


def test_get_max_leverage_returns_the_highest_tier_as_a_plain_ratio() -> None:
    adapter = _leverage_adapter()
    adapter._symbol_leverage_ids["EURUSD"] = 42
    sent: list[object] = []

    async def _fake_send(request, **_kwargs):
        sent.append(request)
        # Tiers ascend by volume; leverage descends, so the LAST tier is the
        # smallest — returning it instead of max() must fail this test.
        return _dynamic_leverage_response(50000, 20000, 10000)

    adapter._send_request_with_refresh_retry = _fake_send

    result = asyncio.run(adapter.get_max_leverage("eurusd"))

    assert result == pytest.approx(500.0)
    assert len(sent) == 1
    request = sent[0]
    assert request.leverageId == 42
    assert request.ctidTraderAccountId == 46736452


def test_get_max_leverage_without_a_leverage_id_never_calls_the_broker() -> None:
    adapter = _leverage_adapter()

    async def _fake_send(request, **_kwargs):  # pragma: no cover - must not run
        raise AssertionError("no leverageId means no broker call")

    adapter._send_request_with_refresh_retry = _fake_send
    assert asyncio.run(adapter.get_max_leverage("EURUSD")) is None


def test_get_max_leverage_with_an_unusable_response_returns_none() -> None:
    adapter = _leverage_adapter()
    adapter._symbol_leverage_ids["EURUSD"] = 42

    async def _fake_send(request, **_kwargs):
        return object()  # not a ProtoOAGetDynamicLeverageByIDRes

    adapter._send_request_with_refresh_retry = _fake_send
    assert asyncio.run(adapter.get_max_leverage("EURUSD")) is None


def test_get_max_leverage_with_empty_tiers_returns_none() -> None:
    adapter = _leverage_adapter()
    adapter._symbol_leverage_ids["EURUSD"] = 42

    async def _fake_send(request, **_kwargs):
        return _dynamic_leverage_response()

    adapter._send_request_with_refresh_retry = _fake_send
    assert asyncio.run(adapter.get_max_leverage("EURUSD")) is None


def test_get_max_leverage_send_failure_degrades_to_none() -> None:
    adapter = _leverage_adapter()
    adapter._symbol_leverage_ids["EURUSD"] = 42

    async def _fake_send(request, **_kwargs):
        raise RuntimeError("broker call failed")

    adapter._send_request_with_refresh_retry = _fake_send
    assert asyncio.run(adapter.get_max_leverage("EURUSD")) is None


def test_get_max_leverage_without_proto_types_returns_none() -> None:
    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="token",
        account_id="46736452",
    )
    adapter._connected = True
    adapter._authenticated = True
    adapter._symbol_leverage_ids["EURUSD"] = 42
    # _ProtoOAGetDynamicLeverageByIDReq/Res stay None (openapi types not loaded).
    assert asyncio.run(adapter.get_max_leverage("EURUSD")) is None


def _stub_trader(adapter: CTraderLiveAdapter, trader: object) -> None:
    """Pin ``_fetch_trader`` so no broker call is needed for the account leg."""

    async def _fake_fetch_trader():
        if isinstance(trader, Exception):
            raise trader
        return trader

    adapter._fetch_trader = _fake_fetch_trader


def test_get_max_leverage_clamps_the_tier_to_the_account_leverage() -> None:
    """The account's own ``leverageInCents`` bounds the symbol tiers.

    Spotware's example computes the effective leverage as
    ``min(trader.leverageInCents, tier.leverage) / 100``: an account set to
    1:50 on a symbol whose leverage group offers 1:500 is capped at 50, not
    500. Returning the tier alone would hand the caps a ceiling the broker
    will not margin.
    """
    adapter = _leverage_adapter()
    adapter._symbol_leverage_ids["EURUSD"] = 42
    _stub_trader(adapter, SimpleNamespace(leverageInCents=5000, maxLeverage=0))

    async def _fake_send(request, **_kwargs):
        return _dynamic_leverage_response(50000, 20000, 10000)

    adapter._send_request_with_refresh_retry = _fake_send

    assert asyncio.run(adapter.get_max_leverage("EURUSD")) == pytest.approx(50.0)


def test_get_max_leverage_ignores_max_leverage() -> None:
    """``ProtoOATrader.maxLeverage`` is not read at all.

    The field is a plain uint32 without an "InCents" suffix whose unit is
    unverified; if it were a plain ratio (500 for 1:500) reading it as cents
    would return 5x and silently clamp every cTrader order. It is also only
    the broker's ceiling for *changing* leverage — ``leverageInCents`` is
    already validated against it — so it can never be the tighter bound.
    """
    adapter = _leverage_adapter()
    adapter._symbol_leverage_ids["EURUSD"] = 42
    _stub_trader(adapter, SimpleNamespace(leverageInCents=50000, maxLeverage=20000))

    async def _fake_send(request, **_kwargs):
        return _dynamic_leverage_response(50000)

    adapter._send_request_with_refresh_retry = _fake_send

    # leverageInCents (500x) and the tier (500x) win; a cents-reading of
    # maxLeverage=20000 would wrongly cap at 200x.
    assert asyncio.run(adapter.get_max_leverage("EURUSD")) == pytest.approx(500.0)


def test_get_max_leverage_uses_whichever_side_is_readable() -> None:
    """Tier known + account unreadable -> tier; account known + no leverageId
    -> the account leverage; neither -> None (the caller's 1x)."""
    adapter = _leverage_adapter()
    adapter._symbol_leverage_ids["EURUSD"] = 42
    _stub_trader(adapter, RuntimeError("trader request failed"))

    async def _fake_send(request, **_kwargs):
        return _dynamic_leverage_response(50000, 20000)

    adapter._send_request_with_refresh_retry = _fake_send
    assert asyncio.run(adapter.get_max_leverage("EURUSD")) == pytest.approx(500.0)

    # No leverageId: the tier leg is unreadable, the account leg still answers.
    adapter2 = _leverage_adapter()
    _stub_trader(adapter2, SimpleNamespace(leverageInCents=3000, maxLeverage=0))

    async def _fake_send2(request, **_kwargs):  # pragma: no cover - must not run
        raise AssertionError("no leverageId means no tier request")

    adapter2._send_request_with_refresh_retry = _fake_send2
    assert asyncio.run(adapter2.get_max_leverage("EURUSD")) == pytest.approx(30.0)

    # Neither side readable -> None.
    adapter3 = _leverage_adapter()
    _stub_trader(adapter3, RuntimeError("trader request failed"))

    async def _fake_send3(request, **_kwargs):  # pragma: no cover - must not run
        raise AssertionError("no leverageId means no tier request")

    adapter3._send_request_with_refresh_retry = _fake_send3
    assert asyncio.run(adapter3.get_max_leverage("EURUSD")) is None


def test_get_max_leverage_ignores_unset_or_garbage_trader_fields() -> None:
    """Unset (0) or non-numeric trader leverage fields are not a ceiling."""
    adapter = _leverage_adapter()
    adapter._symbol_leverage_ids["EURUSD"] = 42
    _stub_trader(adapter, SimpleNamespace(leverageInCents=0, maxLeverage="not-a-number"))

    async def _fake_send(request, **_kwargs):
        return _dynamic_leverage_response(20000)

    adapter._send_request_with_refresh_retry = _fake_send
    assert asyncio.run(adapter.get_max_leverage("EURUSD")) == pytest.approx(200.0)


def _symbol_by_id_response(leverage_id: int | None, symbol_id: int = 123):
    from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOASymbolByIdRes

    response = ProtoOASymbolByIdRes()
    symbol = response.symbol.add()
    symbol.symbolId = symbol_id
    symbol.digits = 5
    symbol.pipPosition = 4
    if leverage_id is not None:
        symbol.leverageId = leverage_id
    return response


def test_symbol_props_refresh_captures_and_drops_leverage_ids() -> None:
    """``_load_symbol_props_into_cache`` is the only writer of
    ``_symbol_leverage_ids``: a refresh stores the id a live symbol carries
    and drops the stale one a refreshed symbol no longer carries."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAGetDynamicLeverageByIDReq,
        ProtoOASymbolByIdReq,
    )

    adapter = _leverage_adapter()
    adapter._symbol_leverage_ids["EURUSD"] = 7  # stale id from a prior session
    sent: list[object] = []

    async def _fake_send(request, **_kwargs):
        sent.append(request)
        if isinstance(request, ProtoOASymbolByIdReq):
            # The refreshed EURUSD no longer carries a leverageId.
            return _symbol_by_id_response(leverage_id=None)
        if isinstance(request, ProtoOAGetDynamicLeverageByIDReq):
            return _dynamic_leverage_response(20000)
        raise AssertionError(f"unexpected request {type(request).__name__}")

    adapter._send_request_with_refresh_retry = _fake_send

    asyncio.run(adapter._load_symbol_props_into_cache({"EURUSD": 123}))
    assert "EURUSD" not in adapter._symbol_leverage_ids
    # The stale id is gone: the leverage lookup must not fire a request.
    assert asyncio.run(adapter.get_max_leverage("EURUSD")) is None
    assert not any(
        isinstance(request, ProtoOAGetDynamicLeverageByIDReq) for request in sent
    )

    # A refresh whose symbol carries leverageId stores it for the lookup.
    async def _fake_send_with_id(request, **_kwargs):
        if isinstance(request, ProtoOASymbolByIdReq):
            return _symbol_by_id_response(leverage_id=99)
        return _dynamic_leverage_response(20000)

    adapter._send_request_with_refresh_retry = _fake_send_with_id
    asyncio.run(adapter._load_symbol_props_into_cache({"EURUSD": 123}))
    assert adapter._symbol_leverage_ids["EURUSD"] == 99
    assert asyncio.run(adapter.get_max_leverage("EURUSD")) == pytest.approx(200.0)


def test_disconnect_clears_symbol_leverage_ids() -> None:
    adapter = _leverage_adapter()
    adapter._symbol_leverage_ids["EURUSD"] = 42
    asyncio.run(adapter.disconnect())
    assert adapter._symbol_leverage_ids == {}


# ── get_used_margin (#359) ────────────────────────────────────────────────────


def _margin_adapter() -> CTraderLiveAdapter:
    """A connected adapter with the position-status enum bound for the sum."""
    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="token",
        account_id="46736452",
    )
    adapter._connected = True
    adapter._authenticated = True
    adapter._ProtoOAPositionStatus = SimpleNamespace(POSITION_STATUS_OPEN=1)
    return adapter


def _stub_reconcile(adapter: CTraderLiveAdapter, positions: list[object]) -> None:
    async def _fake_reconcile():
        return SimpleNamespace(position=positions)

    adapter._reconcile_state = _fake_reconcile


def test_get_used_margin_sums_open_positions_in_account_currency() -> None:
    adapter = _margin_adapter()
    _stub_reconcile(
        adapter,
        [
            # usedMargin is scaled by the position's own moneyDigits.
            SimpleNamespace(positionStatus=1, usedMargin=1_000_000, moneyDigits=2),
            SimpleNamespace(positionStatus=1, usedMargin=250_000, moneyDigits=2),
            # Not OPEN: its margin is not held.
            SimpleNamespace(positionStatus=2, usedMargin=9_999_999, moneyDigits=2),
        ],
    )
    assert asyncio.run(adapter.get_used_margin()) == pytest.approx(12_500.0)


def test_get_used_margin_returns_zero_with_no_open_positions() -> None:
    adapter = _margin_adapter()
    _stub_reconcile(adapter, [])
    assert asyncio.run(adapter.get_used_margin()) == 0.0


def test_get_used_margin_returns_none_when_a_position_margin_is_unreadable() -> None:
    # A partial sum would understate used margin and overstate free margin.
    adapter = _margin_adapter()
    _stub_reconcile(
        adapter,
        [
            SimpleNamespace(positionStatus=1, usedMargin=1_000_000, moneyDigits=2),
            SimpleNamespace(positionStatus=1, usedMargin=None, moneyDigits=2),
        ],
    )
    assert asyncio.run(adapter.get_used_margin()) is None


def test_get_used_margin_returns_none_when_reconcile_fails() -> None:
    adapter = _margin_adapter()

    async def _fake_reconcile():
        raise RuntimeError("reconcile failed")

    adapter._reconcile_state = _fake_reconcile
    assert asyncio.run(adapter.get_used_margin()) is None


def test_get_used_margin_returns_none_on_negative_margin_or_digits() -> None:
    # A negative usedMargin or moneyDigits cannot scale into a trustworthy
    # figure; treating it as 0 would overstate free margin.
    adapter = _margin_adapter()
    _stub_reconcile(
        adapter,
        [SimpleNamespace(positionStatus=1, usedMargin=-1, moneyDigits=2)],
    )
    assert asyncio.run(adapter.get_used_margin()) is None

    adapter2 = _margin_adapter()
    _stub_reconcile(
        adapter2,
        [SimpleNamespace(positionStatus=1, usedMargin=1_000_000, moneyDigits=-1)],
    )
    assert asyncio.run(adapter2.get_used_margin()) is None

    adapter3 = _margin_adapter()
    _stub_reconcile(
        adapter3,
        [SimpleNamespace(positionStatus=1, usedMargin=1_000_000, moneyDigits="x")],
    )
    assert asyncio.run(adapter3.get_used_margin()) is None


# ── get_equity mark-to-market equity (#359/#347, #302) ────────────────────────
#
# ``get_balance`` stays realized (#267 - sizing reads it); the mark-to-market
# equity the pre-submit caps judge free margin against is ``get_equity``
# (#301). Realized balance alone overstates free margin while positions
# lose — the unsafe direction — so an unreadable PnL figure fails the read
# closed.


def _equity_adapter(trader: object) -> CTraderLiveAdapter:
    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="token",
        account_id="46736452",
    )
    adapter._connected = True
    adapter._authenticated = True
    _stub_trader(adapter, trader)
    return adapter


def _pnl_response(*entries: tuple[int, float], money_digits: int = 2):
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAGetPositionUnrealizedPnLRes,
    )

    response = ProtoOAGetPositionUnrealizedPnLRes()
    response.moneyDigits = money_digits
    for position_id, net_pnl in entries:
        entry = response.positionUnrealizedPnL.add()
        entry.positionId = position_id
        entry.netUnrealizedPnL = net_pnl
    return response


def _stub_pnl_send(adapter: CTraderLiveAdapter, response: object) -> None:
    async def _fake_send(request, **_kwargs):
        return response

    adapter._send_request_with_refresh_retry = _fake_send


def test_get_equity_is_balance_plus_unrealized_pnl() -> None:
    # balance 100_000.00 (10_000_000 at moneyDigits=2); a -5_000.00 and a
    # +1_500.00 unrealized leg -> equity 96_500.00.
    adapter = _equity_adapter(SimpleNamespace(balance=10_000_000, moneyDigits=2))
    _stub_pnl_send(
        adapter, _pnl_response((11, -500_000), (12, 150_000))
    )
    assert asyncio.run(adapter.get_equity()) == pytest.approx(96_500.0)


def test_get_equity_without_positions_keeps_equity_at_balance() -> None:
    adapter = _equity_adapter(SimpleNamespace(balance=10_000_000, moneyDigits=2))
    _stub_pnl_send(adapter, _pnl_response())
    assert asyncio.run(adapter.get_equity()) == pytest.approx(100_000.0)


def test_get_equity_fails_closed_when_unrealized_pnl_is_unreadable() -> None:
    adapter = _equity_adapter(SimpleNamespace(balance=10_000_000, moneyDigits=2))

    async def _fake_send(request, **_kwargs):
        raise RuntimeError("pnl endpoint down")

    adapter._send_request_with_refresh_retry = _fake_send
    with pytest.raises(RuntimeError, match="pnl endpoint down"):
        asyncio.run(adapter.get_equity())


def test_get_equity_fails_closed_on_an_unexpected_pnl_response() -> None:
    adapter = _equity_adapter(SimpleNamespace(balance=10_000_000, moneyDigits=2))
    _stub_pnl_send(adapter, object())
    with pytest.raises(RuntimeError, match="Unexpected unrealized PnL response"):
        asyncio.run(adapter.get_equity())


def test_get_equity_fails_closed_on_an_unreadable_pnl_entry(monkeypatch) -> None:
    # A non-finite netUnrealizedPnL read as 0.0 would understate a losing
    # position and overstate the free margin the caps judge against. The proto
    # field is int64, so "unreadable" is simulated by patching the response
    # class the reader isinstance-checks against.
    import ctrader_open_api.messages.OpenApiMessages_pb2 as oa_messages

    class _Res:
        pass

    response = _Res()
    response.moneyDigits = 2
    response.positionUnrealizedPnL = [SimpleNamespace(netUnrealizedPnL=None)]
    monkeypatch.setattr(
        oa_messages, "ProtoOAGetPositionUnrealizedPnLRes", _Res
    )
    adapter = _equity_adapter(SimpleNamespace(balance=10_000_000, moneyDigits=2))
    _stub_pnl_send(adapter, response)
    with pytest.raises(MoneyParseError, match="unreadable money value"):
        asyncio.run(adapter.get_equity())

# ── Money fields fail closed (#280) ──────────────────────────────────────────
#
# Broker volume, prices, balances and commissions used to parse through a
# ``default=0.0`` coercion, so an unreadable value was stored or reported as
# zero. They now go through ``shared.money`` and raise on garbage.


def test_broker_volume_to_qty_raises_on_an_unreadable_volume() -> None:
    from live_runner.ctrader_adapter import _broker_volume_to_qty

    with pytest.raises(ValueError, match="unreadable money value"):
        _broker_volume_to_qty("junk")


def test_deal_commission_raises_on_an_unreadable_commission() -> None:
    from live_runner.ctrader_adapter import _deal_commission

    # A garbage commission must not be stored as the known-zero fee.
    with pytest.raises(ValueError, match="unreadable money value"):
        _deal_commission(SimpleNamespace(commission="junk"))


def _trader_balance_adapter(trader):
    """A cTrader adapter whose trader lookup returns ``trader``."""
    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="46736452"
    )
    adapter._connected = True
    adapter._authenticated = True

    class _TraderReq:
        def __init__(self) -> None:
            self.ctidTraderAccountId = 0

    adapter._ProtoOATraderReq = _TraderReq
    adapter._ProtoOATraderRes = type("_TraderRes", (), {})
    response = adapter._ProtoOATraderRes()
    response.trader = trader

    async def _send_response(_request, **_kwargs):
        return response

    adapter._send_request = _send_response
    return adapter


def test_get_balance_raises_on_an_unreadable_balance() -> None:
    adapter = _trader_balance_adapter(
        SimpleNamespace(moneyDigits=2, balance="junk")
    )

    with pytest.raises(ValueError, match="unreadable money value"):
        asyncio.run(adapter.get_balance())


def test_get_balance_raises_on_an_unreadable_equity() -> None:
    adapter = _trader_balance_adapter(
        SimpleNamespace(moneyDigits=2, balance=123_456, equity="junk")
    )

    with pytest.raises(ValueError, match="unreadable money value"):
        asyncio.run(adapter.get_balance())


def test_get_balance_uses_balance_when_equity_is_absent() -> None:
    adapter = _trader_balance_adapter(SimpleNamespace(moneyDigits=2, balance=123_456))

    balance, equity = asyncio.run(adapter.get_balance())

    assert balance == pytest.approx(1_234.56)
    assert equity == pytest.approx(1_234.56)


def _positions_adapter(positions):
    """A cTrader adapter whose open-position fetch returns ``positions``."""
    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="46736452"
    )
    adapter._connected = True
    adapter._authenticated = True
    adapter._ProtoOATradeSide = SimpleNamespace(SELL=1)
    adapter._symbol_name_to_id = {"EURUSD": 1}

    async def _fetch_open_positions():
        return positions

    adapter._fetch_open_positions = _fetch_open_positions
    return adapter


def _open_position(*, volume=5000, price=1.085, position_id=7):
    return SimpleNamespace(
        positionId=position_id,
        price=price,
        tradeData=SimpleNamespace(symbolId=1, volume=volume, tradeSide=0),
    )


def test_get_positions_raises_on_an_unreadable_volume() -> None:
    adapter = _positions_adapter([_open_position(volume="junk")])

    with pytest.raises(ValueError, match="unreadable money value"):
        asyncio.run(adapter.get_positions())


def test_get_positions_raises_on_an_unreadable_entry_price() -> None:
    adapter = _positions_adapter([_open_position(price="junk")])

    with pytest.raises(ValueError, match="unreadable money value"):
        asyncio.run(adapter.get_positions())


def test_close_all_positions_reports_an_unreadable_volume_as_unidentified() -> None:
    """A flatten must not read a garbage volume as zero and skip the position."""
    adapter = _positions_adapter([_open_position(volume="junk", position_id=7)])

    outcome = asyncio.run(adapter.close_all_positions())

    assert outcome.unidentified == ("position:7:volume",)
    assert outcome.complete is False


# ─── get_equity: equity must include open-position unrealized P&L (#301) ──────
#
# The loss breaker reads ``get_equity`` - a SEPARATE path from ``get_balance``
# (#267 decision: sizing stays on realized balance, so ``get_balance`` must
# not start carrying unrealized P&L). ProtoOATrader has no equity field, so
# equity = balance + net unrealized P&L from
# ProtoOAGetPositionUnrealizedPnL. Measuring only balance would hide an open
# losing position until it closes.


def _proto_classes():
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAGetPositionUnrealizedPnLReq,
        ProtoOAGetPositionUnrealizedPnLRes,
        ProtoOATraderReq,
        ProtoOATraderRes,
    )
    return (
        ProtoOATraderReq,
        ProtoOATraderRes,
        ProtoOAGetPositionUnrealizedPnLReq,
        ProtoOAGetPositionUnrealizedPnLRes,
    )


def _trader_res(trader_res_cls, *, balance: int, money_digits: int):
    res = trader_res_cls()
    res.ctidTraderAccountId = 12345
    trader = res.trader
    trader.balance = balance
    trader.moneyDigits = money_digits
    return res


def _pnl_res(pnl_res_cls, *, money_digits: int, pnl_minor: int):
    res = pnl_res_cls()
    res.ctidTraderAccountId = 12345
    res.moneyDigits = money_digits
    entry = res.positionUnrealizedPnL.add()
    entry.positionId = 777
    entry.grossUnrealizedPnL = pnl_minor
    entry.netUnrealizedPnL = pnl_minor
    return res


def _wire_balance_and_equity(adapter, trader_res, pnl_res, *, pnl_fails=False):
    trader_req_cls, trader_res_cls, pnl_req_cls, _pnl_res_cls = _proto_classes()
    adapter._ProtoOATraderReq = trader_req_cls
    adapter._ProtoOATraderRes = trader_res_cls

    calls = []

    async def _send(request, **kwargs):
        calls.append(request)
        if isinstance(request, pnl_req_cls):
            if pnl_fails:
                raise RuntimeError("pnl endpoint down")
            return pnl_res
        if isinstance(request, trader_req_cls):
            return trader_res
        raise AssertionError(f"unexpected request {type(request)}")

    adapter._send_request_with_refresh_retry = _send
    return calls


def _connected_adapter():
    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="46736452"
    )
    adapter._connected = True
    adapter._authenticated = True
    return adapter


def test_get_equity_includes_net_unrealized_pnl():
    adapter = _connected_adapter()
    _, _, _, pnl_res_cls = _proto_classes()
    _, trader_res_cls, _, _ = _proto_classes()
    _wire_balance_and_equity(
        adapter,
        _trader_res(trader_res_cls, balance=10_000_000, money_digits=2),
        _pnl_res(pnl_res_cls, money_digits=2, pnl_minor=-300_000),
    )
    equity = asyncio.run(adapter.get_equity())
    # balance 100_000.00 + (-3_000.00) unrealized = equity 97_000.00
    assert equity == pytest.approx(97_000.0)


def test_get_balance_keeps_realized_balance_semantics():
    """Sizing reads ``get_balance``: its equity slot must NOT gain unrealized
    P&L (#267 - sizing stays on realized balance), and it must not even ask
    the broker for it."""
    adapter = _connected_adapter()
    _, _, _, pnl_res_cls = _proto_classes()
    _, trader_res_cls, _, _ = _proto_classes()
    calls = _wire_balance_and_equity(
        adapter,
        _trader_res(trader_res_cls, balance=10_000_000, money_digits=2),
        _pnl_res(pnl_res_cls, money_digits=2, pnl_minor=-300_000),
    )
    balance, equity = asyncio.run(adapter.get_balance())
    assert balance == pytest.approx(100_000.0)
    assert equity == pytest.approx(100_000.0)
    pnl_req_cls = _proto_classes()[2]
    assert not any(isinstance(call, pnl_req_cls) for call in calls)


def test_get_equity_uses_trader_digits_when_pnl_digits_unset():
    adapter = _connected_adapter()
    _, _, _, pnl_res_cls = _proto_classes()
    _, trader_res_cls, _, _ = _proto_classes()
    _wire_balance_and_equity(
        adapter,
        _trader_res(trader_res_cls, balance=5_000_000, money_digits=2),
        _pnl_res(pnl_res_cls, money_digits=0, pnl_minor=-100_000),
    )
    equity = asyncio.run(adapter.get_equity())
    # pnl moneyDigits unset (0) -> falls back to trader digits (2): -1_000.00
    assert equity == pytest.approx(49_000.0)


def test_get_equity_fails_closed_when_pnl_request_fails():
    adapter = _connected_adapter()
    _, _, _, pnl_res_cls = _proto_classes()
    _, trader_res_cls, _, _ = _proto_classes()
    _wire_balance_and_equity(
        adapter,
        _trader_res(trader_res_cls, balance=5_000_000, money_digits=2),
        _pnl_res(pnl_res_cls, money_digits=2, pnl_minor=0),
        pnl_fails=True,
    )
    with pytest.raises(RuntimeError, match="pnl endpoint down"):
        asyncio.run(adapter.get_equity())


def test_get_equity_sums_net_not_gross_across_multiple_positions():
    """Two open positions whose gross and net unrealized P&L differ (swap /
    accrued commission): the breaker must sum ``netUnrealizedPnL`` - the
    figure equity actually carries - never gross."""
    adapter = _connected_adapter()
    trader_req_cls, trader_res_cls, pnl_req_cls, pnl_res_cls = _proto_classes()
    adapter._ProtoOATraderReq = trader_req_cls
    adapter._ProtoOATraderRes = trader_res_cls

    pnl_res = pnl_res_cls()
    pnl_res.ctidTraderAccountId = 12345
    pnl_res.moneyDigits = 2
    for position_id, gross, net in ((1, -50_000, -60_000), (2, 20_000, 15_000)):
        entry = pnl_res.positionUnrealizedPnL.add()
        entry.positionId = position_id
        entry.grossUnrealizedPnL = gross
        entry.netUnrealizedPnL = net

    async def _send(request, **kwargs):
        if isinstance(request, pnl_req_cls):
            return pnl_res
        if isinstance(request, trader_req_cls):
            return _trader_res(trader_res_cls, balance=10_000_000, money_digits=2)
        raise AssertionError(f"unexpected request {type(request)}")

    adapter._send_request_with_refresh_retry = _send
    # net: -600.00 + 150.00 = -450.00 -> equity 99_550.00 (gross would be -300.00)
    assert asyncio.run(adapter.get_equity()) == pytest.approx(99_550.0)


def test_get_equity_propagates_ctrader_api_error():
    """The CTraderApiError branch of the unrealized-PnL fetch: a non-terminal
    API error propagates so the breaker fails closed, never reads as 0."""
    adapter = _connected_adapter()
    trader_req_cls, trader_res_cls, pnl_req_cls, _pnl_res_cls = _proto_classes()
    adapter._ProtoOATraderReq = trader_req_cls
    adapter._ProtoOATraderRes = trader_res_cls

    async def _send(request, **kwargs):
        if isinstance(request, pnl_req_cls):
            raise CTraderApiError("CH_SERVER_ERROR", "pnl endpoint down")
        if isinstance(request, trader_req_cls):
            return _trader_res(trader_res_cls, balance=5_000_000, money_digits=2)
        raise AssertionError(f"unexpected request {type(request)}")

    adapter._send_request_with_refresh_retry = _send
    with pytest.raises(CTraderApiError):
        asyncio.run(adapter.get_equity())


def test_get_equity_trusts_a_trader_equity_field_when_present():
    """A trader payload that carries its own equity field is used as-is (it is
    trusted to include unrealized P&L); the P&L endpoint is not consulted."""
    adapter = _connected_adapter()

    async def _fetch_trader():
        return SimpleNamespace(balance=5_000_000, equity=5_500_000, moneyDigits=2)

    adapter._fetch_trader = _fetch_trader
    assert asyncio.run(adapter.get_equity()) == pytest.approx(55_000.0)
    balance, equity = asyncio.run(adapter.get_balance())
    assert (balance, equity) == (pytest.approx(50_000.0), pytest.approx(55_000.0))


def test_get_equity_raises_on_an_unreadable_balance() -> None:
    """A garbage ``balance`` must fail closed: ``_to_float`` used to read it
    as 0.0, which the loss breaker would have seen as a total loss - or, on
    the flip side, garbage that parsed to a large number as fake equity."""
    adapter = _connected_adapter()

    async def _fetch_trader():
        return SimpleNamespace(balance="junk", moneyDigits=2)

    adapter._fetch_trader = _fetch_trader
    with pytest.raises(MoneyParseError, match="unreadable money value"):
        asyncio.run(adapter.get_equity())


def test_get_equity_raises_on_an_unreadable_equity_field() -> None:
    """A trader payload whose own ``equity`` field is garbage raises through
    ``parse_optional`` rather than falling back or reading as 0."""
    adapter = _connected_adapter()

    async def _fetch_trader():
        return SimpleNamespace(balance=5_000_000, equity="junk", moneyDigits=2)

    adapter._fetch_trader = _fetch_trader
    with pytest.raises(MoneyParseError, match="unreadable money value"):
        asyncio.run(adapter.get_equity())


def test_get_equity_raises_on_an_unreadable_net_unrealized_pnl(monkeypatch) -> None:
    """A position-P&L row whose ``netUnrealizedPnL`` is not readable money is
    unreadable, not "no unrealized loss": the sum must raise."""
    import ctrader_open_api.messages.OpenApiMessages_pb2 as pb2

    class _PnlReq:
        def __init__(self) -> None:
            self.ctidTraderAccountId = 0

    class _PnlRes:
        moneyDigits = 2
        positionUnrealizedPnL = [SimpleNamespace(netUnrealizedPnL="junk")]

    # The proto field is int64 and cannot itself hold garbage; patch the
    # message classes the fetch imports so the row carries an unreadable
    # value the way a malformed broker payload could.
    monkeypatch.setattr(pb2, "ProtoOAGetPositionUnrealizedPnLReq", _PnlReq)
    monkeypatch.setattr(pb2, "ProtoOAGetPositionUnrealizedPnLRes", _PnlRes)

    adapter = _connected_adapter()

    async def _fetch_trader():
        return SimpleNamespace(balance=5_000_000, moneyDigits=2)

    adapter._fetch_trader = _fetch_trader

    async def _send(request, **kwargs):
        if isinstance(request, _PnlReq):
            return _PnlRes()
        raise AssertionError(f"unexpected request {type(request)}")

    adapter._send_request_with_refresh_retry = _send
    with pytest.raises(MoneyParseError, match="unreadable money value"):
        asyncio.run(adapter.get_equity())


# ── #382: resolve_exit_position_target ────────────────────────────────────────


def _resolver_adapter() -> CTraderLiveAdapter:
    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="token",
        account_id="46736452",
    )
    adapter._position_ids_by_symbol = {"EURUSD": (10, 11)}
    # These tests exercise the order-list opener check, which is the
    # not-proven-hedged path: pin the account type so ``account_type`` never
    # reaches for the broker (an unstubbed ``_fetch_trader`` would try to
    # connect). Tests that need hedged/unreadable override this.
    adapter._account_type = "netted"
    return adapter


def _position_orders(*orders: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(order=list(orders))


def _position_order(
    order_id: int, client_order_id: str = "", *, closing: bool = False
) -> SimpleNamespace:
    return SimpleNamespace(
        orderId=order_id,
        clientOrderId=client_order_id,
        closingOrder=closing,
    )


def _stub_resolver(
    monkeypatch: pytest.MonkeyPatch,
    adapter: CTraderLiveAdapter,
    orders_by_position: dict[int, object],
) -> list[int]:
    """Fake ``_fetch_position_orders`` + ``_signal_id_for_position_order``.

    ``_signal_id_for_position_order`` returns the order's clientOrderId when
    it is a UUID-shaped signal id, else None - enough to drive the matcher.
    Returns the list of fetched position ids so tests can assert caching.
    """
    import uuid

    fetched: list[int] = []

    async def _fetch(position_id: int, **_kwargs):
        fetched.append(int(position_id))
        return orders_by_position.get(int(position_id))

    async def _signal_id(order):
        candidate = str(getattr(order, "clientOrderId", "") or "")
        try:
            uuid.UUID(candidate)
        except (ValueError, AttributeError, TypeError):
            return None
        return candidate

    monkeypatch.setattr(adapter, "_fetch_position_orders", _fetch)
    monkeypatch.setattr(adapter, "_signal_id_for_position_order", _signal_id)
    return fetched


def test_resolve_exit_position_target_single_match(monkeypatch) -> None:
    import uuid as _uuid

    wanted = str(_uuid.uuid4())
    adapter = _resolver_adapter()
    _stub_resolver(
        monkeypatch,
        adapter,
        {
            10: _position_orders(_position_order(100, wanted)),
            11: _position_orders(_position_order(101, str(_uuid.uuid4()))),
        },
    )

    assert asyncio.run(
        adapter.resolve_exit_position_target("EURUSD", wanted)
    ) == 10


def test_resolve_exit_position_target_no_match_returns_none(monkeypatch) -> None:
    adapter = _resolver_adapter()
    _stub_resolver(
        monkeypatch,
        adapter,
        {
            10: _position_orders(_position_order(100, "not-a-uuid")),
            11: _position_orders(_position_order(101, "also-not")),
        },
    )

    assert asyncio.run(
        adapter.resolve_exit_position_target("EURUSD", "missing")
    ) is None


def test_resolve_exit_position_target_two_matches_raise(monkeypatch) -> None:
    import uuid as _uuid

    wanted = str(_uuid.uuid4())
    adapter = _resolver_adapter()
    _stub_resolver(
        monkeypatch,
        adapter,
        {
            10: _position_orders(_position_order(100, wanted)),
            11: _position_orders(_position_order(101, wanted)),
        },
    )

    with pytest.raises(ValueError, match="several open positions"):
        asyncio.run(adapter.resolve_exit_position_target("EURUSD", wanted))


def test_resolve_exit_position_target_unreadable_raises(monkeypatch) -> None:
    adapter = _resolver_adapter()
    _stub_resolver(monkeypatch, adapter, {10: None, 11: _position_orders()})

    with pytest.raises(ValueError, match="unreadable"):
        asyncio.run(adapter.resolve_exit_position_target("EURUSD", "wanted"))


def test_resolve_exit_position_target_skips_closing_orders(monkeypatch) -> None:
    import uuid as _uuid

    wanted = str(_uuid.uuid4())
    adapter = _resolver_adapter()
    _stub_resolver(
        monkeypatch,
        adapter,
        {
            10: _position_orders(_position_order(100, wanted, closing=True)),
            11: _position_orders(_position_order(101, str(_uuid.uuid4()))),
        },
    )

    assert asyncio.run(
        adapter.resolve_exit_position_target("EURUSD", wanted)
    ) is None


def test_resolve_exit_position_target_caches_position_reads(monkeypatch) -> None:
    """#382: the per-lot fan-out resolves every exit inside the account lock;
    the position order lists are immutable opening-order reads, so repeats
    within the TTL must not cost one broker call per position per exit."""
    import uuid as _uuid

    wanted = str(_uuid.uuid4())
    adapter = _resolver_adapter()
    fetched = _stub_resolver(
        monkeypatch,
        adapter,
        {10: _position_orders(_position_order(100, wanted)), 11: _position_orders()},
    )

    first = asyncio.run(adapter.resolve_exit_position_target("EURUSD", wanted))
    second = asyncio.run(adapter.resolve_exit_position_target("EURUSD", wanted))

    assert first == second == 10
    assert fetched == [10, 11]


# ── #382 maintainer decision: netted-account safety ──────────────────────────
#
# On a netted cTrader book several entries merge into ONE position. The exit
# resolver may pin a lot to a position only when that position's opening
# orders belong exclusively to the lot's entry signal, and a cached order
# read may never be that proof while the position's volume has moved.


def test_resolve_exit_position_target_shared_position_returns_none(monkeypatch) -> None:
    """P1: a netted position with openers A and B resolves for NEITHER -
    matching it for one lot would let a broker-sized full exit close the
    sibling's quantity too."""
    import uuid as _uuid

    a, b = str(_uuid.uuid4()), str(_uuid.uuid4())
    adapter = _resolver_adapter()
    adapter._position_ids_by_symbol = {"EURUSD": (10,)}
    _stub_resolver(
        monkeypatch,
        adapter,
        {10: _position_orders(_position_order(100, a), _position_order(101, b))},
    )

    assert asyncio.run(adapter.resolve_exit_position_target("EURUSD", a)) is None
    assert asyncio.run(adapter.resolve_exit_position_target("EURUSD", b)) is None


def test_resolve_exit_position_target_unattributed_opener_blocks(monkeypatch) -> None:
    """An opening order that resolves to no signal (manual, foreign, or an
    exit) still counts as an opener: the position is not exclusively the
    wanted entry's."""
    import uuid as _uuid

    wanted = str(_uuid.uuid4())
    adapter = _resolver_adapter()
    adapter._position_ids_by_symbol = {"EURUSD": (10,)}
    _stub_resolver(
        monkeypatch,
        adapter,
        {
            10: _position_orders(
                _position_order(100, wanted), _position_order(101, "manual-order")
            )
        },
    )

    assert asyncio.run(adapter.resolve_exit_position_target("EURUSD", wanted)) is None


def test_resolve_exit_position_target_scale_in_same_signal_still_matches(
    monkeypatch,
) -> None:
    """Two opening orders of the SAME entry signal are one lot's scale-in,
    not a shared position: the exclusivity set stays ``{wanted}``."""
    import uuid as _uuid

    wanted = str(_uuid.uuid4())
    adapter = _resolver_adapter()
    adapter._position_ids_by_symbol = {"EURUSD": (10,)}
    _stub_resolver(
        monkeypatch,
        adapter,
        {
            10: _position_orders(
                _position_order(100, wanted), _position_order(101, wanted)
            )
        },
    )

    assert asyncio.run(adapter.resolve_exit_position_target("EURUSD", wanted)) == 10


def test_resolve_exit_position_target_cache_refetches_on_volume_change(
    monkeypatch,
) -> None:
    """P3: a cached order list may never prove exclusivity from a stale
    read. Position 10 cached with opener A only; B's order then nets in and
    the volume moves - the next resolve must refetch and see the shared
    position, not pin lot A to it."""
    import uuid as _uuid

    a, b = str(_uuid.uuid4()), str(_uuid.uuid4())
    adapter = _resolver_adapter()
    adapter._position_ids_by_symbol = {"EURUSD": (10,)}
    adapter._position_volumes = {10: 500}
    orders_by_position = {10: _position_orders(_position_order(100, a))}
    fetched = _stub_resolver(monkeypatch, adapter, orders_by_position)

    assert asyncio.run(adapter.resolve_exit_position_target("EURUSD", a)) == 10
    assert fetched == [10]

    # B's entry nets into position 10: the broker volume moves, so the
    # cached [A]-only order list can no longer prove exclusivity.
    orders_by_position[10] = _position_orders(
        _position_order(100, a), _position_order(101, b)
    )
    adapter._position_volumes = {10: 800}

    assert asyncio.run(adapter.resolve_exit_position_target("EURUSD", a)) is None
    assert asyncio.run(adapter.resolve_exit_position_target("EURUSD", b)) is None
    assert fetched == [10, 10]


def test_resolve_exit_position_target_cache_hit_requires_matching_volume(
    monkeypatch,
) -> None:
    """The volume check is the invalidation, not a fetch-everything
    regression: an unchanged volume still reuses the cached read."""
    import uuid as _uuid

    wanted = str(_uuid.uuid4())
    adapter = _resolver_adapter()
    adapter._position_ids_by_symbol = {"EURUSD": (10,)}
    adapter._position_volumes = {10: 500}
    fetched = _stub_resolver(
        monkeypatch,
        adapter,
        {10: _position_orders(_position_order(100, wanted))},
    )

    first = asyncio.run(adapter.resolve_exit_position_target("EURUSD", wanted))
    second = asyncio.run(adapter.resolve_exit_position_target("EURUSD", wanted))

    assert first == second == 10
    assert fetched == [10]


def test_position_orders_cache_expired_ttl_refetches(monkeypatch) -> None:
    """A cache entry older than the TTL is refetched even at unchanged
    volume."""
    import uuid as _uuid

    wanted = str(_uuid.uuid4())
    adapter = _resolver_adapter()
    adapter._position_ids_by_symbol = {"EURUSD": (10,)}
    adapter._position_volumes = {10: 500}
    orders = _position_orders(_position_order(100, wanted))
    fetched = _stub_resolver(monkeypatch, adapter, {10: orders})
    adapter._position_orders_cache[10] = (
        time.monotonic() - adapter._POSITION_ORDERS_CACHE_TTL_SECONDS - 1.0,
        orders,
        500,
        None,
    )

    assert asyncio.run(adapter.resolve_exit_position_target("EURUSD", wanted)) == 10
    assert fetched == [10]


def test_position_orders_cache_does_not_pin_unreadable_reads(monkeypatch) -> None:
    """A ``None`` (unreadable) read is never cached: the next call fetches
    again rather than replaying the failure or a stale success."""
    adapter = _resolver_adapter()
    adapter._position_ids_by_symbol = {"EURUSD": (10,)}
    calls = {"n": 0}

    async def _fetch(position_id: int, **_kwargs):
        calls["n"] += 1
        return None

    monkeypatch.setattr(adapter, "_fetch_position_orders", _fetch)

    with pytest.raises(ValueError, match="unreadable"):
        asyncio.run(adapter.resolve_exit_position_target("EURUSD", "wanted"))
    with pytest.raises(ValueError, match="unreadable"):
        asyncio.run(adapter.resolve_exit_position_target("EURUSD", "wanted"))
    assert calls["n"] == 2
    assert 10 not in adapter._position_orders_cache


def test_resolve_exit_position_target_reads_orders_in_the_open_window(
    monkeypatch,
) -> None:
    """The resolver's order-list read is anchored at the position's own
    ``tradeData.openTimestamp`` (the ``_position_open_ms`` book map), the same
    window ``resolve_owned_positions`` computes: the broker-default "recent"
    list can miss a months-old opener, which reads as no-opening-order - a
    false ``position_lot_missing`` on the reconciliation pass for exactly the
    oldest legacy lots."""
    import uuid as _uuid

    from live_runner.reconciliation.ctrader_scan import (
        BROKER_CLOSE_RECONCILE_OPEN_MARGIN_MS,
    )

    wanted = str(_uuid.uuid4())
    open_ms = 1_700_000_000_000
    adapter = _resolver_adapter()
    adapter._position_ids_by_symbol = {"EURUSD": (10,)}
    adapter._position_open_ms[10] = open_ms
    calls: list[tuple[int, object]] = []

    async def _orders(position_id: int, *, order_window=None):
        calls.append((int(position_id), order_window))
        return object()

    async def _openers(orders):
        return {wanted}

    monkeypatch.setattr(adapter, "_position_orders_for_exit_target", _orders)
    monkeypatch.setattr(adapter, "_position_opener_identities", _openers)

    assert asyncio.run(adapter.resolve_exit_position_target("EURUSD", wanted)) == 10
    assert len(calls) == 1
    position_id, window = calls[0]
    assert position_id == 10
    assert window is not None
    assert window[0] == open_ms - BROKER_CLOSE_RECONCILE_OPEN_MARGIN_MS
    assert window[1] >= window[0]


def test_resolve_exit_position_target_without_open_ms_keeps_default_window(
    monkeypatch,
) -> None:
    """A position whose open timestamp the book map never recorded falls
    back to the broker-default window (``None``), exactly as before."""
    import uuid as _uuid

    wanted = str(_uuid.uuid4())
    adapter = _resolver_adapter()
    adapter._position_ids_by_symbol = {"EURUSD": (10,)}
    calls: list[object] = []

    async def _orders(position_id: int, *, order_window=None):
        calls.append(order_window)
        return object()

    async def _openers(orders):
        return {wanted}

    monkeypatch.setattr(adapter, "_position_orders_for_exit_target", _orders)
    monkeypatch.setattr(adapter, "_position_opener_identities", _openers)

    assert asyncio.run(adapter.resolve_exit_position_target("EURUSD", wanted)) == 10
    assert calls == [None]


def test_an_unreadable_open_timestamp_warns_once_per_position(caplog) -> None:
    """A position whose ``tradeData.openTimestamp`` the book map never recorded
    can never heal, so its warning fires ONCE per position per process: the
    resolver runs once per reconciliation pass, and warning every pass would
    bury the one line an operator needs among repeats."""
    import logging

    adapter = _resolver_adapter()
    marker = "has no readable tradeData.openTimestamp"

    with caplog.at_level(logging.WARNING, logger="live-runner"):
        for _ in range(3):
            assert adapter._order_window_for_open_ms(10, None) is None
        # A DIFFERENT position is a different warning: the set is per position.
        assert adapter._order_window_for_open_ms(11, None) is None
        warnings = [
            record
            for record in caplog.records
            if marker in record.getMessage()
        ]

    assert len(warnings) == 2
    assert adapter._unreadable_open_ts_warned == {10, 11}


def test_get_positions_records_open_timestamps_for_the_resolver_window() -> None:
    """``get_positions`` carries each position's ``tradeData.openTimestamp``
    into ``_position_open_ms`` so the exit-target resolver can anchor its
    order window; an unreadable timestamp is simply absent."""
    adapter = _positions_adapter(
        [
            _open_position(position_id=7, volume=5000),
            _open_position(position_id=8, volume=5000),
        ]
    )
    positions = adapter._fetch_open_positions

    async def _fetch():
        book = await positions()
        book[0].tradeData.openTimestamp = 1_700_000_000_000
        book[1].tradeData.openTimestamp = "junk"
        return book

    adapter._fetch_open_positions = _fetch

    rows = asyncio.run(adapter.get_positions())

    assert adapter._position_open_ms == {7: 1_700_000_000_000}
    # The row carries it too: reconciliation ages a position by it (#662).
    assert rows[0]["open_ms"] == 1_700_000_000_000
    assert "open_ms" not in rows[1]


def test_account_type_maps_proto_values_and_caches(monkeypatch) -> None:
    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="token",
        account_id="46736452",
    )
    reads = {"n": 0}

    async def _fetch_trader():
        reads["n"] += 1
        return SimpleNamespace(accountType=1)  # ProtoOAAccountType.NETTED

    adapter._fetch_trader = _fetch_trader

    assert asyncio.run(adapter.account_type()) == "netted"
    assert asyncio.run(adapter.account_type()) == "netted"
    assert reads["n"] == 1


def test_account_type_unreadable_is_none_and_negatively_cached(monkeypatch) -> None:
    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="token",
        account_id="46736452",
    )
    outcomes = [RuntimeError("trader down"), SimpleNamespace(accountType=0)]
    reads = {"n": 0}

    async def _fetch_trader():
        reads["n"] += 1
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    adapter._fetch_trader = _fetch_trader

    assert asyncio.run(adapter.account_type()) is None
    # The failure is negatively cached for the retry window: an unreachable
    # broker must not cost a request timeout on every runner pass.
    assert asyncio.run(adapter.account_type()) is None
    assert reads["n"] == 1
    # Once the window lapses the next read retries and can still prove the
    # type - "unknown" is never pinned permanently.
    adapter._account_type_unreadable_at = (
        time.monotonic() - _ACCOUNT_TYPE_RETRY_SECONDS - 1.0
    )
    assert asyncio.run(adapter.account_type()) == "hedged"


def test_account_type_unset_proto_field_is_none_not_hedged() -> None:
    """A ``ProtoOATrader`` without ``accountType`` must not read as hedged.

    The field is proto2 ``optional`` with ``[default = HEDGED]``: ``getattr``
    returns 0 and ``HasField`` is False, so only the presence check proves
    the broker stated a type (#382 fail-open hole).
    """
    from ctrader_open_api.messages import OpenApiModelMessages_pb2 as m

    adapter = CTraderLiveAdapter.__new__(CTraderLiveAdapter)
    adapter._account_type = None
    adapter._account_type_unreadable_at = None

    async def _fetch_trader():
        return m.ProtoOATrader()

    adapter._fetch_trader = _fetch_trader
    assert asyncio.run(adapter.account_type()) is None


def test_account_type_set_proto_field_maps() -> None:
    from ctrader_open_api.messages import OpenApiModelMessages_pb2 as m

    adapter = CTraderLiveAdapter.__new__(CTraderLiveAdapter)
    adapter._account_type = None
    adapter._account_type_unreadable_at = None
    trader = m.ProtoOATrader()
    trader.accountType = 1  # ProtoOAAccountType.NETTED

    async def _fetch_trader():
        return trader

    adapter._fetch_trader = _fetch_trader
    assert asyncio.run(adapter.account_type()) == "netted"


def test_account_type_unknown_value_is_none() -> None:
    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="token",
        account_id="46736452",
    )

    async def _fetch_trader():
        return SimpleNamespace(accountType=99)

    adapter._fetch_trader = _fetch_trader
    assert asyncio.run(adapter.account_type()) is None


# ── #382: cancel_orders adapter-level pins ───────────────────────────────────
#
# The runner-level tests only stub ``cancel_orders``; these pin the broker
# side. The order-type gate is what keeps a position's attached
# ``STOP_LOSS_TAKE_PROFIT`` protection out of the cancellable set - losing it
# would let a strategy exit cancel a live position's stop.


def _cancel_test_adapter(monkeypatch, orders: list[SimpleNamespace]):
    adapter = CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="token",
        account_id="46736452",
    )
    adapter._ProtoOAOrderType = SimpleNamespace(
        LIMIT=1,
        STOP=2,
        STOP_LIMIT=3,
        MARKET=4,
        STOP_LOSS_TAKE_PROFIT=5,
    )
    adapter._ProtoOAOrderStatus = SimpleNamespace(
        ORDER_STATUS_ACCEPTED=1, ORDER_STATUS_FILLED=2
    )
    adapter._symbol_name_to_id = {"EURUSD": 100, "GBPUSD": 200}

    async def _reconcile():
        return SimpleNamespace(order=list(orders), position=[])

    adapter._reconcile_state = _reconcile
    cancelled: list[int] = []

    async def _cancel(order_id: int) -> None:
        cancelled.append(int(order_id))

    adapter._cancel_order_id = _cancel
    # The grouped cancel verifies an id-only match by resolving the order id
    # back to a signal on this account; echoing the id itself keeps it inside
    # the deployment's ref set, which is what a persisted own-order looks like.
    monkeypatch.setattr(
        "live_runner.ctrader_adapter.find_live_signal_id_by_broker_order_id",
        lambda _account_id, broker_order_id: str(broker_order_id),
    )
    return adapter, cancelled


def _book_order(
    order_id: int,
    *,
    order_type: int = 1,
    symbol_id: int = 100,
    status: int = 1,
    client_order_id: str = "",
) -> SimpleNamespace:
    return SimpleNamespace(
        orderId=order_id,
        clientOrderId=client_order_id,
        orderType=order_type,
        orderStatus=status,
        tradeData=SimpleNamespace(symbolId=symbol_id),
        positionId=0,
        closingOrder=False,
    )


def test_cancel_orders_cancels_matching_limit_and_stop_on_symbol(monkeypatch) -> None:
    adapter, cancelled = _cancel_test_adapter(
        monkeypatch,
        [
            _book_order(1, order_type=1),
            _book_order(2, order_type=2, client_order_id="sig-2"),
        ]
    )

    outcome = asyncio.run(adapter.cancel_orders({"1", "sig-2"}, symbol="EURUSD"))

    assert sorted(cancelled) == [1, 2]
    assert outcome.completed == 2
    assert outcome.unidentified == ()
    assert outcome.failed == ()


def test_cancel_orders_never_touches_position_protections(monkeypatch) -> None:
    """A ref colliding with an attached SL/TP protection must not cancel it
    and must not report it either: protections are position risk controls,
    never a ref target - the orphaned-protection sweep owns them."""
    adapter, cancelled = _cancel_test_adapter(
        monkeypatch,
        [
            _book_order(7, order_type=5, client_order_id="entry-sig"),
            _book_order(8, order_type=1),
        ]
    )

    outcome = asyncio.run(adapter.cancel_orders({"entry-sig"}, symbol="EURUSD"))

    assert cancelled == []
    assert outcome.completed == 0
    assert outcome.unknown == ()
    assert outcome.complete is True


def test_cancel_orders_reports_a_matched_working_market_order(monkeypatch) -> None:
    """A MARKET entry can rest with a partial fill; a ref naming it must not
    read complete just because MARKET orders are not cancellable."""
    adapter, cancelled = _cancel_test_adapter(
        monkeypatch,
        [
            _book_order(4, order_type=4, client_order_id="mkt-sig"),
            _book_order(5, order_type=4, status=2, client_order_id="dead-sig"),
        ]
    )

    outcome = asyncio.run(adapter.cancel_orders({"mkt-sig", "dead-sig"}, symbol="EURUSD"))

    assert cancelled == []
    # The filled MARKET order is dead and skipped; the working one is reported.
    assert outcome.unknown == ("order:4",)
    assert outcome.complete is False


def test_cancel_orders_leaves_other_symbols_working_and_dead_orders(monkeypatch) -> None:
    adapter, cancelled = _cancel_test_adapter(
        monkeypatch,
        [
            _book_order(1, symbol_id=200),  # GBPUSD: ref names it, wrong symbol
            _book_order(2, status=2),  # filled: not working
            _book_order(3),  # EURUSD working but no ref names it
        ]
    )

    outcome = asyncio.run(adapter.cancel_orders({"1", "2", "9"}, symbol="EURUSD"))

    assert cancelled == []
    assert outcome.completed == 0
    # The GBPUSD order is named by a ref but is not provably this symbol's to
    # cancel: it is reported, never silently skipped (#422).
    assert outcome.unidentified == ("order:1",)
    # No ref named a listed WORKING order on EURUSD (#562 B2).
    assert outcome.unmatched == ("1", "2", "9")


def test_cancel_orders_reports_only_refs_that_named_nothing_as_unmatched(
    monkeypatch,
) -> None:
    """The cancelled order's refs are not ``unmatched``; a ref naming no
    listed working order is - it may have filled before the cancel, so it
    proves no retirement (#562, Opus bundle 129 B2)."""
    adapter, cancelled = _cancel_test_adapter(
        monkeypatch, [_book_order(2, order_type=2, client_order_id="sig-2")]
    )

    outcome = asyncio.run(
        adapter.cancel_orders({"2", "sig-2", "sig-gone"}, symbol="EURUSD")
    )

    assert cancelled == [2]
    assert outcome.completed == 1
    assert outcome.unmatched == ("sig-gone",)
    assert outcome.outstanding is False


def test_a_filled_pendings_protection_echo_is_not_a_named_match(monkeypatch) -> None:
    """The pending FILLED before the cancel; its position's
    ``STOP_LOSS_TAKE_PROFIT`` order echoes the entry's clientOrderId (#519).
    The cancel acts on nothing, so every ref of the row is ``unmatched`` -
    otherwise the runner counts the filled pending as retired (#562, Opus
    bundle 130 C1)."""
    adapter, cancelled = _cancel_test_adapter(
        monkeypatch, [_book_order(7, order_type=5, client_order_id="sig-1")]
    )

    outcome = asyncio.run(adapter.cancel_orders({"sig-1", "55"}, symbol="EURUSD"))

    assert cancelled == []
    assert not outcome.outstanding
    assert set(outcome.unmatched) == {"sig-1", "55"}, outcome


def test_cancel_orders_reports_a_partially_executed_pending_as_executed(
    monkeypatch,
) -> None:
    """A pending with executed volume is cancelled (its remainder) but it is
    not a fill-less retirement: its refs come back ``executed`` (#562, Opus
    bundle 131 D1)."""
    order = _book_order(3, order_type=2, client_order_id="sig-3")
    order.executedVolume = 1000
    adapter, cancelled = _cancel_test_adapter(monkeypatch, [order])

    outcome = asyncio.run(adapter.cancel_orders({"sig-3", "3"}, symbol="EURUSD"))

    assert cancelled == [3]
    assert set(outcome.executed) == {"sig-3", "3"}
    assert not outcome.outstanding


def test_cancel_orders_unresolvable_symbol_is_unidentified(monkeypatch) -> None:
    adapter, cancelled = _cancel_test_adapter(monkeypatch, [_book_order(9, symbol_id=999)])

    outcome = asyncio.run(adapter.cancel_orders({"9"}, symbol="EURUSD"))

    assert cancelled == []
    assert outcome.unidentified == ("order:9",)


def test_cancel_orders_refused_cancel_is_failed_not_dropped(monkeypatch) -> None:
    adapter, cancelled = _cancel_test_adapter(
        monkeypatch,
        [_book_order(1), _book_order(2)]
    )

    async def _cancel(order_id: int) -> None:
        if order_id == 1:
            raise CTraderApiError("TRADING_BAD_VOLUME", "refused")
        cancelled.append(order_id)

    adapter._cancel_order_id = _cancel

    outcome = asyncio.run(adapter.cancel_orders({"1", "2"}, symbol="EURUSD"))

    assert cancelled == [2]
    assert outcome.completed == 1
    assert outcome.failed == ("1",)


def test_cancel_orders_unknown_outcome_is_recorded_and_the_rest_continue(monkeypatch) -> None:
    """An unclassifiable answer is ``unknown`` per item - not done, not
    refused - and the remaining named orders are still cancelled."""
    adapter, cancelled = _cancel_test_adapter(
        monkeypatch,
        [_book_order(1), _book_order(2), _book_order(3)]
    )

    async def _cancel(order_id: int) -> None:
        if order_id == 1:
            raise CTraderUnknownOutcomeError("outcome cannot be classified")
        cancelled.append(order_id)

    adapter._cancel_order_id = _cancel

    outcome = asyncio.run(adapter.cancel_orders({"1", "2", "3"}, symbol="EURUSD"))

    assert sorted(cancelled) == [2, 3]
    assert outcome.completed == 2
    assert outcome.unknown == ("1",)
    assert outcome.failed == ()
    assert outcome.complete is False


# ─── Submit refusal classification (INVALID_REQUEST soak, 2026-11-25) ─────────
#
# cTrader answers a refused NewOrderReq/ClosePositionReq with a
# ProtoOAOrderErrorEvent as the correlated response payload (matched by
# clientMsgId). That is a definitive refusal - nothing was opened or closed -
# only when the event carries no orderId (and, for a new-order request, no
# positionId): an order or position id means the broker may have created
# state, so the outcome stays unknown. A definitive refusal must surface as
# BrokerOrderRejectedError, which the daemon treats like a pre-request
# refusal (lease released, signal rejected) instead of an unknown outcome
# held for reconciliation. A timeout or transport failure is NOT a refusal:
# the request may have landed, so it stays an ordinary exception.


def _order_error_response_adapter(error_event):
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAClosePositionReq,
        ProtoOANewOrderReq,
        ProtoOAOrderErrorEvent,
    )

    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    adapter._ProtoOAOrderErrorEvent = ProtoOAOrderErrorEvent
    adapter._ProtoOANewOrderReq = ProtoOANewOrderReq
    adapter._ProtoOAClosePositionReq = ProtoOAClosePositionReq

    async def send(_request, *, timeout_seconds: int = 20):
        return error_event

    adapter._send_request_with_refresh_retry = send
    return adapter


def test_order_error_event_response_is_a_definitive_broker_rejection() -> None:
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOANewOrderReq,
        ProtoOAOrderErrorEvent,
    )

    from live_runner.base_adapter import BrokerOrderRejectedError

    adapter = _order_error_response_adapter(
        ProtoOAOrderErrorEvent(
            ctidTraderAccountId=1,
            errorCode="INVALID_REQUEST",
            orderId=0,
            description="SL/TP have to be positive",
        )
    )
    submission = adapter._submit_new_order_request(ProtoOANewOrderReq())

    with pytest.raises(BrokerOrderRejectedError, match="Order rejected") as excinfo:
        asyncio.run(submission)
    assert excinfo.value.error_code == "INVALID_REQUEST"


def test_order_error_event_with_order_id_stays_an_unknown_outcome() -> None:
    """A broker order id means an order record may exist: never release the lease."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOANewOrderReq,
        ProtoOAOrderErrorEvent,
    )

    from live_runner.base_adapter import BrokerOrderRejectedError

    adapter = _order_error_response_adapter(
        ProtoOAOrderErrorEvent(
            ctidTraderAccountId=1,
            errorCode="INVALID_REQUEST",
            orderId=123,
            description="rejected after order creation",
        )
    )
    submission = adapter._submit_new_order_request(ProtoOANewOrderReq())

    with pytest.raises(RuntimeError, match="Order rejected") as excinfo:
        asyncio.run(submission)
    assert not isinstance(excinfo.value, BrokerOrderRejectedError)


def test_new_order_error_with_position_id_stays_an_unknown_outcome() -> None:
    """A non-zero positionId on a new-order error is not a clean refusal."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOANewOrderReq,
        ProtoOAOrderErrorEvent,
    )

    from live_runner.base_adapter import BrokerOrderRejectedError

    adapter = _order_error_response_adapter(
        ProtoOAOrderErrorEvent(
            ctidTraderAccountId=1,
            errorCode="INVALID_REQUEST",
            orderId=0,
            positionId=123,
            description="rejected with a position attached",
        )
    )
    submission = adapter._submit_new_order_request(ProtoOANewOrderReq())

    with pytest.raises(RuntimeError, match="Order rejected") as excinfo:
        asyncio.run(submission)
    assert not isinstance(excinfo.value, BrokerOrderRejectedError)


def test_close_position_error_with_echoed_position_id_is_definitive() -> None:
    """ClosePositionReq echoes positionId; only a non-zero orderId stays unknown."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAClosePositionReq,
        ProtoOAOrderErrorEvent,
    )

    from live_runner.base_adapter import BrokerOrderRejectedError

    adapter = _order_error_response_adapter(
        ProtoOAOrderErrorEvent(
            ctidTraderAccountId=1,
            errorCode="INVALID_REQUEST",
            orderId=0,
            positionId=123,
            description="SL/TP have to be positive",
        )
    )
    request = ProtoOAClosePositionReq(
        ctidTraderAccountId=1, positionId=123, volume=1000
    )
    submission = adapter._submit_new_order_request(request)

    with pytest.raises(BrokerOrderRejectedError, match="Order rejected") as excinfo:
        asyncio.run(submission)
    assert excinfo.value.error_code == "INVALID_REQUEST"


def test_close_position_error_with_order_id_stays_an_unknown_outcome() -> None:
    """A close error carrying a broker orderId may have a close order working."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAClosePositionReq,
        ProtoOAOrderErrorEvent,
    )

    from live_runner.base_adapter import BrokerOrderRejectedError

    adapter = _order_error_response_adapter(
        ProtoOAOrderErrorEvent(
            ctidTraderAccountId=1,
            errorCode="INVALID_REQUEST",
            orderId=456,
            positionId=123,
            description="rejected after order creation",
        )
    )
    request = ProtoOAClosePositionReq(
        ctidTraderAccountId=1, positionId=123, volume=1000
    )
    submission = adapter._submit_new_order_request(request)

    with pytest.raises(RuntimeError, match="Order rejected") as excinfo:
        asyncio.run(submission)
    assert not isinstance(excinfo.value, BrokerOrderRejectedError)


def test_order_error_event_with_unanswerable_field_presence_stays_unknown() -> None:
    """A HasField failure must read as present/unknown, never as absent."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOANewOrderReq

    from live_runner.base_adapter import BrokerOrderRejectedError

    class _ErrorEventWithBrokenHasField:
        errorCode = "INVALID_REQUEST"
        description = "field presence cannot be determined"

        def HasField(self, _name: str) -> bool:
            raise ValueError("not a proto2 optional field")

    adapter = _order_error_response_adapter(_ErrorEventWithBrokenHasField())
    adapter._ProtoOAOrderErrorEvent = _ErrorEventWithBrokenHasField
    submission = adapter._submit_new_order_request(ProtoOANewOrderReq())

    with pytest.raises(RuntimeError, match="Order rejected") as excinfo:
        asyncio.run(submission)
    assert not isinstance(excinfo.value, BrokerOrderRejectedError)


def test_submit_timeout_stays_an_ordinary_unknown_outcome() -> None:
    """A lost response may still have opened the order: never a rejection."""
    from live_runner.base_adapter import BrokerOrderRejectedError

    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )

    async def timeout_send(_request, *, timeout_seconds: int = 20):
        raise TimeoutError("no response within 20s")

    adapter._send_request_with_refresh_retry = timeout_send
    submission = adapter._submit_new_order_request(object())

    with pytest.raises(TimeoutError) as excinfo:
        asyncio.run(submission)
    assert not isinstance(excinfo.value, BrokerOrderRejectedError)


def test_submit_transport_error_stays_an_ordinary_unknown_outcome() -> None:
    from live_runner.base_adapter import BrokerOrderRejectedError

    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )

    async def broken_send(_request, *, timeout_seconds: int = 20):
        raise ConnectionResetError("socket closed mid-request")

    adapter._send_request_with_refresh_retry = broken_send
    submission = adapter._submit_new_order_request(object())

    with pytest.raises(ConnectionResetError) as excinfo:
        asyncio.run(submission)
    assert not isinstance(excinfo.value, BrokerOrderRejectedError)


# ─── ORDER_REJECTED execution-event refusal classification (#428) ─────────────
#
# cTrader answers a NewOrderReq/ClosePositionReq with a ProtoOAExecutionEvent
# whose executionType is ORDER_REJECTED when validation refuses the order; the
# event is the correlated response (matched by clientMsgId) and typically still
# carries an `order` object with a broker-assigned orderId and
# orderStatus=ORDER_STATUS_REJECTED. That is a definitive refusal - nothing was
# opened or closed and a rejected order cannot execute later - only when the
# event proves no state was created: the order's status is REJECTED, no deal is
# attached (a deal is an execution record), and for a new-order request no
# position is attached. Anything else stays an ordinary exception (unknown
# outcome) held for reconciliation.


def _execution_event_response_adapter(event, order_status=None):
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAClosePositionReq,
        ProtoOAExecutionEvent,
        ProtoOANewOrderReq,
        ProtoOAOrderErrorEvent,
    )
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAExecutionType,
        ProtoOAOrderStatus,
    )

    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    adapter._ProtoOAExecutionEvent = ProtoOAExecutionEvent
    adapter._ProtoOAOrderErrorEvent = ProtoOAOrderErrorEvent
    adapter._ProtoOANewOrderReq = ProtoOANewOrderReq
    adapter._ProtoOAClosePositionReq = ProtoOAClosePositionReq
    adapter._ProtoOAExecutionType = ProtoOAExecutionType
    adapter._ProtoOAOrderStatus = order_status or ProtoOAOrderStatus

    async def send(_request, *, timeout_seconds: int = 20):
        return event

    adapter._send_request_with_refresh_retry = send
    return adapter


def _rejected_order(order_id: int = 123, status: int = 3):
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOAOrder

    return ProtoOAOrder(orderId=order_id, orderStatus=status)


def test_order_rejected_execution_event_is_a_definitive_broker_rejection() -> None:
    """A rejected order still carries an orderId; status REJECTED makes it final."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAExecutionEvent,
        ProtoOANewOrderReq,
    )
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAExecutionType,
        ProtoOAOrderStatus,
    )

    from live_runner.base_adapter import BrokerOrderRejectedError

    adapter = _execution_event_response_adapter(
        ProtoOAExecutionEvent(
            ctidTraderAccountId=1,
            executionType=ProtoOAExecutionType.ORDER_REJECTED,
            order=_rejected_order(
                order_id=123, status=ProtoOAOrderStatus.ORDER_STATUS_REJECTED
            ),
            errorCode="TRADING_BAD_VOLUME",
        )
    )
    submission = adapter._submit_new_order_request(ProtoOANewOrderReq())

    with pytest.raises(BrokerOrderRejectedError, match="Order rejected") as excinfo:
        asyncio.run(submission)
    assert excinfo.value.error_code == "TRADING_BAD_VOLUME"


def test_order_rejected_execution_with_position_stays_an_unknown_outcome() -> None:
    """A position attached to a new-order rejection may be newly created state."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAExecutionEvent,
        ProtoOANewOrderReq,
    )
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAExecutionType,
        ProtoOAOrderStatus,
        ProtoOAPosition,
    )

    from live_runner.base_adapter import BrokerOrderRejectedError

    adapter = _execution_event_response_adapter(
        ProtoOAExecutionEvent(
            ctidTraderAccountId=1,
            executionType=ProtoOAExecutionType.ORDER_REJECTED,
            order=_rejected_order(status=ProtoOAOrderStatus.ORDER_STATUS_REJECTED),
            position=ProtoOAPosition(positionId=55),
            errorCode="TRADING_BAD_VOLUME",
        )
    )
    submission = adapter._submit_new_order_request(ProtoOANewOrderReq())

    with pytest.raises(RuntimeError, match="Order rejected") as excinfo:
        asyncio.run(submission)
    assert not isinstance(excinfo.value, BrokerOrderRejectedError)


def test_order_rejected_execution_close_request_is_definitive() -> None:
    """A close echoes the still-open position; order status REJECTED decides."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAClosePositionReq,
        ProtoOAExecutionEvent,
    )
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAExecutionType,
        ProtoOAOrderStatus,
        ProtoOAPosition,
    )

    from live_runner.base_adapter import BrokerOrderRejectedError

    adapter = _execution_event_response_adapter(
        ProtoOAExecutionEvent(
            ctidTraderAccountId=1,
            executionType=ProtoOAExecutionType.ORDER_REJECTED,
            order=_rejected_order(status=ProtoOAOrderStatus.ORDER_STATUS_REJECTED),
            position=ProtoOAPosition(positionId=123),
            errorCode="TRADING_BAD_VOLUME",
        )
    )
    request = ProtoOAClosePositionReq(
        ctidTraderAccountId=1, positionId=123, volume=1000
    )
    submission = adapter._submit_new_order_request(request)

    with pytest.raises(BrokerOrderRejectedError, match="Order rejected") as excinfo:
        asyncio.run(submission)
    assert excinfo.value.error_code == "TRADING_BAD_VOLUME"


def test_order_rejected_execution_with_working_order_status_stays_unknown() -> None:
    """An order still ACCEPTED in the event is not proof nothing will execute."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAExecutionEvent,
        ProtoOANewOrderReq,
    )
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAExecutionType,
        ProtoOAOrderStatus,
    )

    from live_runner.base_adapter import BrokerOrderRejectedError

    adapter = _execution_event_response_adapter(
        ProtoOAExecutionEvent(
            ctidTraderAccountId=1,
            executionType=ProtoOAExecutionType.ORDER_REJECTED,
            order=_rejected_order(status=ProtoOAOrderStatus.ORDER_STATUS_ACCEPTED),
            errorCode="TRADING_BAD_VOLUME",
        )
    )
    submission = adapter._submit_new_order_request(ProtoOANewOrderReq())

    with pytest.raises(RuntimeError, match="Order rejected") as excinfo:
        asyncio.run(submission)
    assert not isinstance(excinfo.value, BrokerOrderRejectedError)


def test_order_rejected_execution_without_order_stays_unknown() -> None:
    """No order object means the terminal status cannot be proven: fail closed."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAExecutionEvent,
        ProtoOANewOrderReq,
    )
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOAExecutionType

    from live_runner.base_adapter import BrokerOrderRejectedError

    adapter = _execution_event_response_adapter(
        ProtoOAExecutionEvent(
            ctidTraderAccountId=1,
            executionType=ProtoOAExecutionType.ORDER_REJECTED,
            errorCode="TRADING_BAD_VOLUME",
        )
    )
    submission = adapter._submit_new_order_request(ProtoOANewOrderReq())

    with pytest.raises(RuntimeError, match="Order rejected") as excinfo:
        asyncio.run(submission)
    assert not isinstance(excinfo.value, BrokerOrderRejectedError)


def test_order_rejected_execution_with_deal_stays_an_unknown_outcome() -> None:
    """A deal is an execution record; a rejected order carrying one is not clean."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAExecutionEvent,
        ProtoOANewOrderReq,
    )
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOADeal,
        ProtoOAExecutionType,
        ProtoOAOrderStatus,
    )

    from live_runner.base_adapter import BrokerOrderRejectedError

    adapter = _execution_event_response_adapter(
        ProtoOAExecutionEvent(
            ctidTraderAccountId=1,
            executionType=ProtoOAExecutionType.ORDER_REJECTED,
            order=_rejected_order(status=ProtoOAOrderStatus.ORDER_STATUS_REJECTED),
            deal=ProtoOADeal(dealId=7, orderId=123, filledVolume=1000),
            errorCode="TRADING_BAD_VOLUME",
        )
    )
    submission = adapter._submit_new_order_request(ProtoOANewOrderReq())

    with pytest.raises(RuntimeError, match="Order rejected") as excinfo:
        asyncio.run(submission)
    assert not isinstance(excinfo.value, BrokerOrderRejectedError)


def test_order_rejected_execution_unanswerable_presence_stays_unknown() -> None:
    """A HasField failure must read as present/unknown, never as absent."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOANewOrderReq
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOAExecutionType

    from live_runner.base_adapter import BrokerOrderRejectedError

    class _BrokenHasFieldEvent:
        executionType = ProtoOAExecutionType.ORDER_REJECTED
        errorCode = "TRADING_BAD_VOLUME"

        def HasField(self, name: str) -> bool:
            # executionType is set on this double, so its presence is answered;
            # every other field's presence is the unanswerable one under test.
            if name == "executionType":
                return True
            raise ValueError("not a proto2 optional field")

    adapter = _execution_event_response_adapter(_BrokenHasFieldEvent())

    adapter._ProtoOAExecutionEvent = _BrokenHasFieldEvent
    submission = adapter._submit_new_order_request(ProtoOANewOrderReq())

    with pytest.raises(RuntimeError, match="Order rejected") as excinfo:
        asyncio.run(submission)
    assert not isinstance(excinfo.value, BrokerOrderRejectedError)


def test_non_rejected_execution_event_response_passes_through() -> None:
    """Only ORDER_REJECTED is a refusal; other execution events keep flowing."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAExecutionEvent,
        ProtoOANewOrderReq,
    )
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAExecutionType,
        ProtoOAOrderStatus,
    )

    event = ProtoOAExecutionEvent(
        ctidTraderAccountId=1,
        executionType=ProtoOAExecutionType.ORDER_FILLED,
        order=_rejected_order(status=ProtoOAOrderStatus.ORDER_STATUS_FILLED),
    )
    adapter = _execution_event_response_adapter(event)
    response = asyncio.run(
        adapter._submit_new_order_request(ProtoOANewOrderReq())
    )
    assert response is event


def test_order_rejected_execution_with_empty_position_stays_unknown() -> None:
    """Any attached position submessage - even an id-less one - is not clean."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAExecutionEvent,
        ProtoOANewOrderReq,
    )
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAExecutionType,
        ProtoOAOrderStatus,
        ProtoOAPosition,
    )

    from live_runner.base_adapter import BrokerOrderRejectedError

    adapter = _execution_event_response_adapter(
        ProtoOAExecutionEvent(
            ctidTraderAccountId=1,
            executionType=ProtoOAExecutionType.ORDER_REJECTED,
            order=_rejected_order(status=ProtoOAOrderStatus.ORDER_STATUS_REJECTED),
            position=ProtoOAPosition(),
            errorCode="TRADING_BAD_VOLUME",
        )
    )
    submission = adapter._submit_new_order_request(ProtoOANewOrderReq())

    with pytest.raises(RuntimeError, match="Order rejected") as excinfo:
        asyncio.run(submission)
    assert not isinstance(excinfo.value, BrokerOrderRejectedError)


def test_unclassifiable_execution_event_response_stays_unknown() -> None:
    """An execution event whose type cannot be read is never 'submitted'."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAExecutionEvent,
        ProtoOANewOrderReq,
    )
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAExecutionType,
        ProtoOAOrderStatus,
    )

    from live_runner.base_adapter import BrokerOrderRejectedError

    adapter = _execution_event_response_adapter(
        ProtoOAExecutionEvent(
            ctidTraderAccountId=1,
            executionType=ProtoOAExecutionType.ORDER_REJECTED,
            order=_rejected_order(status=ProtoOAOrderStatus.ORDER_STATUS_REJECTED),
        )
    )
    adapter._ProtoOAExecutionType = None
    submission = adapter._submit_new_order_request(ProtoOANewOrderReq())

    with pytest.raises(RuntimeError, match="could not be classified") as excinfo:
        asyncio.run(submission)
    assert not isinstance(excinfo.value, BrokerOrderRejectedError)


def test_order_rejected_execution_with_empty_deal_stays_unknown() -> None:
    """An attached-but-empty deal is still an execution record: not clean."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAExecutionEvent,
        ProtoOANewOrderReq,
    )
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOADeal,
        ProtoOAExecutionType,
        ProtoOAOrderStatus,
    )

    from live_runner.base_adapter import BrokerOrderRejectedError

    adapter = _execution_event_response_adapter(
        ProtoOAExecutionEvent(
            ctidTraderAccountId=1,
            executionType=ProtoOAExecutionType.ORDER_REJECTED,
            order=_rejected_order(status=ProtoOAOrderStatus.ORDER_STATUS_REJECTED),
            deal=ProtoOADeal(),
            errorCode="TRADING_BAD_VOLUME",
        )
    )
    submission = adapter._submit_new_order_request(ProtoOANewOrderReq())

    with pytest.raises(RuntimeError, match="Order rejected") as excinfo:
        asyncio.run(submission)
    assert not isinstance(excinfo.value, BrokerOrderRejectedError)


def test_order_rejected_execution_without_loaded_event_class_is_classified() -> None:
    """executionType is unique to ExecutionEvent: sniff it when class is None."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAExecutionEvent,
        ProtoOANewOrderReq,
    )
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAExecutionType,
        ProtoOAOrderStatus,
    )

    from live_runner.base_adapter import BrokerOrderRejectedError

    adapter = _execution_event_response_adapter(
        ProtoOAExecutionEvent(
            ctidTraderAccountId=1,
            executionType=ProtoOAExecutionType.ORDER_REJECTED,
            order=_rejected_order(status=ProtoOAOrderStatus.ORDER_STATUS_REJECTED),
            errorCode="TRADING_BAD_VOLUME",
        )
    )
    adapter._ProtoOAExecutionEvent = None
    submission = adapter._submit_new_order_request(ProtoOANewOrderReq())

    with pytest.raises(BrokerOrderRejectedError, match="Order rejected") as excinfo:
        asyncio.run(submission)
    assert excinfo.value.error_code == "TRADING_BAD_VOLUME"


def test_order_rejected_execution_unanswerable_order_presence_stays_unknown() -> None:
    """HasField failing only on ``order`` must read as present-but-unknown."""
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAExecutionType,
        ProtoOAOrderStatus,
    )

    from live_runner.base_adapter import BrokerOrderRejectedError

    class _OrderPresenceUnknownEvent:
        executionType = ProtoOAExecutionType.ORDER_REJECTED
        errorCode = "TRADING_BAD_VOLUME"
        # A valid-looking rejected order is readable via getattr; only its
        # presence is unanswerable. Without fail_closed this would classify
        # as definitive and release the lease.
        order = SimpleNamespace(orderStatus=ProtoOAOrderStatus.ORDER_STATUS_REJECTED)

        def HasField(self, name: str) -> bool:
            if name == "order":
                raise ValueError("order presence unavailable")
            if name == "executionType":
                return True
            return False

    adapter = _execution_event_response_adapter(_OrderPresenceUnknownEvent())
    adapter._ProtoOAExecutionEvent = _OrderPresenceUnknownEvent
    submission = adapter._submit_new_order_request(object())

    with pytest.raises(RuntimeError, match="Order rejected") as excinfo:
        asyncio.run(submission)
    assert not isinstance(excinfo.value, BrokerOrderRejectedError)


def test_order_error_event_unanswerable_order_id_presence_stays_unknown() -> None:
    """HasField raising AttributeError on orderId alone must fail closed."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOANewOrderReq

    from live_runner.base_adapter import BrokerOrderRejectedError

    class _OrderIdPresenceUnknownEvent:
        errorCode = "INVALID_REQUEST"
        description = "orderId presence unavailable"

        def HasField(self, name: str) -> bool:
            if name == "orderId":
                raise AttributeError("orderId presence unavailable")
            if name == "positionId":
                return False
            raise ValueError(f"unexpected HasField({name})")

    adapter = _order_error_response_adapter(_OrderIdPresenceUnknownEvent())
    adapter._ProtoOAOrderErrorEvent = _OrderIdPresenceUnknownEvent
    submission = adapter._submit_new_order_request(ProtoOANewOrderReq())

    with pytest.raises(RuntimeError, match="Order rejected") as excinfo:
        asyncio.run(submission)
    assert not isinstance(excinfo.value, BrokerOrderRejectedError)


def test_order_error_event_unanswerable_position_id_presence_stays_unknown() -> None:
    """HasField raising AttributeError on positionId alone must fail closed."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOANewOrderReq

    from live_runner.base_adapter import BrokerOrderRejectedError

    class _PositionIdPresenceUnknownEvent:
        errorCode = "INVALID_REQUEST"
        description = "positionId presence unavailable"

        def HasField(self, name: str) -> bool:
            if name == "positionId":
                raise AttributeError("positionId presence unavailable")
            if name == "orderId":
                return False
            raise ValueError(f"unexpected HasField({name})")

    adapter = _order_error_response_adapter(_PositionIdPresenceUnknownEvent())
    adapter._ProtoOAOrderErrorEvent = _PositionIdPresenceUnknownEvent
    submission = adapter._submit_new_order_request(ProtoOANewOrderReq())

    with pytest.raises(RuntimeError, match="Order rejected") as excinfo:
        asyncio.run(submission)
    assert not isinstance(excinfo.value, BrokerOrderRejectedError)


def test_execution_event_with_unreadable_execution_type_stays_unknown() -> None:
    """A loaded enum plus an unreadable executionType is unclassifiable."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOANewOrderReq

    from live_runner.base_adapter import BrokerOrderRejectedError

    class _UnreadableTypeEvent:
        errorCode = "TRADING_BAD_VOLUME"

        @property
        def executionType(self):
            raise ValueError("executionType unreadable")

        def HasField(self, _name: str) -> bool:
            return False

    adapter = _execution_event_response_adapter(_UnreadableTypeEvent())
    adapter._ProtoOAExecutionEvent = _UnreadableTypeEvent
    submission = adapter._submit_new_order_request(ProtoOANewOrderReq())

    with pytest.raises(RuntimeError, match="could not be classified") as excinfo:
        asyncio.run(submission)
    assert not isinstance(excinfo.value, BrokerOrderRejectedError)


def test_order_rejected_execution_without_rejected_status_constant_stays_unknown() -> None:
    """A status enum lacking ORDER_STATUS_REJECTED cannot prove rejection."""
    from types import SimpleNamespace as _SN

    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAExecutionEvent,
        ProtoOANewOrderReq,
    )
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAExecutionType,
        ProtoOAOrderStatus,
    )

    from live_runner.base_adapter import BrokerOrderRejectedError

    adapter = _execution_event_response_adapter(
        ProtoOAExecutionEvent(
            ctidTraderAccountId=1,
            executionType=ProtoOAExecutionType.ORDER_REJECTED,
            order=_rejected_order(status=ProtoOAOrderStatus.ORDER_STATUS_REJECTED),
            errorCode="TRADING_BAD_VOLUME",
        ),
        order_status=_SN(ORDER_STATUS_ACCEPTED=1),
    )
    submission = adapter._submit_new_order_request(ProtoOANewOrderReq())

    with pytest.raises(RuntimeError, match="Order rejected") as excinfo:
        asyncio.run(submission)
    assert not isinstance(excinfo.value, BrokerOrderRejectedError)


def _unanswerable_field_event(unanswerable: str):
    """An execution-event double whose HasField fails only for one field."""
    from types import SimpleNamespace

    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAExecutionType,
        ProtoOAOrderStatus,
    )

    class _Event:
        executionType = ProtoOAExecutionType.ORDER_REJECTED
        errorCode = "TRADING_BAD_VOLUME"
        order = SimpleNamespace(orderStatus=ProtoOAOrderStatus.ORDER_STATUS_REJECTED)

        def HasField(self, name: str) -> bool:
            if name == unanswerable:
                raise ValueError(f"{name} presence unavailable")
            if name in ("order", "executionType"):
                return True
            return False

    return _Event


def test_order_rejected_execution_unanswerable_deal_presence_stays_unknown() -> None:
    """HasField failing only on ``deal`` must read as present-but-unknown."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOANewOrderReq

    from live_runner.base_adapter import BrokerOrderRejectedError

    event_cls = _unanswerable_field_event("deal")
    adapter = _execution_event_response_adapter(event_cls())
    adapter._ProtoOAExecutionEvent = event_cls
    submission = adapter._submit_new_order_request(ProtoOANewOrderReq())

    with pytest.raises(RuntimeError, match="Order rejected") as excinfo:
        asyncio.run(submission)
    assert not isinstance(excinfo.value, BrokerOrderRejectedError)


def test_order_rejected_execution_unanswerable_position_presence_stays_unknown() -> None:
    """HasField failing only on ``position`` must read as present-but-unknown."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOANewOrderReq

    from live_runner.base_adapter import BrokerOrderRejectedError

    event_cls = _unanswerable_field_event("position")
    adapter = _execution_event_response_adapter(event_cls())
    adapter._ProtoOAExecutionEvent = event_cls
    submission = adapter._submit_new_order_request(ProtoOANewOrderReq())

    with pytest.raises(RuntimeError, match="Order rejected") as excinfo:
        asyncio.run(submission)
    assert not isinstance(excinfo.value, BrokerOrderRejectedError)


def test_order_cancel_rejected_close_submit_stays_an_unknown_outcome() -> None:
    """#439: ORDER_CANCEL_REJECTED on a ClosePositionReq is a refusal, but not
    a *definitive* one - the state checks prove nothing for a refused cancel,
    so the outcome stays unknown (RuntimeError) for reconciliation rather
    than a BrokerOrderRejectedError that would clear the pending-close mark.
    """
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAClosePositionReq,
        ProtoOAExecutionEvent,
    )
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOAExecutionType,
        ProtoOAOrderStatus,
    )

    from live_runner.base_adapter import BrokerOrderRejectedError

    adapter = _execution_event_response_adapter(
        ProtoOAExecutionEvent(
            ctidTraderAccountId=1,
            executionType=ProtoOAExecutionType.ORDER_CANCEL_REJECTED,
            order=_rejected_order(status=ProtoOAOrderStatus.ORDER_STATUS_REJECTED),
            errorCode="ORDER_NOT_FOUND",
        )
    )
    request = ProtoOAClosePositionReq(
        ctidTraderAccountId=1, positionId=123, volume=1000
    )
    submission = adapter._submit_new_order_request(request)

    with pytest.raises(RuntimeError, match="Order rejected") as excinfo:
        asyncio.run(submission)
    assert not isinstance(excinfo.value, BrokerOrderRejectedError)


# ── #527 review: pending-entry trigger rounding ──────────────────────────────


@pytest.mark.parametrize("level", [float("nan"), float("inf"), float("-inf")])
def test_round_pending_entry_level_refuses_a_non_finite_level(level: float) -> None:
    """#562 code-review: a resting trigger that is not a real price can never
    fire honestly. ``Decimal`` would raise ``InvalidOperation`` on NaN/inf -
    an unhandled decimal error instead of a named refusal - so the rounding
    hook fails closed here, the same direction the gate's finiteness guard
    already refuses."""
    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )
    adapter._scale_for = lambda symbol: SimpleNamespace(price_digits=5)  # type: ignore[method-assign]

    with pytest.raises(ValueError, match="must be finite"):
        adapter.round_pending_entry_level(
            symbol="EURUSD", order_type="limit", action="buy", level=level
        )


@pytest.mark.parametrize(
    ("order_type", "action", "level", "expected"),
    [
        # EURUSD resolves to the fx fallback scale: price_digits=5.
        # Buy limit rounds DOWN, sell limit UP, buy stop UP, sell stop DOWN.
        ("limit", "buy", 1.123456, 1.12345),
        ("limit", "sell", 1.123451, 1.12346),
        ("stop", "buy", 1.123451, 1.12346),
        ("stop", "sell", 1.123456, 1.12345),
        # Already on the grid: unchanged.
        ("limit", "buy", 1.12345, 1.12345),
    ],
)
def test_round_pending_entry_level_uses_symbol_price_digits(
    order_type: str, action: str, level: float, expected: float
) -> None:
    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    )

    rounded = adapter.round_pending_entry_level(
        symbol="EURUSD", order_type=order_type, action=action, level=level
    )

    assert rounded == pytest.approx(expected)


# ── Foreign fills (#429) ──────────────────────────────────────────────────────────────
#
# A second process trading the same cTrader account produces fills whose
# clientOrderId is a UUID this daemon's database does not know - or knows only
# under another account's deployment. The clientOrderId is only a claim; the
# fill is booked solely when the signal it names lives on THIS account.


def _foreign_fill_errors(caplog) -> list:
    return [
        record
        for record in caplog.records
        if record.levelname == "ERROR"
        and "fill for a signal not owned by this account" in record.getMessage()
    ]


def test_a_fill_for_a_uuid_unknown_to_the_db_is_not_booked(
    isolated_db, caplog, monkeypatch
) -> None:
    """#429: a well-formed UUID clientOrderId naming no signal is foreign or
    unattributed - alerted with an alert key at ERROR severity, never
    inserted."""
    import logging

    import live_runner.ctrader_adapter as ctrader_module

    database = isolated_db[0]
    adapter = _execution_adapter()
    signal_id = "66666666-6666-4666-8666-666666666666"
    event = _order_fill_event(signal_id=signal_id, executed_volume=500_000)
    flagged: list[dict] = []
    monkeypatch.setattr(
        ctrader_module,
        "flag_live_ledger_reconciliation",
        lambda **kwargs: flagged.append(kwargs) or {},
    )

    with caplog.at_level(logging.ERROR):
        asyncio.run(adapter._persist_execution_event(event))

    assert _rows(database) == []
    assert [flag["cause"] for flag in flagged] == ["ctrader_foreign_order_fill"]
    errors = _foreign_fill_errors(caplog)
    assert len(errors) == 1
    data = errors[0].data
    assert data["client_order_id"] == signal_id
    assert data["alert"] == "foreign_order_fill_not_booked"
    assert data["alert_key"]


def test_a_fill_for_another_accounts_signal_is_not_booked(
    isolated_db, caplog
) -> None:
    """#429: the signal exists, but its deployment lives on another account -
    booking it would corrupt that account's ledger."""
    import logging
    from datetime import datetime, timezone

    database = isolated_db[0]
    with _db_core.get_session() as session:
        session.add(database.LiveAccountModel(id="acc-2", broker="ctrader", name="acc-2"))
        session.add(
            database.LiveDeploymentModel(
                id="dep-2",
                strategy_name="other",
                account_id="acc-2",
                symbols_json=["EURUSD"],
                timeframe="1m",
            )
        )
        session.add(
            database.LiveSignalModel(
                id="77777777-7777-4777-8777-777777777777",
                deployment_id="dep-2",
                symbol="EURUSD",
                action="BUY",
                theoretical_price=1.2,
                source="internal",
                broker_order_id="",
                timestamp=datetime.now(timezone.utc),
            )
        )
        session.commit()
    adapter = _execution_adapter()
    event = _order_fill_event(
        signal_id="77777777-7777-4777-8777-777777777777",
        executed_volume=500_000,
    )

    with caplog.at_level(logging.ERROR):
        asyncio.run(adapter._persist_execution_event(event))

    assert _rows(database) == []
    assert len(_foreign_fill_errors(caplog)) == 1


def _foreign_deal_fill_event(*, signal_id: str, deal_id: int):
    """A deal-level foreign fill: the dedupe key is the broker deal id."""
    return SimpleNamespace(
        executionType=1,
        order=SimpleNamespace(
            orderId=45678,
            clientOrderId=signal_id,
            executedVolume=500_000,
            utcLastUpdateTimestamp=1_700_000_000_000,
        ),
        deal=SimpleNamespace(
            dealId=deal_id,
            orderId=45678,
            symbolId=1,
            filledVolume=500_000,
            executionPrice=1.2345,
            executionTimestamp=1_700_000_000_000,
            commission=0.0,
        ),
        HasField=lambda field: field in {"order", "deal"},
    )


def test_a_foreign_deal_fill_redelivery_alerts_once_per_deal(
    isolated_db, caplog
) -> None:
    """#429: cTrader dedupes foreign fills per deal, not per order - a
    redelivered deal alerts once and the log carries the deal id."""
    import logging

    database = isolated_db[0]
    adapter = _execution_adapter()
    signal_id = "88888888-8888-4888-8888-888888888888"
    event = _foreign_deal_fill_event(signal_id=signal_id, deal_id=9001)

    with caplog.at_level(logging.ERROR):
        asyncio.run(adapter._persist_execution_event(event))
        asyncio.run(adapter._persist_execution_event(event))

    assert _rows(database) == []
    errors = _foreign_fill_errors(caplog)
    assert len(errors) == 1
    data = errors[0].data
    assert data["deal_id"] == 9001
    assert data["alert_key"] == "foreign-fill:acc-1:deal:9001"


def test_a_pending_entry_fill_for_another_accounts_signal_is_not_booked(
    isolated_db, caplog
) -> None:
    """#521 + #527: the ownership refusal is order-type-agnostic. A resting
    stop/limit entry's fill names its signal by clientOrderId exactly like a
    market entry's, so a pending-entry signal persisted under another
    account's deployment is refused and alerted, never booked."""
    import logging
    from datetime import datetime, timezone

    database = isolated_db[0]
    with database.get_session() as session:
        session.add(database.LiveAccountModel(id="acc-2", broker="ctrader", name="acc-2"))
        session.add(
            database.LiveDeploymentModel(
                id="dep-2",
                strategy_name="other",
                account_id="acc-2",
                symbols_json=["EURUSD"],
                timeframe="1m",
            )
        )
        session.add(
            database.LiveSignalModel(
                id="99999999-9999-4999-8999-999999999999",
                deployment_id="dep-2",
                symbol="EURUSD",
                action="BUY",
                theoretical_price=1.2,
                source="internal",
                broker_order_id="",
                timestamp=datetime.now(timezone.utc),
                metadata_json={
                    "pending_entry_order_type": "stop",
                    "pending_entry_level": 1.25,
                },
            )
        )
        session.commit()
    adapter = _execution_adapter()
    event = _order_fill_event(
        signal_id="99999999-9999-4999-8999-999999999999",
        executed_volume=500_000,
    )

    with caplog.at_level(logging.ERROR):
        asyncio.run(adapter._persist_execution_event(event))

    assert _rows(database) == []
    assert len(_foreign_fill_errors(caplog)) == 1


# ── #422 step 3: persisted positionId + order label ──────────────────────────
#
# The entry fill's ``deal.positionId`` is persisted on ``live_executions``; the
# exit resolver prefers it over the order-list opener read, requires it to
# still be open, and fails closed when the persisted evidence and the open
# book disagree. ``request.label`` carries a short deployment tag for broker-
# side visibility: an 8-char deployment-id prefix that stays unique among the
# account's deployments (longer on collision) plus the strategy name,
# sanitised to ``[A-Za-z0-9._-]`` within the broker's 100-byte label limit.


def _seed_positioned_entry(
    database, dep: str, *, position_id: int | None, symbol: str = "EURUSD"
):
    """A persisted entry signal with one fill that recorded ``position_id``."""
    import uuid as _uuid
    from datetime import datetime, timezone

    from shared.models import LiveExecution
    from tests.builders import make_live_signal

    signal = make_live_signal(
        deployment_id=dep,
        symbol=symbol,
        action="buy",
        theoretical_price=1.1,
        timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
        metadata={"broker_order_id": "45678"},
    )
    signal_id, created = database.save_live_signal(signal)
    assert created
    assert database.save_live_execution(
        LiveExecution(
            signal_id=_uuid.UUID(signal_id),
            actual_price=1.1,
            filled_qty=1.0,
            commission=0.0,
            timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
            broker_order_id="45678",
            dedupe_key=f"ctrader:test:{signal_id}",
            broker_position_id=position_id,
        )
    )
    return signal_id


def test_resolve_exit_position_target_prefers_the_persisted_position_id(
    isolated_db, monkeypatch
) -> None:
    """A fill that recorded ``deal.positionId`` resolves without an
    order-list read at all - that cheap path is what step 5 reconciliation
    needs."""
    database = isolated_db[0]
    from tests.conftest import seed_live_deployments

    seed_live_deployments(database, ["dep-persist"], account_id="acc-persist")
    signal_id = _seed_positioned_entry(database, "dep-persist", position_id=42)

    adapter = _resolver_adapter()
    adapter._position_ids_by_symbol = {"EURUSD": (42, 43)}
    adapter._account_type = "hedged"
    fetched = _stub_resolver(monkeypatch, adapter, {})

    assert asyncio.run(adapter.resolve_exit_position_target("EURUSD", signal_id)) == 42
    assert fetched == [], "the persisted id must resolve without a broker order-list read"


def test_resolve_exit_position_target_persisted_id_must_still_be_open(
    isolated_db, monkeypatch
) -> None:
    """A persisted id that is no longer an open position pins NOTHING: the
    step-2 refusal path takes over rather than closing a sibling's position
    or falling back to a guess."""
    database = isolated_db[0]
    from tests.conftest import seed_live_deployments

    seed_live_deployments(database, ["dep-stale"], account_id="acc-stale")
    signal_id = _seed_positioned_entry(database, "dep-stale", position_id=42)

    adapter = _resolver_adapter()
    adapter._position_ids_by_symbol = {"EURUSD": (43,)}
    adapter._account_type = "hedged"
    fetched = _stub_resolver(monkeypatch, adapter, {})

    assert asyncio.run(adapter.resolve_exit_position_target("EURUSD", signal_id)) is None
    assert fetched == []


def test_resolve_exit_position_target_several_persisted_ids_fail_closed(
    isolated_db, monkeypatch
) -> None:
    """Two distinct position ids on one entry's fills is a ledger/broker
    disagreement: refuse to pin rather than pick one."""
    import uuid as _uuid
    from datetime import datetime, timezone

    from shared.models import LiveExecution
    from tests.conftest import seed_live_deployments

    database = isolated_db[0]
    seed_live_deployments(database, ["dep-ambig"], account_id="acc-ambig")
    signal_id = _seed_positioned_entry(database, "dep-ambig", position_id=42)
    assert database.save_live_execution(
        LiveExecution(
            signal_id=_uuid.UUID(signal_id),
            actual_price=1.1,
            filled_qty=0.5,
            commission=0.0,
            timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
            broker_order_id="45678",
            dedupe_key="ctrader:test:second",
            broker_position_id=43,
        )
    )

    adapter = _resolver_adapter()
    adapter._position_ids_by_symbol = {"EURUSD": (42, 43)}
    adapter._account_type = "hedged"

    async def _fetch(position_id: int):
        raise AssertionError("an ambiguous persisted id must not reach the broker")

    monkeypatch.setattr(adapter, "_fetch_position_orders", _fetch)

    with pytest.raises(ValueError, match="several"):
        asyncio.run(adapter.resolve_exit_position_target("EURUSD", signal_id))


def _shared_book_resolver(monkeypatch, adapter, signal_id: str):
    """A two-position book where position 42 is SHARED: its opening orders
    belong to ``signal_id`` and a sibling, so the exclusivity check resolves
    it for neither. Returns the fetched-position list."""
    import uuid as _uuid

    other = str(_uuid.uuid4())
    return _stub_resolver(
        monkeypatch,
        adapter,
        {
            42: _position_orders(
                _position_order(100, signal_id), _position_order(101, other)
            ),
            10: _position_orders(_position_order(102, str(_uuid.uuid4()))),
        },
    )


def test_resolve_exit_position_target_ignores_persisted_id_on_a_netted_book(
    isolated_db, monkeypatch
) -> None:
    """The persisted-id path is hedging-only. On a netted book several entries
    merge into one ``positionId``, so a recorded id cannot prove which entry a
    close belongs to - returning it here would pin a lot to a position its
    siblings share, the #382 hazard the opener check exists to stop."""
    database = isolated_db[0]
    from tests.conftest import seed_live_deployments

    seed_live_deployments(database, ["dep-netted"], account_id="acc-netted")
    signal_id = _seed_positioned_entry(database, "dep-netted", position_id=42)

    adapter = _resolver_adapter()
    adapter._position_ids_by_symbol = {"EURUSD": (42, 10)}
    adapter._account_type = "netted"
    fetched = _shared_book_resolver(monkeypatch, adapter, signal_id)

    assert asyncio.run(adapter.resolve_exit_position_target("EURUSD", signal_id)) is None
    assert fetched == [42, 10], (
        "a netted account must run the order-list opener check, not the "
        "persisted-id shortcut"
    )


def test_resolve_exit_position_target_ignores_persisted_id_when_type_unreadable(
    isolated_db, monkeypatch
) -> None:
    """An unreadable account type counts as not-hedged: the persisted path
    stays off and the opener check decides, exactly like a proven netted
    book."""
    database = isolated_db[0]
    from tests.conftest import seed_live_deployments

    seed_live_deployments(database, ["dep-unknown"], account_id="acc-unknown")
    signal_id = _seed_positioned_entry(database, "dep-unknown", position_id=42)

    adapter = _resolver_adapter()
    adapter._position_ids_by_symbol = {"EURUSD": (42, 10)}
    adapter._account_type = None
    adapter._account_type_unreadable_at = time.monotonic()
    fetched = _shared_book_resolver(monkeypatch, adapter, signal_id)

    assert asyncio.run(adapter.resolve_exit_position_target("EURUSD", signal_id)) is None
    assert fetched == [42, 10]


def test_resolve_exit_position_target_null_rows_fall_back_to_the_opener_read(
    isolated_db, monkeypatch
) -> None:
    """Hedged account but every fill predates the column (NULL
    ``broker_position_id``): the persisted lookup finds nothing and the
    order-list opener check still resolves the exit."""
    database = isolated_db[0]
    from tests.conftest import seed_live_deployments

    seed_live_deployments(database, ["dep-null"], account_id="acc-null")
    signal_id = _seed_positioned_entry(database, "dep-null", position_id=None)

    adapter = _resolver_adapter()
    adapter._position_ids_by_symbol = {"EURUSD": (10,)}
    adapter._account_type = "hedged"
    fetched = _stub_resolver(
        monkeypatch,
        adapter,
        {10: _position_orders(_position_order(100, signal_id))},
    )

    assert asyncio.run(adapter.resolve_exit_position_target("EURUSD", signal_id)) == 10
    assert fetched == [10]


def _seed_label_deployments(database, rows: list[tuple[str, str]]) -> None:
    """``(deployment_id, strategy_name)`` rows on account ``acc-label``."""
    with _db_core.get_session() as session:
        if session.get(database.LiveAccountModel, "acc-label") is None:
            session.add(
                database.LiveAccountModel(id="acc-label", broker="ctrader", name="acc-label")
            )
        for dep_id, strategy_name in rows:
            if session.get(database.LiveDeploymentModel, dep_id) is None:
                session.add(
                    database.LiveDeploymentModel(
                        id=dep_id,
                        strategy_name=strategy_name,
                        account_id="acc-label",
                        symbols_json=["EURUSD"],
                        timeframe="1h",
                    )
                )
        session.commit()


def _label_adapter() -> CTraderLiveAdapter:
    return CTraderLiveAdapter(
        app_id="app",
        app_secret="secret",
        access_token="token",
        account_id="12345",
        account_config_id="acc-label",
    )


def test_order_label_uses_deployment_prefix_and_strategy_name(isolated_db) -> None:
    """The maintainer's format: an 8-char deployment-id prefix plus the
    strategy name."""
    from tests.builders import make_live_signal

    database = isolated_db[0]
    dep = "cccccccc-0000-4000-8000-000000000003"
    _seed_label_deployments(database, [(dep, "grid-scalper")])
    signal = make_live_signal(deployment_id=dep, symbol="EURUSD")

    label = _label_adapter()._build_order_label(signal)

    assert label == "cccccccc-grid-scalper"


def test_order_label_lengthens_the_prefix_on_a_collision(isolated_db) -> None:
    """Two deployments sharing the first 8 characters must not share a label
    prefix: the colliding one gets a longer prefix."""
    from tests.builders import make_live_signal

    database = isolated_db[0]
    dep_a = "aaaaaaaa-1111-4000-8000-000000000001"
    dep_b = "aaaaaaaa-2222-4000-8000-000000000002"
    _seed_label_deployments(
        database, [(dep_a, "alpha"), (dep_b, "beta")]
    )
    adapter = _label_adapter()

    label_a = adapter._build_order_label(make_live_signal(deployment_id=dep_a))
    label_b = adapter._build_order_label(make_live_signal(deployment_id=dep_b))

    assert label_a.startswith("aaaaaaaa-1"), label_a
    assert label_b.startswith("aaaaaaaa-2"), label_b
    assert label_a != label_b


def test_order_label_is_truncated_to_the_broker_limit(isolated_db) -> None:
    """cTrader's ``ProtoOANewOrderReq.label`` MaxLength is 100."""
    from tests.builders import make_live_signal

    database = isolated_db[0]
    dep = "dddddddd-0000-4000-8000-000000000004"
    _seed_label_deployments(database, [(dep, "x" * 200)])
    signal = make_live_signal(deployment_id=dep, symbol="EURUSD")

    label = _label_adapter()._build_order_label(signal)

    assert len(label) <= 100
    assert label.startswith("dddddddd-")


def test_unique_order_label_prefix_boundary_needs_one_more_character() -> None:
    """``common >= length`` is the collision boundary: two ids sharing exactly
    the 8-char minimum differ at the 9th, so each keeps its full id as prefix.
    UUID deployment ids always differ earlier (the 9th char is ``-``), but a
    non-UUID id can land exactly here."""
    from live_runner.ctrader_adapter import _unique_order_label_prefix

    assert _unique_order_label_prefix("abcdefgh1", ["abcdefgh2"]) == "abcdefgh1"
    assert _unique_order_label_prefix("abcdefgh2", ["abcdefgh1"]) == "abcdefgh2"
    # One character of disagreement inside the minimum is already unique.
    assert _unique_order_label_prefix("abcdefg1x", ["abcdefg2y"]) == "abcdefg1"


def test_order_label_lookup_failure_degrades_to_the_bare_prefix(
    isolated_db, monkeypatch
) -> None:
    """The label is advisory: a DB-read failure must degrade to the deployment
    id prefix - the exact call ``submit_order`` awaits - never raise and block
    the entry."""
    import live_runner.ctrader_adapter as ctrader_adapter
    from tests.builders import make_live_signal

    database = isolated_db[0]
    dep = "eeeeeeee-0000-4000-8000-000000000005"
    _seed_label_deployments(database, [(dep, "grid-scalper")])
    signal = make_live_signal(deployment_id=dep, symbol="EURUSD")

    def _boom(_deployment_id):
        raise RuntimeError("db down")

    monkeypatch.setattr(ctrader_adapter, "get_live_deployment", _boom)

    label = _label_adapter()._build_order_label(signal)

    assert label == "eeeeeeee"


def test_order_label_is_restricted_to_safe_ascii(isolated_db) -> None:
    """The strategy name is user-chosen free text; anything outside
    ``[A-Za-z0-9._-]`` is replaced so a broker reject can never block the
    entry the label decorates."""
    from tests.builders import make_live_signal

    database = isolated_db[0]
    dep = "ffffffff-0000-4000-8000-000000000006"
    _seed_label_deployments(database, [(dep, "my strat!")])
    signal = make_live_signal(deployment_id=dep, symbol="EURUSD")

    label = _label_adapter()._build_order_label(signal)

    assert label == "ffffffff-my_strat_"


def test_order_label_byte_cap_counts_bytes_not_characters(isolated_db) -> None:
    """A multibyte strategy name sanitises to ``_`` per character; the cap is
    the broker's 100 *bytes*, so the result is pure ASCII and <= 100 bytes."""
    from tests.builders import make_live_signal

    database = isolated_db[0]
    dep = "99999999-0000-4000-8000-000000000007"
    _seed_label_deployments(database, [(dep, "é" * 200)])
    signal = make_live_signal(deployment_id=dep, symbol="EURUSD")

    label = _label_adapter()._build_order_label(signal)

    assert len(label.encode("utf-8")) <= 100
    safe = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
    assert all(char in safe for char in label)


# ── #422: scoped STOPPED enforcement on a shared hedged account ──────────────
#
# ``resolve_owned_positions`` classifies the whole open book with the same
# exclusive-opener rule ``resolve_exit_position_target`` applies (#382/#550):
# a position is this deployment's only when EVERY opening order resolves into
# its entry-signal set. ``close_positions`` then closes exactly those ids -
# never "by symbol", never the sibling's.


def test_resolve_owned_positions_marks_only_exclusive_openers_owned(
    monkeypatch,
) -> None:
    import uuid as _uuid

    a, b = str(_uuid.uuid4()), str(_uuid.uuid4())
    adapter = _positions_adapter(
        [
            _open_position(position_id=10, volume=500),
            _open_position(position_id=11, volume=600),
        ]
    )
    _stub_resolver(
        monkeypatch,
        adapter,
        {
            10: _position_orders(_position_order(100, a)),
            11: _position_orders(_position_order(101, b)),
        },
    )

    resolution = asyncio.run(adapter.resolve_owned_positions({a}))

    assert resolution.owned_position_ids == (10,)
    assert resolution.unresolved == ()


def test_resolve_owned_positions_unproven_positions_are_outstanding(
    monkeypatch,
) -> None:
    """Mixed, unreadable, opener-less and unattributed positions block the
    stamp; only a position whose openers ALL resolve to foreign signals is
    skipped."""
    import uuid as _uuid

    a, b = str(_uuid.uuid4()), str(_uuid.uuid4())
    adapter = _positions_adapter(
        [
            _open_position(position_id=10, volume=500),   # openers {a, b}
            _open_position(position_id=11, volume=500),   # openers {a, manual}
            _open_position(position_id=12, volume=500),   # opener {b} - foreign
            _open_position(position_id=13, volume=500),   # opener manual only
            _open_position(position_id=14, volume=500),   # order list unreadable
            _open_position(position_id=15, volume=500),   # no orders at all
            _open_position(position_id=16, volume=500),   # openers {b, manual}
        ]
    )
    _stub_resolver(
        monkeypatch,
        adapter,
        {
            10: _position_orders(_position_order(100, a), _position_order(101, b)),
            11: _position_orders(_position_order(100, a), _position_order(101, "manual")),
            12: _position_orders(_position_order(100, b)),
            13: _position_orders(_position_order(100, "manual")),
            14: None,
            15: _position_orders(),
            16: _position_orders(_position_order(100, b), _position_order(101, "manual")),
        },
    )

    resolution = asyncio.run(adapter.resolve_owned_positions({a}))

    assert resolution.owned_position_ids == ()
    assert set(resolution.unresolved) == {
        "position-id:10:openers-not-exclusive",
        "position-id:11:openers-not-exclusive",
        "position-id:13:unattributed-opener",
        "position-id:14:order-list-unreadable",
        # The fixture carries no openTimestamp, so the broker-default window
        # may have missed the opener: the label names that root cause.
        "position-id:15:no-opening-order:open-timestamp-unreadable",
        "position-id:16:unattributed-opener",
    }
    # The one provably-foreign position is named, not silently skipped, and
    # does not itself block the stamp - the unresolved ones do.
    assert resolution.foreign_position_ids == (12,)
    assert resolution.blocks_stamp


def test_resolve_owned_positions_unbuildable_row_is_unresolved_not_fatal(
    monkeypatch,
) -> None:
    """A position whose row cannot be built (unmapped symbol id) marks only
    itself unresolved - it must not abort attribution for the whole book."""
    import uuid as _uuid

    a, b = str(_uuid.uuid4()), str(_uuid.uuid4())
    unmapped = _open_position(position_id=20, volume=500)
    unmapped.tradeData.symbolId = 999
    adapter = _positions_adapter(
        [
            _open_position(position_id=10, volume=500),
            unmapped,
            _open_position(position_id=12, volume=500),
        ]
    )
    _stub_resolver(
        monkeypatch,
        adapter,
        {
            10: _position_orders(_position_order(100, a)),
            12: _position_orders(_position_order(100, b)),
        },
    )

    resolution = asyncio.run(adapter.resolve_owned_positions({a}))

    assert resolution.owned_position_ids == (10,)
    assert resolution.unresolved == ("position-id:20:row-unreadable:symbol-id:999",)
    assert resolution.foreign_position_ids == (12,)
    assert resolution.blocks_stamp


def test_resolve_owned_positions_scale_in_same_signal_is_owned(
    monkeypatch,
) -> None:
    """Two opening orders of the SAME entry signal are one lot's scale-in,
    not a shared position - the exclusivity set stays ``{a}``."""
    import uuid as _uuid

    a = str(_uuid.uuid4())
    adapter = _positions_adapter([_open_position(position_id=10, volume=500)])
    _stub_resolver(
        monkeypatch,
        adapter,
        {
            10: _position_orders(
                _position_order(100, a), _position_order(101, a)
            )
        },
    )

    resolution = asyncio.run(adapter.resolve_owned_positions({a}))

    assert resolution.owned_position_ids == (10,)
    assert resolution.unresolved == ()


def test_resolve_owned_positions_unreadable_book_raises() -> None:
    """An unreadable position book closes nothing: the error propagates."""
    adapter = _positions_adapter([])

    async def _explode():
        raise RuntimeError("reconcile failed")

    adapter._fetch_open_positions = _explode

    with pytest.raises(RuntimeError, match="reconcile failed"):
        asyncio.run(adapter.resolve_owned_positions({"a-signal"}))


def _close_positions_adapter(positions):
    adapter = _positions_adapter(positions)
    adapter._ProtoOAClosePositionReq = SimpleNamespace
    sent: list = []

    async def _fetch_open_positions():
        # A copy: a sweep iterates this snapshot while the broker fills closes.
        return list(positions)

    async def _send(request, **kwargs):
        sent.append(request)
        # The broker fills the close it accepted (#627: a sweep counts a close
        # only once a fresh position read no longer lists the position).
        positions[:] = [p for p in positions if p.positionId != request.positionId]
        return SimpleNamespace()

    adapter._fetch_open_positions = _fetch_open_positions
    adapter._send_request_with_refresh_retry = _send
    return adapter, sent


def test_close_positions_closes_only_the_named_positions() -> None:
    """Only the requested ids get a ClosePositionReq; the rest are untouched."""
    adapter, sent = _close_positions_adapter(
        [
            _open_position(position_id=10, volume=5000),
            _open_position(position_id=11, volume=6000),
            _open_position(position_id=12, volume=7000),
        ]
    )

    outcome = asyncio.run(adapter.close_positions([10, 12]))

    assert outcome.complete
    assert outcome.completed == 2
    assert [(req.positionId, req.volume) for req in sent] == [(10, 5000), (12, 7000)]


def test_close_positions_reports_a_missing_id_as_unknown() -> None:
    """A requested id absent from the post-resolve refetch is ``unknown``.

    The caller resolved it as owned moments ago; "not seen" may be a position
    that hit its broker SL/TP inside the window, or a truncated read. One
    extra unstamped tick is cheap; stamping ``stopped_enforced_at`` over live
    exposure is not.
    """
    adapter, sent = _close_positions_adapter([_open_position(position_id=10)])

    outcome = asyncio.run(adapter.close_positions([10, 99]))

    assert outcome.completed == 1
    assert outcome.unknown == ("position:99:not-open",)
    assert outcome.complete is False
    assert [req.positionId for req in sent] == [10]


def test_close_positions_rebuilds_the_book_maps_from_the_snapshot() -> None:
    """After a scoped close the book maps are rebuilt from the fresh position
    fetch minus the closes: the closed ids drop out, and so does any id a
    sibling flattened between resolution and this sweep - the pre-close maps
    are not subtracted from, they are replaced."""
    adapter, _ = _close_positions_adapter(
        [
            _open_position(position_id=10, volume=5000),
            _open_position(position_id=11, volume=6000),
        ]
    )
    # Id 12 is stale: the maps still advertise it but the fresh fetch does
    # not - a sibling's exit closed it in between.
    adapter._position_ids_by_symbol = {"EURUSD": (10, 11, 12)}
    adapter._position_volumes = {10: 5000, 11: 6000, 12: 7000}
    adapter._position_orders_cache[10] = (0.0, object(), 5000, None)
    adapter._position_orders_cache[11] = (0.0, object(), 6000, None)
    adapter._position_orders_cache[12] = (0.0, object(), 7000, None)

    outcome = asyncio.run(adapter.close_positions([10]))

    assert outcome.complete
    assert adapter._position_ids_by_symbol == {"EURUSD": (11,)}
    assert adapter._position_volumes == {11: 6000}
    # Only this sweep's own close is evicted from the orders cache: id 12 is
    # absent from the fresh snapshot but may still be open (a truncated read
    # cannot be told from a sibling's close), and the cache's own staleness
    # guard handles a genuinely dead entry.
    assert set(adapter._position_orders_cache) == {11, 12}


def test_close_positions_reports_unusable_ids_as_unidentified() -> None:
    adapter, sent = _close_positions_adapter([_open_position(position_id=10)])

    outcome = asyncio.run(adapter.close_positions([0, -3, "junk", True]))

    assert outcome.complete is False
    assert outcome.unidentified == (
        "position-id:0",
        "position-id:-3",
        "position-id:'junk'",
        "position-id:True",
    )
    assert sent == []


def test_close_position_proto_reports_an_unreadable_position_id() -> None:
    """A position row whose id cannot be parsed is ``unidentified`` - never
    a ``ClosePositionReq`` built on ``positionId=0`` (#422 S6/#14)."""
    adapter = _positions_adapter([])
    adapter._ProtoOAClosePositionReq = SimpleNamespace
    sent: list = []

    async def _send(request, **kwargs):
        sent.append(request)
        return SimpleNamespace()

    adapter._send_request_with_refresh_retry = _send

    for bad_id in (None, "junk", 0, -4, True):
        bucket, _label = asyncio.run(
            adapter._close_position_proto(
                SimpleNamespace(
                    positionId=bad_id,
                    tradeData=SimpleNamespace(volume=5000),
                )
            )
        )
        assert bucket == "unidentified", bad_id

    assert sent == []


# ── #721: an unreadable executedVolume must not abort a cancel sweep ───────────────────────


def _book_order_with_executed(order_id: int, executed: object, **kwargs: int) -> SimpleNamespace:
    order = _book_order(order_id, **kwargs)
    order.executedVolume = executed
    return order


def test_cancel_orders_by_symbol_cancels_an_unreadable_executed_volume_as_executed(
    monkeypatch, caplog
) -> None:
    """#721: ``executedVolume="junk"`` on one named order used to be read as 0.0; after the
    payload change it raises, and without a per-item handler that raise aborted the sweep for
    every ref. A sweep must still stop the exposure, so the order is CANCELLED, and since an
    unreadable volume cannot show it was fill-less it is reported ``executed`` (the runner does
    not free its cap slot, as with Alpaca's ``_order_has_executed_qty``). The clean order beside
    it is cancelled as before and stays out of ``executed``."""
    adapter, cancelled = _cancel_test_adapter(
        monkeypatch,
        [
            _book_order_with_executed(1, "junk"),
            _book_order_with_executed(2, 0),
        ],
    )

    with caplog.at_level("ERROR"):
        outcome = asyncio.run(adapter.cancel_orders_by_symbol({"EURUSD": {"1", "2"}}))

    assert sorted(cancelled) == [1, 2]
    assert outcome.completed == 2
    assert outcome.executed == ("1",)
    assert outcome.unknown == ()
    assert outcome.unmatched == ()
    assert outcome.complete is True
    alerts = [
        record
        for record in caplog.records
        if getattr(record, "data", {}).get("alert") == "unreadable_broker_order"
    ]
    assert len(alerts) == 1


def test_cancel_orders_cancels_an_unreadable_executed_volume_and_keeps_going(
    monkeypatch,
) -> None:
    adapter, cancelled = _cancel_test_adapter(
        monkeypatch,
        [
            _book_order_with_executed(1, "junk"),
            _book_order_with_executed(2, 500_000),
            _book_order_with_executed(3, 0),
        ],
    )

    outcome = asyncio.run(adapter.cancel_orders({"1", "2", "3"}, symbol="EURUSD"))

    assert sorted(cancelled) == [1, 2, 3]
    assert outcome.completed == 3
    # The unreadable order and the readable partial fill are both "executed"; the clean one is not.
    assert outcome.executed == ("1", "2")


# ── #422 round 2: mutation-survivor pins ─────────────────────────────────────


def test_cancel_orders_by_symbol_reports_a_cross_symbol_ref_collision(monkeypatch) -> None:
    """A ref under EURUSD naming an order that lives on GBPUSD cannot be
    proven this sweep's to cancel: unidentified, never silently skipped."""
    adapter, cancelled = _cancel_test_adapter(monkeypatch, [_book_order(7, symbol_id=200)])

    outcome = asyncio.run(adapter.cancel_orders_by_symbol({"EURUSD": {"7"}}))

    assert cancelled == []
    assert outcome.unidentified == ("order:7",)


def test_cancel_orders_by_symbol_ignores_a_terminal_cross_symbol_collision(
    monkeypatch,
) -> None:
    """A filled/cancelled order whose stale id collides with another
    symbol's ref cannot still fill, so it must not block the stamp."""
    adapter, cancelled = _cancel_test_adapter(
        monkeypatch,
        [_book_order(7, symbol_id=200, status=2)],
    )

    outcome = asyncio.run(adapter.cancel_orders_by_symbol({"EURUSD": {"7"}}))

    assert cancelled == []
    assert outcome.unidentified == ()
    assert outcome.complete is True


def test_cancel_orders_by_symbol_never_cancels_a_foreign_client_order_id(monkeypatch) -> None:
    """A broker-order-id ref must not cancel an order whose clientOrderId
    names a signal the stopped deployment does not own - the account may
    have been repointed to a sibling deployment since the ref was stored."""
    foreign, cancelled_foreign = _cancel_test_adapter(
        monkeypatch,
        [_book_order(7, client_order_id="sibling-signal")]
    )
    outcome = asyncio.run(
        foreign.cancel_orders_by_symbol({"EURUSD": {"7"}})
    )
    assert cancelled_foreign == []
    assert outcome.complete is True

    # An empty clientOrderId (broker-assigned id) stays matchable.
    anon, cancelled_anon = _cancel_test_adapter(monkeypatch, [_book_order(7)])
    outcome = asyncio.run(anon.cancel_orders_by_symbol({"EURUSD": {"7"}}))
    assert cancelled_anon == [7]
    assert outcome.completed == 1

    # A clientOrderId equal to the ref itself still matches.
    own, cancelled_own = _cancel_test_adapter(
        monkeypatch,
        [_book_order(7, client_order_id="7")]
    )
    outcome = asyncio.run(own.cancel_orders_by_symbol({"EURUSD": {"7"}}))
    assert cancelled_own == [7]
    assert outcome.completed == 1


def test_cancel_orders_by_symbol_verifies_id_only_matches_on_this_account(
    monkeypatch,
) -> None:
    """A broker-order-id ref with a blank clientOrderId is only cancelled
    when the order id resolves, on THIS account, to this deployment's own
    signal - after a repoint a stale persisted id can collide with a foreign
    working order the clientOrderId guard cannot catch (#422 review)."""
    adapter, cancelled = _cancel_test_adapter(monkeypatch, [_book_order(7)])
    # The id resolves to a signal that is NOT in this deployment's refs
    # (a sibling's, or nothing at all): unidentified, never cancelled.
    monkeypatch.setattr(
        "live_runner.ctrader_adapter.find_live_signal_id_by_broker_order_id",
        lambda _account_id, _broker_order_id: "sibling-signal-id",
    )
    outcome = asyncio.run(adapter.cancel_orders_by_symbol({"EURUSD": {"7"}}))
    assert cancelled == []
    assert outcome.unidentified == ("order:7",)

    monkeypatch.setattr(
        "live_runner.ctrader_adapter.find_live_signal_id_by_broker_order_id",
        lambda _account_id, _broker_order_id: None,
    )
    outcome = asyncio.run(adapter.cancel_orders_by_symbol({"EURUSD": {"7"}}))
    assert cancelled == []
    assert outcome.unidentified == ("order:7",)


def test_cancel_orders_by_symbol_skips_position_protections(monkeypatch) -> None:
    """An SL/TP protection named by a ref is never cancelled and never
    reported: protections belong to the orphaned-protection sweep."""
    adapter, cancelled = _cancel_test_adapter(
        monkeypatch,
        [
            _book_order(7, order_type=5, client_order_id="prot"),
            _book_order(8),
        ]
    )

    outcome = asyncio.run(
        adapter.cancel_orders_by_symbol({"EURUSD": {"prot", "8"}})
    )

    assert cancelled == [8]
    assert outcome.unidentified == ()
    assert outcome.unknown == ()
    assert outcome.failed == ()


def test_cancel_orders_by_symbol_refused_cancel_is_failed_not_dropped(
    monkeypatch,
) -> None:
    """A broker refusal inside the grouped sweep lands in ``failed`` and the
    remaining refs are still attempted - same contract as the per-symbol path."""
    adapter, cancelled = _cancel_test_adapter(
        monkeypatch,
        [_book_order(1), _book_order(2)],
    )

    async def _cancel(order_id: int) -> None:
        if order_id == 1:
            raise CTraderApiError("TRADING_BAD_VOLUME", "refused")
        cancelled.append(order_id)

    adapter._cancel_order_id = _cancel

    outcome = asyncio.run(adapter.cancel_orders_by_symbol({"EURUSD": {"1", "2"}}))

    assert cancelled == [2]
    assert outcome.completed == 1
    assert outcome.failed == ("1",)
    assert outcome.complete is False


def test_cancel_orders_still_cancels_through_the_grouped_sweep(monkeypatch) -> None:
    """The per-symbol entry point delegates to the grouped pass."""
    adapter, cancelled = _cancel_test_adapter(
        monkeypatch,
        [_book_order(1, client_order_id="sig-1")]
    )

    outcome = asyncio.run(adapter.cancel_orders({"sig-1"}, symbol="EURUSD"))

    assert cancelled == [1]
    assert outcome.completed == 1


def test_close_positions_reports_a_refused_close_as_failed() -> None:
    adapter, _ = _close_positions_adapter(
        [_open_position(position_id=10, volume=5000)]
    )

    async def _proto(position):
        return "failed", "position:10"

    adapter._close_position_proto = _proto

    outcome = asyncio.run(adapter.close_positions([10]))

    assert outcome.completed == 0
    assert outcome.failed == ("position:10",)
    assert outcome.complete is False


def test_close_positions_clears_book_maps_when_the_post_close_refetch_fails() -> None:
    """A failed post-close refetch must not reuse the known-stale pre-close
    snapshot: a sibling may have flattened a position during the close
    round-trips, and a lingering id could pin an exit to a dead - or
    volume-coincidentally-live - position. The book maps fail closed
    empty, the open-timestamp map included."""
    positions = [
        _open_position(position_id=10, volume=5000),
        _open_position(position_id=11, volume=6000),
    ]
    adapter, _ = _close_positions_adapter(positions)
    # The open-timestamp map is a position-book map too - #590's
    # flatten_symbols shares this helper - so the failure branch must clear
    # it as well: a surviving id may not keep serving an exit window.
    adapter._position_open_ms = {10: 1_700_000_000_000, 11: 1_700_000_000_000}
    calls = {"n": 0}
    real_fetch = adapter._fetch_open_positions

    async def _fetch():
        calls["n"] += 1
        # Read 1 is the sweep's pre-close snapshot, read 2 the close
        # confirmation (#627); the post-close book rebuild is read 3.
        if calls["n"] > 2:
            raise RuntimeError("reconnect")
        return await real_fetch()

    adapter._fetch_open_positions = _fetch

    outcome = asyncio.run(adapter.close_positions([10]))

    assert outcome.complete
    assert adapter._position_ids_by_symbol == {}
    assert adapter._position_volumes == {}
    assert adapter._position_open_ms == {}


def test_position_order_window_anchors_at_the_open_timestamp() -> None:
    from live_runner.reconciliation.ctrader_scan import (
        BROKER_CLOSE_RECONCILE_OPEN_MARGIN_MS,
    )

    adapter = _positions_adapter([])
    position = _open_position(position_id=10)
    position.tradeData.openTimestamp = 1_700_000_000_000

    window = adapter._position_order_window(position)

    assert window is not None
    assert window[0] == (
        1_700_000_000_000 - BROKER_CLOSE_RECONCILE_OPEN_MARGIN_MS
    )
    assert window[1] >= window[0]

    unreadable = _open_position(position_id=11)
    unreadable.tradeData.openTimestamp = "junk"
    assert adapter._position_order_window(unreadable) is None


def test_position_orders_cache_revalidates_when_the_window_changes() -> None:
    """A cached order list taken under a different ``from`` bound is never
    reused: a narrower window can miss the oldest opener row."""
    import time as _time

    adapter = _positions_adapter([])
    adapter._position_volumes[10] = 500
    fetched: list[object] = []

    async def _fetch(position_id, **kwargs):
        fetched.append(kwargs.get("from_timestamp_ms"))
        return object()

    adapter._fetch_position_orders = _fetch
    adapter._position_orders_cache[10] = (
        _time.monotonic(), "cached-orders", 500, 1000
    )

    first = asyncio.run(
        adapter._position_orders_for_exit_target(
            10, order_window=(1000, 2000)
        )
    )
    assert first == "cached-orders"
    assert fetched == []

    second = asyncio.run(
        adapter._position_orders_for_exit_target(
            10, order_window=(2000, 3000)
        )
    )
    assert fetched == [2000]
    assert second != "cached-orders"

    third = asyncio.run(
        adapter._position_orders_for_exit_target(
            10, order_window=(2000, 3000)
        )
    )
    assert fetched == [2000]
    assert third is second


def test_resolve_owned_positions_unreadable_order_list_is_unresolved_only_for_that_position(
    monkeypatch,
) -> None:
    """One position's order-list failure marks that position unresolved;
    the rest are still attributed."""
    import uuid as _uuid

    owned = str(_uuid.uuid4())
    foreign = str(_uuid.uuid4())
    adapter = _positions_adapter(
        [
            _open_position(position_id=10, volume=500),
            _open_position(position_id=11, volume=500),
        ]
    )
    _stub_resolver(
        monkeypatch,
        adapter,
        {
            10: _position_orders(_position_order(100, owned)),
            11: _position_orders(_position_order(101, foreign)),
        },
    )
    real_fetch = adapter._fetch_position_orders

    async def _fetch(position_id, **kwargs):
        if int(position_id) == 11:
            raise RuntimeError("order list unreadable")
        return await real_fetch(position_id, **kwargs)

    adapter._fetch_position_orders = _fetch

    resolution = asyncio.run(adapter.resolve_owned_positions({owned}))

    assert resolution.owned_position_ids == (10,)
    assert resolution.unresolved == ("position-id:11:order-list-error",)
    assert resolution.foreign_position_ids == ()


def test_resolve_owned_positions_foreign_only_openers_are_foreign_not_owned(
    monkeypatch,
) -> None:
    import uuid as _uuid

    owned = str(_uuid.uuid4())
    foreign = str(_uuid.uuid4())
    adapter = _positions_adapter([_open_position(position_id=12, volume=500)])
    _stub_resolver(
        monkeypatch,
        adapter,
        {12: _position_orders(_position_order(100, foreign))},
    )

    resolution = asyncio.run(adapter.resolve_owned_positions({owned}))

    assert resolution.owned_position_ids == ()
    assert resolution.unresolved == ()
    assert resolution.foreign_position_ids == (12,)
    assert not resolution.blocks_stamp


def test_resolve_owned_positions_owned_plus_unattributed_opener_is_unresolved(
    monkeypatch,
) -> None:
    """An owned opener mixed with an opener no signal claims is not proof
    of exclusive ownership: unresolved, never owned."""
    import uuid as _uuid

    owned = str(_uuid.uuid4())
    adapter = _positions_adapter([_open_position(position_id=11, volume=500)])
    _stub_resolver(
        monkeypatch,
        adapter,
        {
            11: _position_orders(
                _position_order(100, owned),
                _position_order(101, "manual-opener"),
            )
        },
    )

    resolution = asyncio.run(adapter.resolve_owned_positions({owned}))

    assert resolution.owned_position_ids == ()
    assert resolution.unresolved == ("position-id:11:openers-not-exclusive",)


def test_close_positions_rejects_boolean_ids() -> None:
    """``bool`` is an ``int`` subclass, not a position id: True/False are
    unidentified and no ClosePositionReq is sent."""
    adapter, sent = _close_positions_adapter([_open_position(position_id=1)])

    outcome = asyncio.run(adapter.close_positions([True, False]))

    assert outcome.unidentified == ("position-id:True", "position-id:False")
    assert outcome.completed == 0
    assert sent == []


def test_resolve_owned_positions_requests_the_window_anchored_at_open(
    monkeypatch,
) -> None:
    """B2: a long-held position's opener is older than the broker's default
    "recent" order list, so ``resolve_owned_positions`` must fetch the order
    list with the explicit ``(from, to)`` window built from the position's
    own ``tradeData.openTimestamp``. The stub honours ``from_timestamp_ms``
    the way the broker does: the opener is only returned when the bound is
    at or below ``open_ms - margin`` - so dropping the ``order_window``
    kwarg reads the position as ``no-opening-order`` and this fails."""
    import uuid as _uuid

    from live_runner.reconciliation.ctrader_scan import (
        BROKER_CLOSE_RECONCILE_OPEN_MARGIN_MS,
    )

    owned = str(_uuid.uuid4())
    open_ms = 1_700_000_000_000
    threshold = open_ms - BROKER_CLOSE_RECONCILE_OPEN_MARGIN_MS
    position = _open_position(position_id=10, volume=500)
    position.tradeData.openTimestamp = open_ms
    adapter = _positions_adapter([position])

    seen_from: list[object] = []

    async def _fetch(position_id, **kwargs):
        from_ms = kwargs.get("from_timestamp_ms")
        seen_from.append(from_ms)
        if from_ms is None or int(from_ms) > threshold:
            # The broker's default "recent" window: the opener is absent.
            return _position_orders()
        return _position_orders(_position_order(100, owned))

    async def _signal_id(order):
        candidate = str(getattr(order, "clientOrderId", "") or "")
        try:
            _uuid.UUID(candidate)
        except (ValueError, AttributeError, TypeError):
            return None
        return candidate

    monkeypatch.setattr(adapter, "_fetch_position_orders", _fetch)
    monkeypatch.setattr(adapter, "_signal_id_for_position_order", _signal_id)

    resolution = asyncio.run(adapter.resolve_owned_positions({owned}))

    assert resolution.owned_position_ids == (10,)
    assert resolution.unresolved == ()
    assert seen_from == [threshold]


def test_close_positions_survives_an_unbuildable_surviving_row() -> None:
    """S-a: a surviving position whose row cannot be built (unmapped symbol
    id) drops out of the rebuilt book maps with a warning - the closed
    outcome still stands, this sweep's own cache entries are still evicted,
    and only the bad row is lost."""
    bad = _open_position(position_id=20, volume=7000)
    bad.tradeData.symbolId = 999
    adapter, sent = _close_positions_adapter(
        [
            _open_position(position_id=10, volume=5000),
            _open_position(position_id=11, volume=6000),
            bad,
        ]
    )
    adapter._position_orders_cache[10] = (0.0, object(), 5000, None)
    adapter._position_orders_cache[11] = (0.0, object(), 6000, None)
    adapter._position_orders_cache[20] = (0.0, object(), 7000, None)

    outcome = asyncio.run(adapter.close_positions([10]))

    assert outcome.complete
    assert outcome.completed == 1
    assert [req.positionId for req in sent] == [10]
    # The bad row is dropped; the good survivor stays mapped.
    assert adapter._position_ids_by_symbol == {"EURUSD": (11,)}
    assert adapter._position_volumes == {11: 6000}
    # Only this sweep's own close is evicted from the orders cache.
    assert set(adapter._position_orders_cache) == {11, 20}


def test_signal_id_for_position_order_never_repoints_a_named_client_order_id(
    monkeypatch,
) -> None:
    """S-b: a NON-empty ``clientOrderId`` that fails to resolve - unparseable,
    or naming a signal on another account - must NOT fall back to the
    broker-order-id lookup: the order-side cancel rule treats a foreign
    ``clientOrderId`` as proof the order is not ours, and the position side
    must agree. Only an EMPTY ``clientOrderId`` may resolve via ``orderId``."""
    import uuid as _uuid

    from live_runner import ctrader_adapter as adapter_module
    from live_runner.reconciliation import ctrader_scan as scan_module

    adapter = _positions_adapter([])
    broker_lookups: list[tuple[str, str]] = []

    def _broker_lookup(account_id, broker_order_id):
        broker_lookups.append((str(account_id), str(broker_order_id)))
        return "resolved-signal"

    monkeypatch.setattr(
        adapter_module, "find_live_signal_id_by_broker_order_id", _broker_lookup
    )
    monkeypatch.setattr(
        adapter_module, "get_live_signal_metadata", lambda _sid: {}
    )
    # Every clientOrderId that parses as a UUID belongs to ANOTHER account.
    monkeypatch.setattr(
        scan_module, "get_live_signal_account_id", lambda _sid: "other-account"
    )

    # Unparseable clientOrderId + a resolvable orderId: no fallback.
    assert (
        asyncio.run(
            adapter._signal_id_for_position_order(
                _position_order(555, "not-a-uuid")
            )
        )
        is None
    )
    # UUID clientOrderId owned by another account + resolvable orderId: no
    # fallback either.
    assert (
        asyncio.run(
            adapter._signal_id_for_position_order(
                _position_order(557, str(_uuid.uuid4()))
            )
        )
        is None
    )
    assert broker_lookups == []

    # An EMPTY clientOrderId still resolves through the broker order id.
    assert (
        asyncio.run(
            adapter._signal_id_for_position_order(_position_order(556, ""))
        )
        == "resolved-signal"
    )
    assert broker_lookups == [("46736452", "556")]


def test_resolve_owned_positions_reraises_terminal_auth_and_lost_connection(
    monkeypatch,
) -> None:
    """A terminal auth failure or a lost session on one position's order
    list must propagate out of ``resolve_owned_positions``: folding it into
    a per-position ``unresolved`` would mask the outage behind WARNINGs
    while the whole account is unreadable."""
    import uuid as _uuid

    from live_runner.ctrader_adapter import (
        CTraderAuthTerminalError,
        CTraderConnectionLostError,
    )

    for exc in (
        CTraderAuthTerminalError("token revoked", error_code="AUTH"),
        CTraderConnectionLostError("socket closed"),
    ):
        adapter = _positions_adapter(
            [_open_position(position_id=10, volume=500)]
        )

        async def _fetch(position_id, _exc=exc, **kwargs):
            raise _exc

        monkeypatch.setattr(adapter, "_fetch_position_orders", _fetch)

        with pytest.raises(type(exc)):
            asyncio.run(
                adapter.resolve_owned_positions({str(_uuid.uuid4())})
            )


# ─── An unreadable fill quantity is retained, never read as "nothing filled" (#721) ──────────


def test_stream_fill_with_an_unparseable_volume_parks_budget_free_and_books_nothing(
    isolated_db,
) -> None:
    """The stream path used to read ``filledVolume="junk"`` as 0.0 and raise the generic
    "no positive executed volume" ValueError, spending the retry budget until the listener
    died. It now raises the budget-free retention the listener parks for reconciliation."""
    from live_runner.ctrader_adapter import _BudgetFreeFillRetentionError

    database = isolated_db[0]
    signal_id = "77777777-7777-4777-8777-777777777777"
    _seed_signal(database, signal_id)
    adapter = _execution_adapter()

    with pytest.raises(_BudgetFreeFillRetentionError, match="unreadable executed volume"):
        asyncio.run(
            adapter._persist_execution_event(
                _fill_event(signal_id=signal_id, deal_id=4001, volume="junk")  # type: ignore[arg-type]
            )
        )

    assert _rows(database) == []


def test_stream_fill_with_an_unparseable_order_cumulative_is_retained_not_stored_uncapped(
    isolated_db,
) -> None:
    from live_runner.ctrader_adapter import _BudgetFreeFillRetentionError

    database = isolated_db[0]
    signal_id = "88888888-8888-4888-8888-888888888888"
    _seed_signal(database, signal_id)
    adapter = _execution_adapter()
    event = _fill_event(signal_id=signal_id, deal_id=4002, volume=500_000)
    event.order = SimpleNamespace(
        orderId=45678, clientOrderId=signal_id, executedVolume="junk"
    )

    with pytest.raises(_BudgetFreeFillRetentionError):
        asyncio.run(adapter._persist_execution_event(event))

    assert _rows(database) == []


def test_reconciliation_skips_a_deal_with_an_unparseable_volume_and_books_the_rest(
    isolated_db, caplog
) -> None:
    """One unreadable deal must not end the pass or be booked as nothing: it is alerted and
    left for the next pass, while the readable deal beside it is recovered."""
    database = isolated_db[0]
    signal_id = "99999999-9999-4999-8999-999999999999"
    _seed_signal(database, signal_id)
    adapter = _reconcile_adapter()
    bad = _recovered_deal(5001, 400_000)
    bad.filledVolume = "junk"
    good = _recovered_deal(5002, 400_000)

    with caplog.at_level("ERROR"):
        recovered = _reconcile(adapter, signal_id, [bad, good], None)

    assert recovered == 1
    assert [row[0] for row in _rows(database)] == ["ctrader:deal:5002"]
    alerts = [
        record
        for record in caplog.records
        if getattr(record, "data", {}).get("alert") == "unreadable_broker_fill"
    ]
    assert len(alerts) == 1


def test_reconciliation_skips_a_deal_when_the_order_cumulative_is_unparseable(
    isolated_db, caplog
) -> None:
    database = isolated_db[0]
    signal_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    _seed_signal(database, signal_id)
    adapter = _reconcile_adapter()

    with caplog.at_level("ERROR"):
        recovered = _reconcile(adapter, signal_id, [_recovered_deal(5003, 400_000)], "junk")  # type: ignore[arg-type]

    assert recovered == 0
    assert _rows(database) == []
    alerts = [
        record
        for record in caplog.records
        if getattr(record, "data", {}).get("alert") == "unreadable_broker_fill"
    ]
    assert len(alerts) == 1
