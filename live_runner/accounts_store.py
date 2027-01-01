"""Live account registry, balances and adapter state.

Split out of ``shared/database.py`` by owner (S01).
"""
from __future__ import annotations

from collections.abc import (
    Callable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass
from datetime import datetime
from typing import (
    Any,
)

from sqlalchemy import (
    ColumnElement,
    Integer,
    String,
    case,
    cast,
    func,
    literal,
    literal_column,
    or_,
    tuple_,
    type_coerce,
)
from sqlalchemy import select as sa_select
from sqlalchemy.engine import Row
from sqlmodel import (
    Session,
    col,
    select,
)

from shared.db.core import (
    _SQLITE_BEGIN_IMMEDIATE,  # noqa: PLC2701
    _utcnow_naive,  # noqa: PLC2701
    get_session,
    init_db,
)
from shared.db.live_models import (
    LiveAccountModel,
    LiveAdapterStateModel,
    LiveBalanceModel,
)
from shared.logging import get_logger
from shared.models import (
    LiveAccountConfig,
    LiveBalanceRecord,
)

logger = get_logger("database")





def _adapter_state_part(value: Any, field_name: str) -> str:
    """One ``live_adapter_state`` key part, or a refusal.

    ``|`` is the id separator, so a part containing it would make
    ``("a|b", "c")`` and ``("a", "b|c")`` the same row; empty parts can
    never name a row either.
    """
    normalized = str(value or "").strip()
    if not normalized:
        raise ValueError(f"adapter state {field_name} is required")
    if "|" in normalized:
        raise ValueError(
            f"adapter state {field_name} must not contain '|': it is the "
            "row-id separator"
        )
    return normalized





def _adapter_state_id(account_id: str, key: str) -> str:
    return f"{account_id}|{key}"





def get_live_adapter_state(account_id: str, key: str) -> dict[str, Any] | None:
    """The persisted value for ``(account_id, key)``, or ``None`` when unset.

    ``account_id`` is the id the account order-placement lock uses
    (``order_placement_account_id``); ``key`` is a free-form namespaced key
    under the broker prefix convention (``alpaca_…``, ``ctrader_…``).
    """
    normalized_account_id = str(account_id or "").strip()
    normalized_key = str(key or "").strip()
    if not normalized_account_id or not normalized_key:
        return None
    _adapter_state_part(normalized_account_id, "account_id")
    _adapter_state_part(normalized_key, "key")
    init_db()
    state_id = _adapter_state_id(normalized_account_id, normalized_key)
    with get_session() as session:
        record = session.get(LiveAdapterStateModel, state_id)
    if record is None or not isinstance(record.value_json, dict):
        return None
    return dict(record.value_json)





def set_live_adapter_state(
    account_id: str, key: str, value: Mapping[str, Any]
) -> None:
    """Persist ``value`` for ``(account_id, key)``, replacing any earlier one."""
    normalized_account_id = _adapter_state_part(account_id, "account_id")
    normalized_key = _adapter_state_part(key, "key")
    init_db()
    state_id = _adapter_state_id(normalized_account_id, normalized_key)
    with get_session() as session:
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        record = session.get(LiveAdapterStateModel, state_id)
        if record is None:
            record = LiveAdapterStateModel(
                id=state_id,
                account_id=normalized_account_id,
                key=normalized_key,
            )
            session.add(record)
        record.value_json = dict(value)
        record.updated_at = _utcnow_naive()
        session.add(record)
        session.commit()





def update_live_adapter_state(
    account_id: str,
    key: str,
    update: Callable[[dict[str, Any] | None], Mapping[str, Any]],
) -> dict[str, Any]:
    """Read-modify-write ``(account_id, key)`` in ONE ``BEGIN IMMEDIATE`` transaction.

    ``update`` receives the stored value (``None`` when unset) and returns the
    value to write. Holding the write lock across the read is what lets two
    writers that each merge their own part keep each other's (#692); a plain
    :func:`set_live_adapter_state` is last-writer-wins. ``update`` runs inside
    the transaction, so it must be quick and must not touch the database.
    Returns the written value.
    """
    normalized_account_id = _adapter_state_part(account_id, "account_id")
    normalized_key = _adapter_state_part(key, "key")
    init_db()
    state_id = _adapter_state_id(normalized_account_id, normalized_key)
    with get_session() as session:
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        record = session.get(LiveAdapterStateModel, state_id)
        current = (
            dict(record.value_json)
            if record is not None and isinstance(record.value_json, dict)
            else None
        )
        value = dict(update(current))
        if record is None:
            record = LiveAdapterStateModel(
                id=state_id,
                account_id=normalized_account_id,
                key=normalized_key,
            )
        record.value_json = value
        record.updated_at = _utcnow_naive()
        session.add(record)
        session.commit()
    return dict(value)


def save_live_balance(record: LiveBalanceRecord) -> None:
    init_db()
    with get_session() as session:
        session.add(LiveBalanceModel.from_live_balance(record))
        session.commit()





def list_live_accounts() -> list[LiveAccountConfig]:
    init_db()
    with get_session() as session:
        rows = session.exec(select(LiveAccountModel).order_by(col(LiveAccountModel.id).asc())).all()
    return [row.to_live_account() for row in rows]





def get_live_account(account_id: str) -> LiveAccountConfig | None:
    init_db()
    with get_session() as session:
        row = session.get(LiveAccountModel, account_id)
        if row is None:
            return None
    return row.to_live_account()





def _optional_trimmed(value: str | None) -> str | None:
    """Return a stripped non-empty string, else ``None``."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None





def _create_live_account_record(
    session: Session,
    account_id: str,
    broker: str,
    *,
    name: str,
    ctid: str | None,
    broker_login: str | None,
    is_demo: bool | None = None,
) -> LiveAccountConfig:
    """Insert a brand-new live account row."""
    # Lazy: keeps the kill-switch scope rules in control_state without an import cycle.
    from live_runner.control_state import _assert_not_reserved_kill_switch_scope

    _assert_not_reserved_kill_switch_scope(account_id)
    account = LiveAccountModel(
        id=account_id,
        broker=broker,
        name=name or account_id,
        ctid=_optional_trimmed(ctid),
        broker_login=_optional_trimmed(broker_login),
        is_demo=bool(is_demo),
    )
    session.add(account)
    session.commit()
    session.refresh(account)
    return account.to_live_account()





def _apply_live_account_updates(
    session: Session,
    current: LiveAccountModel,
    *,
    broker: str,
    name: str,
    ctid: str | None,
    broker_login: str | None,
    is_demo: bool | None = None,
) -> bool:
    """Overwrite non-empty fields on an existing live account row."""
    changed = False
    if broker and current.broker != broker:
        current.broker = broker
        changed = True
    if name and current.name != name:
        current.name = name
        changed = True
    normalized_ctid = _optional_trimmed(ctid)
    if ctid is not None and current.ctid != normalized_ctid:
        current.ctid = normalized_ctid
        changed = True
    normalized_broker_login = _optional_trimmed(broker_login)
    if broker_login is not None and current.broker_login != normalized_broker_login:
        current.broker_login = normalized_broker_login
        changed = True
    if is_demo is not None and bool(current.is_demo) != bool(is_demo):
        current.is_demo = bool(is_demo)
        changed = True
    if changed:
        session.add(current)
        session.commit()
        session.refresh(current)
    return changed





def ensure_live_account(
    account_id: str,
    broker: str,
    *,
    name: str = "",
    ctid: str | None = None,
    broker_login: str | None = None,
    is_demo: bool | None = None,
) -> LiveAccountConfig:
    init_db()
    with get_session() as session:
        current = session.get(LiveAccountModel, account_id)
        if current is None:
            return _create_live_account_record(
                session,
                account_id,
                broker,
                name=name,
                ctid=ctid,
                broker_login=broker_login,
                is_demo=is_demo,
            )

        _apply_live_account_updates(
            session,
            current,
            broker=broker,
            name=name,
            ctid=ctid,
            broker_login=broker_login,
            is_demo=is_demo,
        )
        return current.to_live_account()





def register_live_account_if_absent(
    account_id: str,
    broker: str,
    *,
    name: str = "",
    ctid: str | None = None,
    broker_login: str | None = None,
    is_demo: bool | None = None,
) -> bool:
    """Insert the account row only when it does not exist, and never modify an existing one.

    The existence check and the insert share one session, so there is no gap in which another
    writer can be overwritten: if a row appears before the insert, the insert fails on the primary
    key and the error propagates, leaving that row exactly as it was. Returns ``True`` when this
    call created the row.
    """
    init_db()
    with get_session() as session:
        if session.get(LiveAccountModel, account_id) is not None:
            return False
        _create_live_account_record(
            session,
            account_id,
            broker,
            name=name,
            ctid=ctid,
            broker_login=broker_login,
            is_demo=is_demo,
        )
    return True





def upsert_live_accounts(accounts: list[LiveAccountConfig]) -> None:
    """Persist what discovery reported, without erasing what it did not.

    Discovery only sees what the broker answered. A missing ``broker_login`` or
    ``ctid`` therefore means "not observed this time", not "forget it": those two
    fields are the identity a deployment is armed against, so writing ``None``
    over them would silently unarm an account that is still trading.
    """
    init_db()
    with get_session() as session:
        # Lazy: keeps the kill-switch scope rules in control_state without an import cycle.
        from live_runner.control_state import _assert_not_reserved_kill_switch_scope

        for account in accounts:
            try:
                _assert_not_reserved_kill_switch_scope(account.id)
            except ValueError as exc:
                # Discovery data, not an operator request: refusing the whole
                # batch would stop every other account from being persisted, and
                # one unusable row is not worth that.
                logger.error(
                    "Refusing to store a live account whose id collides with the "
                    "reserved kill switch scope: %r",
                    account.id,
                    extra={"data": {"account_id": str(account.id), "error": str(exc)}},
                )
                continue
            current = session.get(LiveAccountModel, account.id)
            if current is None:
                session.add(LiveAccountModel.from_live_account(account))
                continue
            current.broker = account.broker
            current.name = account.name
            if account.ctid is not None:
                current.ctid = account.ctid
            if account.broker_login is not None:
                current.broker_login = account.broker_login
            session.add(current)
        session.commit()





def list_live_balances(
    account_id: str, *, max_points: int | None = None
) -> Sequence[Row[tuple[str, str, datetime, float, float]]]:
    """An account's balance history, oldest first, as plain column rows.

    An account accumulates well over 100k snapshots, so no ORM object or
    ``LiveBalanceRecord`` is built per row (#786). Each row has the record's
    attributes; ``id`` is the stored string form of its UUID.

    A history longer than ``max_points`` (at least 2) is reduced to at most that many rows:
    the first and the last one, and from each of the equal buckets in between the first row
    with its lowest and with its highest equity, so the curve's ends and extremes survive.
    SQLite picks them, because fetching the whole history takes the interpreter lock per row.
    """
    init_db()
    row_columns = (
        col(LiveBalanceModel.id),
        col(LiveBalanceModel.account_id),
        col(LiveBalanceModel.timestamp),
        col(LiveBalanceModel.balance),
        col(LiveBalanceModel.equity),
    )
    oldest_first = (col(LiveBalanceModel.timestamp).asc(), col(LiveBalanceModel.id).asc())
    of_account = col(LiveBalanceModel.account_id) == account_id
    with get_session() as session:
        # SQLAlchemy's select: SQLModel's has no overload for five columns.
        connection = session.connection()
        if max_points is None or (
            connection.execute(
                sa_select(func.count()).select_from(LiveBalanceModel).where(of_account)
            ).scalar_one()
            <= max_points
        ):
            return connection.execute(
                sa_select(*row_columns).where(of_account).order_by(*oldest_first)
            ).all()

        buckets = (max_points - 2) // 2
        numbered = (
            sa_select(
                *row_columns,
                (func.row_number().over(order_by=oldest_first) - 1).label("position"),
                (func.count().over() - 1).label("last"),
            )
            .where(of_account)
            .subquery()
        )
        position, last = numbered.c.position, numbered.c.last
        # Integer division: bucket b holds the rows from 1 + b * (last - 1) // buckets on.
        bucketed = sa_select(
            numbered,
            case(
                (position == 0, -1),
                (position == last, buckets),
                else_=(position * buckets - 1) // (last - 1),
            ).label("bucket"),
        ).subquery()
        ranked = sa_select(
            bucketed,
            func.row_number()
            .over(
                partition_by=bucketed.c.bucket,
                order_by=(bucketed.c.equity.asc(), bucketed.c.position),
            )
            .label("low_rank"),
            func.row_number()
            .over(
                partition_by=bucketed.c.bucket,
                order_by=(bucketed.c.equity.desc(), bucketed.c.position),
            )
            .label("high_rank"),
        ).subquery()
        kept = or_(ranked.c.low_rank == 1, ranked.c.high_rank == 1)
        if buckets == 0:
            kept = ranked.c.position.in_((0, ranked.c.last))
        return connection.execute(
            sa_select(
                ranked.c.id,
                ranked.c.account_id,
                ranked.c.timestamp,
                ranked.c.balance,
                ranked.c.equity,
            )
            .where(kept)
            .order_by(ranked.c.position)
        ).all()


#: A number per snapshot from its row and values. Their sum tells a late, a removed and a
#: corrected snapshot apart, also when the number of rows stays the same. Each value counts
#: with a weight of its row and column, so that swapped values change the sum too. It is a
#: checksum: a change that leaves it equal is possible, but only by coincidence.
_BALANCE_CONTENT: ColumnElement[int] = literal_column(
    "(live_balances.rowid * 1000003"
    " + CAST(live_balances.balance * 1000000 AS INTEGER) % 2147483647"
    " * (live_balances.rowid % 65521 + 1)"
    " + CAST(live_balances.equity * 1000000 AS INTEGER) % 2147483647"
    " * (live_balances.rowid % 65519 + 65537)) % 2147483647",
    Integer,
)


@dataclass(frozen=True)
class LiveBalanceCurve:
    """An account's balance history, or only what was added since an earlier read."""

    #: ``(unix second, balance, equity, content, stored timestamp, id)`` per snapshot,
    #: oldest first.
    rows: Sequence[Row[tuple[int, float, float, int, str, str]]]
    #: Pass as ``after`` to read only newer snapshots; ``None`` without a snapshot.
    cursor: str | None
    #: True: ``rows`` follow the history read before. False: ``rows`` are the whole history.
    continues: bool


def read_live_balance_curve(account_id: str, after: str | None = None) -> LiveBalanceCurve:
    """The balance history from its start, or from ``after``, the cursor of an earlier read.

    A cursor names the newest snapshot of that read, and the number and content of all up to it.
    When one of them was added, removed or changed since, the whole history is returned.
    """
    init_db()
    # The stored text of the timestamp: it sorts like the time and needs no parsing per row.
    timestamp = type_coerce(col(LiveBalanceModel.timestamp), String)
    row_id = col(LiveBalanceModel.id)
    position = tuple_(timestamp, row_id)
    history = (
        sa_select(
            # Cut to the second first: SQLite would round 59.9996 up to the next minute.
            cast(func.strftime("%s", func.substr(timestamp, 1, 19)), Integer),
            col(LiveBalanceModel.balance),
            col(LiveBalanceModel.equity),
            _BALANCE_CONTENT,
            timestamp,
            row_id,
        )
        .where(col(LiveBalanceModel.account_id) == account_id)
        .order_by(timestamp.asc(), row_id.asc())
    )
    known, _, newest = (after or "").partition("|")
    newest_timestamp, _, newest_id = newest.partition("|")
    count = content = 0
    with get_session() as session:
        connection = session.connection()
        if newest_id:
            reached = tuple_(literal(newest_timestamp), literal(newest_id))
            count, content = connection.execute(
                sa_select(func.count(), func.coalesce(func.sum(_BALANCE_CONTENT), 0))
                .select_from(LiveBalanceModel)
                .where(col(LiveBalanceModel.account_id) == account_id)
                .where(position <= reached)
            ).one()
        continues = count > 0 and known == f"{count}.{content}"
        rows = connection.execute(
            history.where(position > reached) if continues else history
        ).all()
    if not continues:
        count = content = 0
    cursor = None
    if rows:
        content += sum(row[3] or 0 for row in rows)
        cursor = f"{count + len(rows)}.{content}|{rows[-1][4]}|{rows[-1][5]}"
    return LiveBalanceCurve(rows, cursor or (after if continues else None), continues)


def _latest_live_balance(session: Session, account_id: str) -> LiveBalanceRecord | None:
    """One seek in ``ix_live_balances_account_timestamp``; the id breaks ties."""
    row = session.exec(
        select(LiveBalanceModel)
        .where(LiveBalanceModel.account_id == account_id)
        .order_by(col(LiveBalanceModel.timestamp).desc(), col(LiveBalanceModel.id).desc())
        .limit(1)
    ).first()
    return None if row is None else row.to_live_balance()


def get_latest_live_balance(account_id: str) -> LiveBalanceRecord | None:
    normalized_account_id = str(account_id or "").strip()
    if not normalized_account_id:
        return None

    init_db()
    with get_session() as session:
        return _latest_live_balance(session, normalized_account_id)


def get_latest_live_balances(account_ids: list[str]) -> dict[str, LiveBalanceRecord]:
    """Latest balance per account; accounts without a row are left out.

    One index seek per account. A single query over all accounts has to sort
    every row they have, because the index is ordered by time only within one
    account.
    """
    normalized_ids = sorted(
        {str(item or "").strip() for item in account_ids if str(item or "").strip()}
    )
    if not normalized_ids:
        return {}

    init_db()
    latest: dict[str, LiveBalanceRecord] = {}
    with get_session() as session:
        for account_id in normalized_ids:
            record = _latest_live_balance(session, account_id)
            if record is not None:
                latest[account_id] = record
    return latest


