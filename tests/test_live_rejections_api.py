"""``GET /api/live/rejections``: refused live signals, read-only and bounded (#754)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest import mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text

import viewer.main as viewer_main_module
from shared.db import core as db_core
from shared.db.live_models import LiveSignalRejectionModel
from tests.conftest import seed_live_deployments

URL = "/api/live/rejections"
START = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)


def _seed(deployment_id: str, count: int = 1, **overrides: Any) -> None:
    with db_core.get_session() as session:
        for index in range(count):
            values: dict[str, Any] = {
                "id": f"{deployment_id}-r{index:03d}",
                "deployment_id": deployment_id,
                "signal_id": f"{deployment_id}-s{index:03d}",
                "symbol": "GBPUSD",
                "action": "buy",
                "timestamp": START + timedelta(minutes=index),
                "stage": "prepare",
                "reason": "spread wider than the stop distance",
                "gate_rejection_rule": "quote_stale",
                "metadata_json": {"api_key": "metadata-must-stay-inside"},
            }
            session.add(LiveSignalRejectionModel(**{**values, **overrides}))
        session.commit()


def _get(**params: Any) -> list[dict[str, Any]]:
    response = TestClient(viewer_main_module.app).get(URL, params=params)
    assert response.status_code == 200, response.text
    return response.json()["rejections"]


@pytest.fixture
def two_accounts(isolated_db):
    database = isolated_db[0]
    seed_live_deployments(database, ["dep-a1", "dep-a2"], account_id="acct-a")
    seed_live_deployments(database, ["dep-b1"], account_id="acct-b")


def test_a_refusal_is_returned_with_what_the_ui_needs(two_accounts):
    _seed("dep-a1")

    assert _get() == [
        {
            "id": "dep-a1-r000",
            "signal_id": "dep-a1-s000",
            "deployment_id": "dep-a1",
            "account_id": "acct-a",
            "symbol": "GBPUSD",
            "action": "buy",
            "stage": "prepare",
            "rule": "quote_stale",
            "reason": "spread wider than the stop distance",
            "timestamp": "2026-01-05T12:00:00+00:00",
            "time": START.timestamp(),
        }
    ]


def test_newest_first_and_limited(two_accounts):
    _seed("dep-a1", 5)

    assert [row["id"] for row in _get(limit=2)] == ["dep-a1-r004", "dep-a1-r003"]


def test_equal_timestamps_have_a_stable_order(two_accounts):
    _seed("dep-a1", 3, timestamp=START)

    assert [row["id"] for row in _get()] == ["dep-a1-r002", "dep-a1-r001", "dep-a1-r000"]


def test_filters_by_account_and_deployment(two_accounts):
    for deployment_id in ("dep-a1", "dep-a2", "dep-b1"):
        _seed(deployment_id)

    def deployments(**params: Any) -> set[str]:
        return {row["deployment_id"] for row in _get(**params)}

    assert deployments() == {"dep-a1", "dep-a2", "dep-b1"}
    assert deployments(account_id="acct-a") == {"dep-a1", "dep-a2"}
    assert deployments(deployment_id="dep-b1") == {"dep-b1"}
    assert deployments(account_id="acct-a", deployment_id="dep-a2") == {"dep-a2"}
    # Both filters apply: a deployment of another account is not a match.
    assert deployments(account_id="acct-a", deployment_id="dep-b1") == set()


def test_the_limit_applies_after_the_account_filter(two_accounts):
    _seed("dep-a1")
    _seed("dep-b1", 5, timestamp=START + timedelta(days=1))

    assert [row["id"] for row in _get(account_id="acct-a", limit=1)] == ["dep-a1-r000"]


def test_unknown_ids_and_an_empty_table_are_an_empty_list(two_accounts):
    assert _get() == []
    _seed("dep-a1")
    assert _get(account_id="nobody") == []
    assert _get(deployment_id="nothing") == []


def test_a_database_without_the_table_reads_as_empty(isolated_db_no_schema):
    assert _get() == []


@pytest.mark.parametrize("limit", [0, -1, 1001, "many"])
def test_an_unbounded_limit_is_refused(isolated_db, limit):
    assert TestClient(viewer_main_module.app).get(URL, params={"limit": limit}).status_code == 422


def test_missing_optional_fields_stay_null(two_accounts):
    _seed("dep-a1", gate_rejection_rule=None, reason="", stage="")

    row = _get()[0]
    assert row["rule"] is None
    assert (row["reason"], row["stage"]) == ("", "")


def test_the_read_is_bounded_in_sql_and_leaves_the_metadata_alone(two_accounts):
    """#786: never the whole history, and no JSON blob per row."""
    _seed("dep-a1", 3)
    statements: list[str] = []

    def record(_conn, _cursor, statement, _params, _context, _many) -> None:
        if "FROM live_signal_rejections" in statement:
            statements.append(statement)

    event.listen(db_core.get_engine(), "before_cursor_execute", record)
    try:
        _get(limit=2)
    finally:
        event.remove(db_core.get_engine(), "before_cursor_execute", record)

    assert len(statements) == 1
    assert "LIMIT" in statements[0]
    assert "metadata" not in statements[0]


def test_the_endpoint_writes_nothing_and_has_no_write_method(two_accounts):
    _seed("dep-a1", 2)
    client = TestClient(viewer_main_module.app)
    _get()
    for method in ("post", "put", "delete"):
        assert getattr(client, method)(URL).status_code == 405
    with db_core.get_engine().connect() as connection:
        assert connection.execute(text("SELECT COUNT(*) FROM live_signal_rejections")).scalar() == 2


def test_secrets_in_the_reason_are_redacted(two_accounts):
    _seed(
        "dep-a1",
        reason="quote failed: https://broker.example/q?token=tok-123 "
        "api_key=key-456 Bearer abc.def",
    )

    reason = _get()[0]["reason"]
    assert reason.startswith("quote failed: ")
    for secret in ("tok-123", "key-456", "abc.def"):
        assert secret not in reason


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        (
            # What ``str(APIError)`` of alpaca-py looks like inside a refusal.
            'could not read equity (APIError(\'{"buying_power":"1234.5","code":40310000,'
            '"message":"insufficient buying power"}\')); refusing',
            "could not read equity (APIError('insufficient buying power')); refusing",
        ),
        (
            'refused: {"code":1,"account":{"cash":"99.5"}} (retry)',
            "refused: [broker payload] (retry)",
        ),
        # Not JSON, so where it ends is a guess: everything from the brace on goes.
        ("refused: {'cash': 99.5} and {'more': 1}", "refused: [broker payload]"),
        ('refused: {"message":"token=tok-123"}', "refused: token=[Filtered]"),
    ],
)
def test_raw_broker_payloads_are_reduced_to_their_message(two_accounts, stored, shown):
    _seed("dep-a1", reason=stored)

    assert _get()[0]["reason"] == shown


def test_the_gate_reason_fits_but_a_huge_one_is_cut(two_accounts):
    gate_reason = (
        "Refusing live entry for GBPUSD: entry deviation gate rejected "
        "(quote_at_or_beyond_stop_loss): signed deviation 1.2000 of the SL distance "
        "(positive = toward the stop), limit +/-0.25; quote time "
        "'2026-01-05T11:59:59.123456+00:00', age 0.876543s, limit 10.0s "
        "(entry=1.25001, stop=1.24991, take_profit=1.25501, ask=1.24989)."
    )
    _seed("dep-a1", reason=gate_reason)
    _seed("dep-b1", reason="x" * 50_000)

    assert _get(deployment_id="dep-a1")[0]["reason"] == gate_reason
    assert len(_get(deployment_id="dep-b1")[0]["reason"]) == 1000


def test_only_the_start_of_a_huge_reason_is_parsed():
    """The stored text has no length limit, and one request reads up to 1000 of them."""
    from viewer.routers import live

    payload = '{"message": "market is closed", "buying_power": "123.45"}'

    assert live._public_rejection_reason(payload * 10_000).startswith("market is closed")
    with mock.patch.object(live, "_without_broker_payloads", wraps=live._without_broker_payloads) as parse:
        shown = live._public_rejection_reason('{"buying_power": "' + "9" * 1_000_000 + '"}')
    assert len(parse.call_args.args[0]) == live._REJECTION_REASON_MAX_INPUT_CHARS
    assert shown == "[broker payload]"


def test_a_deeply_nested_broker_payload_becomes_the_placeholder():
    """The parser gives up on it with a RecursionError, which must not fail the request."""
    from viewer.routers import live

    nested = '{"a": ' + "[" * 19_000
    with pytest.raises(RecursionError):
        json.loads(nested)

    assert live._public_rejection_reason(f"refused: {nested}") == "refused: [broker payload]"


def test_the_store_caps_the_rows_for_a_direct_caller(two_accounts):
    from live_runner.ledger.store import list_live_signal_rejections

    _seed("dep-a1", count=1001)

    assert len(list_live_signal_rejections(limit=5000)) == 1000
