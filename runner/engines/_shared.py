"""Shared serialization helpers for engine adapters."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from shared.lot_grid import floor_qty_to_step
from shared.models import EquityPoint, Trade
from shared.money import MoneyParseError, is_bool_value, parse_money


def serialize_meta_value(value: Any) -> Any | None:
    """Serialize a single indicator/meta value for JSON-safe storage.

    Returns ``None`` for values that carry no information (None, NaN) so
    callers can drop the key entirely. Numeric floats are rounded to 6
    decimals; numpy scalars are unwrapped via ``item()``.
    """
    if value is None:
        return None

    if isinstance(value, dict):
        return value
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, pd.Timestamp):
        return value.isoformat()

    if hasattr(value, "item"):
        try:
            value = value.item()
        except (TypeError, ValueError):
            pass

    if isinstance(value, float):
        if pd.isna(value):
            return None
        return round(value, 6)

    if isinstance(value, (int, str, bool)):
        return value

    if pd.isna(value):
        return None

    return str(value)


def resolve_bar_spread(row: pd.Series, raw_col: Any) -> float:
    """Per-bar spread surcharge in price units (shared D3 helper).

    Shared implementation of ``TradeEngine._bar_spread``: opt-in via a strategy
    parameter naming a data column with the spread in PRICE units. Default
    off (0.0). The configured name is normalized (strip + lowercase) the
    same way data columns are lowercased on load, so an uppercase config
    cannot silently price 0.0 (A-L6). A present-but-corrupt cell —
    boolean, non-finite or unparseable — refuses loudly like
    :func:`bar_price` instead of degrading to a zero spread (#615). An
    ABSENT or NaN cell of a configured spread column is not corruption:
    it is "no spread observation for this bar" and prices 0.0 — the same
    missing-data convention the OHLC cells follow, so a gap in the spread
    series degrades that bar's surcharge instead of aborting the run.
    """
    if not raw_col:
        return 0.0
    col = str(raw_col).strip().lower()
    if not col:
        return 0.0
    try:
        raw = row.get(col)
    except (AttributeError, KeyError):
        return 0.0
    if raw is None or pd.isna(raw):
        return 0.0
    if is_bool_value(raw):
        raise ValueError(
            f"spread column {col!r} at {_row_timestamp(row)!r} must be "
            f"numeric, got boolean {raw!r}"
        )
    try:
        spread = float(raw)
    except (TypeError, ValueError) as exc:
        # An unparseable cell is corrupt data, not "no spread": a silent
        # 0.0 would price fills with no slippage and no warning (#615).
        raise ValueError(
            f"spread column {col!r} at {_row_timestamp(row)!r} must be "
            f"numeric, got {raw!r}"
        ) from exc
    if not math.isfinite(spread):
        raise ValueError(
            f"spread column {col!r} at {_row_timestamp(row)!r} must be "
            f"finite, got {raw!r}"
        )
    return max(0.0, spread)


#: The four quote columns a two-sided (Dukascopy-style) feed carries. Their
#: canonical ``open/high/low/close`` counterparts are the BID series.
ASK_COLUMNS = ("ask_open", "ask_high", "ask_low", "ask_close")


def _row_cell(row: Any, column: str) -> Any:
    """``row[column]`` for mappings/Series, ``None`` when the cell is absent."""
    try:
        return row[column]
    except (KeyError, TypeError):
        try:
            return row.get(column)
        except (AttributeError, TypeError):
            return None


def _row_timestamp(row: Any) -> Any:
    try:
        timestamp = row.get("timestamp")
    except (AttributeError, TypeError):
        timestamp = None
    if timestamp is not None:
        return timestamp
    return getattr(row, "name", None)


def _bar_price_error(column: str, row: Any, raw: Any) -> ValueError:
    try:
        numeric = float(raw)
    except (TypeError, ValueError, OverflowError):
        detail = "is not a valid price"
    else:
        detail = (
            "is not finite"
            if not math.isfinite(numeric)
            else "is not a valid price"
        )
    return ValueError(
        f"{column} at {_row_timestamp(row)!r} {detail}, got {raw!r}"
    )


def _read_bar_cell(row: Any, column: str, raw: Any) -> float | None:
    """The ONE verdict on a present bar-price cell: finite float or ``None``.

    Shared by :func:`bar_price`, :func:`intrabar_price` and
    :func:`_row_value`, so the whole-bar, intrabar and ask-side reads can
    never disagree about a spelling (#682). ``None`` means *unpriced*: the
    cell is one pandas calls missing (``NaN``, ``pd.NA``, ``pd.NaT``,
    ``Decimal("NaN")``) — the missing-bar convention
    ``shared/ohlcv_store.py::_validate_ohlc_values`` allows in every OHLC
    position. Everything else must be a finite number via
    :func:`shared.money.parse_money`; booleans, ``+/-inf`` and unreadable
    cells refuse with a ``ValueError`` naming the field and bar.

    Fail-closed on text: ``pd.isna("nan")`` is False, so a *string* ``"nan"``
    (or ``" NaN "``, ``"-nan"``) is a text cell in a numeric column, not a
    missing-bar marker, and :func:`parse_money` refuses it as non-finite. A
    signalling ``Decimal("sNaN")`` makes ``pd.isna`` itself raise an
    ``ArithmeticError``; it is treated as "not missing" and refused by the
    same parse. A ``None`` cell is the caller's call (absent versus
    refused differs per reader), so callers handle it before this runs.
    """
    if isinstance(raw, float):
        # Same verdicts as below for a real float (``np.float64`` included),
        # without the generic coercion: this runs several times per bar.
        if math.isfinite(raw):
            return float(raw)
        if math.isnan(raw):
            return None
        raise _bar_price_error(column, row, raw)
    if is_bool_value(raw):
        raise _bar_price_error(column, row, raw)
    try:
        if bool(pd.isna(raw)):
            return None
    except (TypeError, ValueError, ArithmeticError):
        pass
    try:
        return parse_money(raw)
    except MoneyParseError as exc:
        raise _bar_price_error(column, row, raw) from exc


def bar_price(row: Any, column: str) -> float:
    """Required OHLC price cell as a finite float, refusing bad coercions.

    ``float(True)`` is ``1.0`` and ``float("inf")``/``float("abc")`` pass
    every downstream ``> 0``/``isfinite`` comparison trap on the exit and
    mark-to-market paths, so a present-but-unusable bar price raises a
    ``ValueError`` naming the field and bar timestamp instead of filling,
    sizing or marking on a fabricated number (#615). NaN is the one
    exception: ``shared/ohlcv_store.py::_validate_ohlc_values`` documents
    NaN as the missing-bar convention, allowed in every position, so a NaN
    cell is "unpriced", not corrupt — it propagates NaN exactly like the
    earlier ``float()`` read, comparisons stay False and the fill-bar
    fail-closed check still refuses a non-finite fill. The verdict on every
    spelling comes from :func:`_read_bar_cell`; an absent (``None``) cell
    refuses.
    """
    raw = _row_cell(row, column)
    if raw is None:
        raise _bar_price_error(column, row, raw)
    value = _read_bar_cell(row, column, raw)
    return float("nan") if value is None else value


def intrabar_price(row: Any, column: str) -> float | None:
    """OHLC cell on an intrabar sub-bar: ``None`` when unpriced, else finite.

    The intrabar walks document an unpriced sub-bar as "no chronology" — the
    caller falls back or skips rather than trading a fabricated price — so
    a NaN cell returns ``None``; an absent column stays loud (it was a
    KeyError/TypeError under the earlier ``float()`` reads, not "unpriced").
    Booleans, ``+/-inf``, text spellings of NaN and unreadable cells are
    corrupt data, not absence, and raise like :func:`bar_price` (#615).
    Both readers delegate to :func:`_read_bar_cell`, so they accept, refuse
    and treat as unpriced exactly the same cells and differ only in how
    "unpriced" is spelled (``None`` here, NaN there; #682).
    """
    raw = _row_cell(row, column)
    if raw is None:
        # An absent column/cell was a loud KeyError/TypeError under the
        # earlier float() reads — keep it loud rather than reading it as
        # "unpriced".
        raise _bar_price_error(column, row, raw)
    return _read_bar_cell(row, column, raw)


def _row_value(row: Any, column: str) -> float | None:
    """Usable finite float for ``column`` on ``row``, or ``None`` when absent.

    ``None``/NaN mean "no ask-side value" (sparse two-sided frames are
    legitimate); a present-but-unusable value raises like :func:`bar_price`
    so a boolean or corrupt ask quote cannot become ``1.0`` or silently
    degrade to the bid side (#615).
    """
    raw = _row_cell(row, column)
    if raw is None:
        return None
    return _read_bar_cell(row, column, raw)


def has_ask_side(row: Any) -> bool:
    """True when ``row`` carries usable ``ask_*`` quote columns (#472).

    A two-sided feed's canonical OHLC is the BID book and the ``ask_*``
    columns are the other side of the quote; their presence is what makes the
    engine fill and trigger on the side a real order would hit. A row without
    them (yfinance, Alpaca, dolthub, ...) has ask == bid. A present-but-corrupt
    ``ask_*`` cell (boolean, unparseable) raises here via :func:`_row_value`
    rather than counting as absent; :func:`frame_has_ask_side` is the
    frame-level presence probe and documents why it stays coarser.
    """
    # The engine's own rows know whether the frame has ask columns at all.
    has_ask_columns = getattr(type(row), "has_ask_columns", None)
    if has_ask_columns is not None and not has_ask_columns(row):
        return False
    return any(_row_value(row, column) is not None for column in ASK_COLUMNS)


def frame_has_ask_side(data: pd.DataFrame) -> bool:
    """True when ``data`` carries usable ``ask_*`` quote columns (#472).

    Frame-level counterpart of :func:`has_ask_side`: at least one of the
    four quote columns must be present AND hold a non-NaN value — an
    all-NaN ask column or an ``ask_volume``-only frame prices exactly like
    a one-sided feed. This is the single predicate the native engine's
    slippage re-resolution and the native adapter's ``price_basis``
    share, so the two can never disagree about whether a frame is
    two-sided.

    Presence probe only: a boolean ``ask_*`` cell still counts as present
    here, so the frame stays "two-sided" and the per-row :func:`_row_value`
    read refuses the corrupt cell loudly. Returning False instead would
    silently reprice the frame as one-sided (ask == bid) — the exact
    silent degradation #615 removes.
    """
    column_by_lower = {str(col).lower(): col for col in data.columns}
    ask_columns = [
        column_by_lower[name] for name in ASK_COLUMNS if name in column_by_lower
    ]
    return bool(ask_columns) and bool(
        data[ask_columns].notna().to_numpy().any()
    )


def _row_numeric_values(row: Any) -> dict[str, float]:
    """Lowercased column name -> float for each usable numeric value on ``row``."""
    values: dict[str, float] = {}
    try:
        items = row.items() if hasattr(row, "items") else []
    except (AttributeError, TypeError):
        return values
    for key, raw in items:
        if raw is None or is_bool_value(raw):
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(value):
            continue
        values[str(key).lower()] = value
    return values


def _ask_bid_spreads(values: dict[str, float]) -> list[float]:
    """Positive ask-minus-bid differences across the four quote fields."""
    diffs: list[float] = []
    for field in ("open", "high", "low", "close"):
        ask = values.get(f"ask_{field}")
        bid = values.get(field)
        if ask is None or bid is None:
            continue
        diff = ask - bid
        if diff > 0 and pd.notna(diff):
            diffs.append(diff)
    return diffs


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2.0


_QUOTE_PAIRS = tuple((ask, ask.removeprefix("ask_")) for ask in ASK_COLUMNS)
_QUOTE_FIELDS = frozenset(name for pair in _QUOTE_PAIRS for name in pair)

#: The last row index looked at and whether its quote labels are all lowercase.
#: All rows of a frame share one immutable index object, compared by identity.
_checked_index: tuple[pd.Index | None, bool] = (None, False)


def _has_plain_quote_labels(index: Any) -> bool:
    """True when no label spells a quote field in another way (``"Ask_High"``)."""
    global _checked_index
    known, plain = _checked_index
    if index is known:
        return plain
    if not isinstance(index, pd.Index):
        return False
    plain = not any(
        label not in _QUOTE_FIELDS and str(label).lower() in _QUOTE_FIELDS
        for label in index
    )
    _checked_index = (index, plain)
    return plain


def _float_quote_spreads(row: Any) -> list[float] | None:
    """:func:`_ask_bid_spreads` of a row whose quote cells are all real floats.

    Reads only the quote cells: this runs on every bar of an open position.
    ``None`` means the row needs the general reader: a quote cell of another
    type, or labels that have to be lowercased first.
    """
    if not _has_plain_quote_labels(getattr(row, "index", None)):
        return None
    spreads: list[float] = []
    for ask_field, bid_field in _QUOTE_PAIRS:
        ask = row.get(ask_field)
        bid = row.get(bid_field)
        for raw in (ask, bid):
            if raw is not None and type(raw) is not np.float64 and type(raw) is not float:
                return None
        if ask is None or bid is None or not (math.isfinite(ask) and math.isfinite(bid)):
            continue
        if ask > bid:
            spreads.append(float(ask) - float(bid))
    return spreads


def bar_spread_units(row: Any) -> float | None:
    """Per-bar ask-minus-bid spread in price units, or ``None``.

    Canonical OHLC is the bid-side series (``normalize_ohlcv_frame`` fills
    it from ``bid_*`` and the MT5-chart convention treats bid as the
    reference). For each canonical field with an ``ask_*`` counterpart the
    positive difference is a quoted spread observation; the median of the
    available observations is used so one stale column cannot dominate.
    Non-positive differences (ask-side canonical data where ``ask_*``
    merely repeats the canonical series) are ignored — they carry no
    spread information and must not produce a negative adjustment.
    """
    diffs = _float_quote_spreads(row)
    if diffs is None:
        diffs = _ask_bid_spreads(_row_numeric_values(row))
    return _median(diffs) if diffs else None


def resolve_ask_high_low(row: pd.Series, spread: float) -> tuple[float | None, float | None]:
    """Per-bar ask-side high/low in price units (shared D3 helper).

    Shared implementation of ``TradeEngine._ask_bar``: reads explicit
    ``ask_high``/``ask_low`` data columns when present, otherwise falls back
    to bid high/low plus ``spread``. ``(None, None)`` means the row carries
    no ask information at all (no ask columns and no configured spread) —
    NOT that a present bid cell was unreadable: the fallback goes through
    :func:`bar_price`, which refuses a corrupt or absent bid cell instead of
    degrading to "unavailable" (#615). Callers supply the spread they price
    with (``resolve_bar_spread``), so this helper stays free of
    engine-specific config plumbing.
    """
    ask_high = _row_value(row, "ask_high")
    ask_low = _row_value(row, "ask_low")
    if ask_high is None:
        ask_high = bar_price(row, "high") + spread
    if ask_low is None:
        ask_low = bar_price(row, "low") + spread
    return ask_high, ask_low


def resolve_ask_price(row: Any, field: str, spread: float) -> float | None:
    """Ask-side open/close of a bar in price units, or ``None``.

    Explicit ``ask_open``/``ask_close`` wins (a two-sided feed states the
    quote exactly). On a row carrying other usable ``ask_*`` values the
    quoted spread derived from the row itself prices the missing side —
    real ask data beats a configured assumption. Otherwise the ask is the
    bid plus the caller's ``spread`` (``spread_price_col``); when that is
    zero the bar carries no ask information at all — on a single-sided row
    ``None`` means "ask is the bid". ``None`` is never returned for a
    corrupt or absent bid cell: the base read goes through
    :func:`bar_price` and refuses instead (#615).
    """
    if field not in ("open", "close"):
        raise ValueError(f"field must be 'open' or 'close', got {field!r}")
    explicit = _row_value(row, f"ask_{field}")
    if explicit is not None:
        return explicit
    base = bar_price(row, field)
    if has_ask_side(row):
        # The row's own quoted spread beats a caller-supplied fallback:
        # real ask data is more faithful than a configured assumption.
        derived = bar_spread_units(row)
        if derived is not None:
            return base + derived
    if spread > 0:
        return base + spread
    return None


def _trade_equity_basis(trade: Trade, initial_capital: float) -> float:
    """Equity the trade was sized from (per-unit coefficient denominator)."""
    meta = trade.meta or {}
    risk_math = meta.get("risk_math") if isinstance(meta.get("risk_math"), dict) else {}
    for candidate in (
        meta.get("equity_at_entry"),
        risk_math.get("equity_at_entry"),
    ):
        try:
            basis = float(candidate)
        except (TypeError, ValueError):
            continue
        if basis > 0:
            return basis
    return float(initial_capital)


def _trade_stop_distance(trade: Trade) -> float | None:
    meta = trade.meta or {}
    risk_math = meta.get("risk_math") if isinstance(meta.get("risk_math"), dict) else {}
    for candidate in (risk_math.get("stop_distance"),):
        try:
            distance = float(candidate)
        except (TypeError, ValueError):
            continue
        if distance > 0:
            return distance
    return None


def _volume_grid_from_meta(trade: Trade) -> tuple[str, float, float, float] | None:
    """The ``broker_volume`` grid stamped on ``trade.meta`` (#431), validated.

    Returns ``(mode, min_volume, volume_step, unfloored_quantity)`` or
    ``None`` when the trade carries no stamp. A stamp that exists but is
    malformed — a renamed key, a missing ``volume_step``, a non-positive step,
    no size from before the floor (#806) — raises instead of silently
    disabling the re-floor: a ``refuse`` run that cannot name its grid must
    fail loudly, not publish off-grid volumes.
    """
    meta = trade.meta or {}
    stamp = meta.get("broker_volume")
    if stamp is None:
        return None
    if not isinstance(stamp, dict):
        raise ValueError(
            f"trade {trade.id}: meta['broker_volume'] must be a mapping, "
            f"got {type(stamp).__name__}"
        )
    mode = stamp.get("mode")
    try:
        min_volume = float(stamp.get("min_volume"))
        volume_step = float(stamp.get("volume_step"))
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"trade {trade.id}: meta['broker_volume'] needs numeric "
            f"min_volume/volume_step, got {stamp!r}"
        ) from exc
    if (
        mode not in ("refuse", "round_up")
        or not math.isfinite(min_volume)
        or not math.isfinite(volume_step)
        or volume_step <= 0
    ):
        raise ValueError(
            f"trade {trade.id}: malformed meta['broker_volume'] stamp "
            f"{stamp!r} — expected mode in {{'refuse','round_up'}} and "
            "volume_step > 0"
        )
    return (
        str(mode),
        min_volume,
        volume_step,
        _positive_meta_number(trade, "unfloored_quantity"),
    )


def _positive_meta_number(trade: Trade, key: str) -> float:
    stamp = (trade.meta or {}).get(key)
    try:
        if is_bool_value(stamp):
            raise TypeError("a boolean is not a number")
        value = float(stamp)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"trade {trade.id}: meta[{key!r}] must be a number, got {stamp!r}"
        ) from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError(
            f"trade {trade.id}: meta[{key!r}] must be finite and positive, "
            f"got {stamp!r}"
        )
    return value


def _lot_step_from_meta(trade: Trade) -> tuple[float, float] | None:
    """``(lot_step, unfloored_quantity)`` stamped on ``trade.meta`` (#746).

    ``None`` when the trade carries no step. A malformed stamp, or a step
    without the size from before the floor, raises for the same reason
    ``_volume_grid_from_meta`` does.
    """
    if (trade.meta or {}).get("lot_step") is None:
        return None
    return (
        _positive_meta_number(trade, "lot_step"),
        _positive_meta_number(trade, "unfloored_quantity"),
    )


#: Exit reasons an engine books AFTER its end-of-bar breaker observation:
#: the ``flatten_on_trip`` close an account loss-breaker latch fires at the
#: end of the bar, and the forced close after the last bar. The shared-equity
#: replay releases them after same-stamp entries, and the account schedule
#: observes them just after their bar
#: (``runner/engines/account_loss_breaker.py::_post_flatten_exit_legs``).
POST_OBSERVATION_EXIT_REASONS = frozenset({"loss_breaker", "end_of_data"})


def replay_shared_equity(
    trades: list[Trade],
    initial_capital: float,
    start_time: str | None = None,
) -> tuple[list[Trade], list[EquityPoint], dict[str, Any]]:
    """Replay multi-symbol trades onto one running portfolio equity (D5, A-M4).

    Per-symbol engines size every trade from the FULL starting capital, so a
    3-symbol run risks N x risk_pct with no shared limits. Position size is
    linear in equity in the risk-target and position-cap branches, so each
    trade carries a per-unit coefficient ``quantity / equity_at_entry``.
    Exception (#347): the native free-margin leverage clamp judges margin
    against the engine's own mark-to-market equity and used margin, not the
    shared-equity basis alone, so a leverage-clamped trade's re-scaled
    quantity is an approximation of what a shared-account free-margin check
    would give — see the per-symbol limitation in
    ``docs/sizing-semantics.md``. This replay
    walks all trades chronologically by entry time, re-scales quantities onto
    the running shared equity, re-prices PnL/fees from the scaled quantities
    and sums open exposure across symbols into ``trade.meta["portfolio"]``.

    Scale-invariant derived metrics (r_multiple, pnl_pct) are untouched;
    qty-proportional MAE/MFE scale with the trade; fees scale per-share.
    Trades flagged ``equity_proportional_sizing=False`` (native
    fixed-amount sizing is absolute-$) keep their quantity — exposure is
    still summed and PnL still credited, only the re-scale is skipped.
    Proportional trades carrying ``meta["broker_volume"]`` (#431) are
    re-scaled from ``meta["unfloored_quantity"]``, the size before the
    fill-time floor, and floored onto that grid once (#806); a ``refuse``-mode trade
    that lands below the minimum is dropped and counted on
    ``summary["broker_volume_dropped"]`` — a key published only when at
    least one trade carried the stamp, so rule-free replays keep the
    pre-rule key set.
    Proportional trades carrying ``meta["lot_step"]`` (#746) are re-scaled
    and floored the same way; one that lands below a single step is
    dropped and counted on ``summary["lot_step_dropped"]``, published only
    when at least one trade carried the stamp.
    Single-symbol runs must NOT call this (identity modulo rounding — the
    adapters skip the replay when ``len(symbols) == 1``).
    """
    ordered = sorted(trades, key=lambda t: (str(t.entry_time), t.id or 0))
    shared = float(initial_capital)
    # open trade id -> (notional, risk_usd) for exposure summation
    open_ledger: dict[int, tuple[float, float]] = {}
    open_notional = 0.0
    open_risk = 0.0
    peak_notional = 0.0
    peak_exposure_pct = 0.0

    # Exit events ordered by exit time release exposure AND credit realized
    # PnL back. Processed lazily: before each entry, release every trade
    # whose last exit time is before this entry time, or equal to it unless
    # that exit is booked after the bar's observation (see below) or closes a
    # trade that also opened at this stamp (#659, below). PnL is credited
    # exactly at exit time (not when the entry is processed), so simultaneous
    # entries all size from the same pre-exit equity.
    # Exits an engine books AFTER its end-of-bar observation — the
    # ``flatten_on_trip`` close an account loss-breaker latch fires at the
    # end of the bar, and the forced close after the last bar — release
    # AFTER every entry with the same stamp: that entry filled at the bar's
    # open, before the close existed. Releasing it first would re-size the
    # entry from equity the close produced later, move the bar's mark the
    # latch was judged on, and flip the latch in the next pass (#634 NB4).
    def _release_key(t: Trade) -> tuple[str, int, int]:
        last_reason = t.exits[-1].reason if t.exits else None
        late = 1 if last_reason in POST_OBSERVATION_EXIT_REASONS else 0
        return (str(t.last_exit_time or t.entry_time), late, t.id or 0)

    by_exit = sorted(ordered, key=_release_key)
    released_idx = 0
    pending_pnl: dict[int, float] = {}
    # #431: proportional trades sized under ``rules.broker_volume`` carry
    # the resolved grid in ``meta["broker_volume"]``; the re-scale below
    # must land back on it or the replay publishes a volume the broker
    # rejects. ``refuse``-mode trades that re-scale below the minimum are
    # dropped (the broker never would have booked them); ``round_up``
    # lifts them to the minimum like the sizing path does pre-cap.
    broker_volume_dropped = 0
    # ``broker_volume_dropped`` is published only when at least one input
    # trade carried the ``meta["broker_volume"]`` stamp — i.e. the run was
    # ruled — so a rule-free multi-symbol ``shared_equity`` summary keeps
    # the pre-#431 key set.
    ruled = any(
        (trade.meta or {}).get("broker_volume") is not None for trade in trades
    )
    # #746: the strategy's own ``lot_step`` grid, stamped when no
    # ``broker_volume`` rule replaces it.
    lot_step_dropped = 0
    lot_stepped = any((trade.meta or {}).get("lot_step") is not None for trade in trades)
    kept: list[Trade] = []

    # #659: a same-stamp round trip (entry and last exit at one stamp, e.g.
    # a fill-bar stop) reaches the release cursor before its own entry is
    # booked - releasing it then would miss its ledger/PnL pops for good.
    # It is deferred instead and released once a STRICTLY later entry (or
    # the final flush) arrives: every entry at that stamp filled at the
    # bar's open, before the round trip realized anything, so they all
    # size from the pre-round-trip equity whatever their id order.
    processed: set[int] = set()
    deferred: list[Trade] = []

    def _release(candidate: Trade) -> None:
        nonlocal open_notional, open_risk, shared
        booked = open_ledger.pop(candidate.id, None)
        if booked is not None:
            open_notional -= booked[0]
            open_risk -= booked[1]
        shared += pending_pnl.pop(candidate.id, 0.0)

    def _release_through(cutoff: str) -> None:
        nonlocal released_idx
        waiting: list[Trade] = []
        for candidate in deferred:
            # Invariant: a deferred trade's exit stamp equals its entry stamp,
            # so a strictly later cutoff means its entry was processed.
            if _release_key(candidate)[0] < cutoff:
                _release(candidate)
            else:
                waiting.append(candidate)
        deferred[:] = waiting
        while released_idx < len(by_exit):
            candidate = by_exit[released_idx]
            exit_key, late, _ = _release_key(candidate)
            if exit_key > cutoff or (late and exit_key == cutoff):
                break
            released_idx += 1
            if id(candidate) not in processed:
                deferred.append(candidate)
                continue
            _release(candidate)

    for trade in ordered:
        entry_key = str(trade.entry_time)
        _release_through(entry_key)
        processed.add(id(trade))
        basis = _trade_equity_basis(trade, initial_capital)
        orig_qty = float(trade.quantity or 0.0)
        proportional = bool((trade.meta or {}).get("equity_proportional_sizing", True))
        # #431: a ruled trade's re-scaled volume must stay on the broker
        # grid the sizing path enforced — the replay's equity re-scale is
        # a raw ratio, exactly like the leverage/exposure cap the sizing
        # path re-floors. ``refuse`` drops a trade that lands below the
        # minimum (live never books it); ``round_up`` lifts it, mirroring
        # the pre-cap raise. A non-positive re-scale (shared equity went
        # negative) is a drop too — no broker accepts a negative volume,
        # and ``floor_qty_to_step`` refuses one outright.
        volume_grid = (
            _volume_grid_from_meta(trade)
            if proportional and basis > 0 and orig_qty > 0
            else None
        )
        lot_grid = (
            _lot_step_from_meta(trade)
            if proportional and basis > 0 and orig_qty > 0
            else None
        )
        if proportional and basis > 0:
            unit_coeff = orig_qty / basis
            new_qty = unit_coeff * shared
            if volume_grid is not None:
                grid_mode, grid_min, grid_step, unfloored_qty = volume_grid
                new_qty = unfloored_qty / basis * shared
                if not math.isfinite(new_qty) or new_qty <= 0:
                    # A NaN shared equity propagates a NaN re-scale —
                    # drop like a non-positive volume instead of crashing
                    # ``floor_qty_to_step``.
                    broker_volume_dropped += 1
                    continue
                new_qty = floor_qty_to_step(new_qty, grid_step)
                if grid_min > 0 and new_qty < grid_min:
                    if grid_mode == "round_up":
                        new_qty = grid_min
                    else:
                        broker_volume_dropped += 1
                        continue
            elif lot_grid is not None:
                lot_step, unfloored_qty = lot_grid
                new_qty = unfloored_qty / basis * shared
                if not math.isfinite(new_qty) or new_qty <= 0:
                    new_qty = 0.0
                else:
                    new_qty = floor_qty_to_step(new_qty, lot_step)
                if new_qty <= 0:
                    lot_step_dropped += 1
                    continue
        else:
            new_qty = orig_qty
        kept.append(trade)
        scale = (new_qty / orig_qty) if orig_qty > 0 else 0.0

        direction = str(trade.direction or "LONG").upper()
        sign = 1.0 if direction == "LONG" else -1.0
        new_pnl = 0.0
        for leg in trade.exits or []:
            leg_qty = float(leg.quantity or 0.0) * scale
            # Exit legs are bookkeeping, not entry orders: they scale by
            # the same equity ratio as the position and must sum back to
            # it. Flooring each leg onto the broker step independently
            # can zero a sub-step partial leg — erasing its PnL — and
            # break ``sum(legs) == quantity``, so legs keep the legacy
            # 4-decimal round like every non-ruled trade.
            leg.quantity = round(leg_qty, 4)
            leg_pnl = sign * (float(leg.price or 0.0) - float(trade.entry_price or 0.0)) * leg_qty
            leg.pnl = round(leg_pnl, 2)
            new_pnl += leg_pnl
        # A grid-stamped quantity is already decimal-exact on the broker
        # step — ``round(..., 4)`` would push a step finer than 1e-4 back
        # off the grid the replay just enforced.
        trade.quantity = (
            new_qty
            if volume_grid is not None or lot_grid is not None
            else round(new_qty, 4)
        )
        trade.pnl = round(new_pnl, 2)
        if trade.fees is not None:
            trade.fees = round(float(trade.fees) * scale, 2)
        if trade.net_pnl is not None:
            trade.net_pnl = round(new_pnl - float(trade.fees or 0.0), 2)
        if trade.mae is not None:
            trade.mae = round(float(trade.mae) * scale, 2)
        if trade.mfe is not None:
            trade.mfe = round(float(trade.mfe) * scale, 2)

        stop_distance = _trade_stop_distance(trade)
        trade_notional = new_qty * float(trade.entry_price or 0.0)
        # Fixed-risk trades carry the declared per-unit risk (account
        # currency) they were sized with — prefer it over re-measuring a
        # stop distance the strategy may never have used (ATR stop_distance).
        per_unit_risk = (trade.meta or {}).get("sizing_risk_per_unit")
        if per_unit_risk is not None:
            trade_risk = new_qty * float(per_unit_risk)
        else:
            trade_risk = new_qty * stop_distance if stop_distance else 0.0
        if not isinstance(trade.meta, dict):
            trade.meta = {}
        trade.meta["portfolio"] = {
            "equity_at_entry": round(shared, 2),
            "open_positions": len(open_ledger),
            "open_notional_usd": round(open_notional, 2),
            "open_risk_usd": round(open_risk, 2),
        }
        open_ledger[trade.id] = (trade_notional, trade_risk)
        open_notional += trade_notional
        open_risk += trade_risk
        pending_pnl[trade.id] = (
            float(trade.net_pnl)
            if trade.net_pnl is not None
            else new_pnl - float(trade.fees or 0.0)
        )
        if shared > 0:
            peak_notional = max(peak_notional, open_notional)
            peak_exposure_pct = max(peak_exposure_pct, open_notional / shared)

    # Credit exits that fall after the last entry (no later entry releases
    # them) so the returned shared state is exact. ``by_exit`` still lists
    # dropped trades, but their ledger/pnl pops miss — a refused trade
    # never opened exposure and never realized PnL.
    _release_through("~")

    if not kept:
        summary = {
            "shared_equity": True,
            "symbols_traded": [],
            "peak_open_notional_usd": 0.0,
            "peak_exposure_pct": 0.0,
        }
        if ruled:
            summary["broker_volume_dropped"] = broker_volume_dropped
        if lot_stepped:
            summary["lot_step_dropped"] = lot_step_dropped
        return [], [], summary
    first_time = start_time or str(kept[0].entry_time)
    equity_curve: list[EquityPoint] = [
        EquityPoint(time=first_time, equity=round(float(initial_capital), 2))
    ]
    running = float(initial_capital)
    for trade in sorted(kept, key=lambda t: str(t.last_exit_time or t.entry_time)):
        net = (
            float(trade.net_pnl)
            if trade.net_pnl is not None
            else float(trade.pnl or 0.0) - float(trade.fees or 0.0)
        )
        running += net
        point = EquityPoint(
            time=str(trade.last_exit_time or trade.entry_time),
            equity=round(running, 2),
        )
        if equity_curve[-1].time == point.time:
            equity_curve[-1] = point
        else:
            equity_curve.append(point)

    summary = {
        "shared_equity": True,
        "symbols_traded": sorted({t.symbol for t in kept}),
        "peak_open_notional_usd": round(peak_notional, 2),
        "peak_exposure_pct": round(peak_exposure_pct, 6),
    }
    if ruled:
        # #431: proportional ruled trades the replay dropped because the
        # re-scaled volume fell below the broker minimum (refuse mode) —
        # reported here since ``broker_volume_refusals`` only counts
        # sizing-time refusals.
        summary["broker_volume_dropped"] = broker_volume_dropped
    if lot_stepped:
        summary["lot_step_dropped"] = lot_step_dropped
    return kept, equity_curve, summary
