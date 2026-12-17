from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import Any

from risk.config import DEFAULT_MAX_NOTIONAL_PER_TRADE, RiskConfig
from risk.models import RiskDecision, SizedOrder, TradeSignal
from shared.logging import get_logger
from shared.money import is_bool_value, parse_optional_distance
from shared.trailing import (
    RISK_ENGINE_SUPPORTED_TRAILING_MODES,
    TRAILING_MODE_NONE,
    validate_trailing_percent,
    validate_trailing_sl_config,
)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class RiskEngine:
    config: RiskConfig

    def __init__(self, config: RiskConfig | None = None):
        self.config = config or RiskConfig()

    @staticmethod
    def _place_stop(*, action: str, entry_price: float, distance: float) -> float:
        """``distance`` away from ``entry_price``: below a long, above a short."""
        entry = float(entry_price)
        if str(action).strip().lower() in {"buy", "long"}:
            return entry - distance
        return entry + distance

    def _fallback_stop_distance(
        self,
        *,
        entry_price: float,
        atr: Any = None,
        stop_distance: float | None = None,
    ) -> float:
        """The distance a fallback stop is placed at.

        A caller-supplied positive ``stop_distance`` (the strategy's own
        ATR/point distance) wins; otherwise an ``atr`` metadata value scales by
        ``default_sl_atr_multiplier``; otherwise ``fallback_stop_pct`` of the
        entry price. An absolute (pip-based) percent substitute would
        under-scale on high-priced assets and produce drastically oversized
        positions.
        """
        distance = parse_optional_distance(stop_distance, field="stop_distance")
        if distance is not None:
            return distance
        # C1: finite-guard ATR — NaN/negative/garbage values are rejected,
        # never silently healed (abs() + 0.02 fallback hid bad inputs).
        if atr is not None:
            if is_bool_value(atr):
                raise ValueError(
                    f"ATR value {atr!r} is a boolean, not a number; refusing "
                    "to size on an uninterpretable stop distance."
                )
            try:
                atr_value = float(atr)
            except (TypeError, ValueError, ArithmeticError) as exc:
                # ArithmeticError covers OverflowError (``float(10**400)``)
                # and DecimalException — same tuple as the shared money
                # parsers (pre-mortem on #601).
                raise ValueError(
                    f"ATR value {atr!r} is not a number; refusing to size "
                    "on an uninterpretable stop distance."
                ) from exc
            if not math.isfinite(atr_value) or atr_value <= 0:
                raise ValueError(
                    f"ATR value {atr!r} is not finite and positive; refusing "
                    "to size on an uninterpretable stop distance."
                )
            return atr_value * self.config.default_sl_atr_multiplier
        return float(entry_price) * self.config.fallback_stop_pct

    def fallback_stop(
        self,
        *,
        action: str,
        entry_price: float,
        atr: Any = None,
        stop_distance: float | None = None,
    ) -> float:
        """The protective stop used when a signal carries none.

        The one protective fallback-stop computation (improvement-run G03):
        the sizing engine, the native backtest's creation-time and fill-time
        entries and the live internal-strategy entry call this. The stop sits
        ``fallback_stop_pct`` of the price below the entry for a long and above
        it for a short; a positive ``stop_distance`` (the strategy's own
        distance) or an ``atr`` value replaces the percent distance. This
        helper does not validate the resulting price — the sizing path
        validates the signal's entry price and stop.

        Not used for the native engine's pending-order exposure estimate
        (that is measured from the order's own trigger level — see
        ``TradeEngine._current_risk_exposure``); it does feed the fallback
        exposure stop when no explicit stop exists.
        """
        normalized_action = str(action).strip().lower()
        if normalized_action not in {"buy", "long", "sell", "short"}:
            raise ValueError(f"Unsupported action {action!r} for fallback stop")
        distance = self._fallback_stop_distance(
            entry_price=entry_price, atr=atr, stop_distance=stop_distance
        )
        return self._place_stop(
            action=action, entry_price=entry_price, distance=distance
        )

    def _fallback_stop_loss(self, signal: TradeSignal) -> float:
        distance = self._fallback_stop_distance(
            entry_price=signal.entry_price, atr=signal.metadata.get("atr")
        )
        if distance <= 0 or not math.isfinite(distance):
            raise ValueError(
                "Fallback stop distance is not finite and positive "
                f"(got {distance!r}); refusing to size on it."
            )
        return self._place_stop(
            action=signal.action, entry_price=signal.entry_price, distance=distance
        )

    @staticmethod
    def _risk_reward_ratio(signal: TradeSignal, stop_loss: float) -> float | None:
        if signal.take_profit is None:
            return None
        risk_distance = abs(signal.entry_price - stop_loss)
        if risk_distance <= 0:
            return None
        reward_distance = abs(float(signal.take_profit) - signal.entry_price)
        return reward_distance / risk_distance

    @staticmethod
    def _stop_matches_direction(signal: TradeSignal, stop_loss: float) -> bool:
        if signal.action in {"buy", "long"}:
            return stop_loss < signal.entry_price
        return stop_loss > signal.entry_price

    @staticmethod
    def _signal_id(signal: TradeSignal) -> str:
        """The decision's signal id: explicit metadata, or a stable legacy id.

        Pure over the signal: the engine used to cache the id in the signal
        metadata because it also wrote the resolved stop back onto the signal
        (G03). Neither side effect exists anymore.
        """
        explicit = signal.metadata.get("signal_id") or signal.metadata.get("source_signal_id")
        if explicit:
            return str(explicit)
        stop = "none" if signal.stop_loss is None else f"{float(signal.stop_loss):.12g}"
        take_profit = (
            "none" if signal.take_profit is None else f"{float(signal.take_profit):.12g}"
        )
        return (
            "legacy:"
            f"{signal.symbol}:{signal.timeframe}:{signal.action}:"
            f"{signal.entry_price:.12g}:{stop}:{take_profit}:{signal.identity}"
        )

    def _decision(
        self,
        signal: TradeSignal,
        *,
        signal_id: str,
        accepted: bool,
        quantity: float,
        risk_amount: float,
        risk_percent: float,
        risk_distance: float | None,
        stop_price_used: float | None,
        rejection_reason: str | None = None,
        metadata: dict[str, object] | None = None,
    ) -> RiskDecision:
        return RiskDecision(
            signal_id=signal_id,
            accepted=accepted,
            quantity=quantity,
            risk_amount=risk_amount,
            risk_percent=risk_percent,
            risk_distance=risk_distance,
            stop_price_used=stop_price_used,
            take_profit_used=signal.take_profit,
            rejection_reason=rejection_reason,
            metadata={
                "max_risk_per_trade": self.config.max_risk_per_trade,
                "max_total_exposure": self.config.max_total_exposure,
                "max_positions": self.config.max_positions,
                **dict(metadata or {}),
            },
        )

    def _sized_order(
        self,
        signal: TradeSignal,
        *,
        position_size: float,
        risk_amount: float,
        risk_percent: float,
        risk_reward_ratio: float | None,
        decision: RiskDecision,
    ) -> SizedOrder:
        return SizedOrder(
            signal=signal,
            position_size=position_size,
            risk_amount=risk_amount,
            risk_percent=risk_percent,
            risk_reward_ratio=risk_reward_ratio,
            decision=decision,
            # The stop the decision used is the resolved stop (signal stop or
            # the fallback), so callers read it off the result instead of the
            # engine writing it back onto the input signal (G03).
            resolved_stop_loss=decision.stop_price_used,
        )

    @staticmethod
    def _finite_number(value: Any, field_name: str) -> float:
        if is_bool_value(value):
            raise ValueError(f"{field_name} must be numeric")
        try:
            parsed = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"{field_name} must be numeric") from exc
        if not math.isfinite(parsed):
            raise ValueError(f"{field_name} must be finite")
        return parsed

    @staticmethod
    def _caller_fraction_limit(value: Any, field_name: str) -> float:
        """Caller ceiling as a fraction of balance; ``math.inf`` = uncapped.

        ``inf`` is not JSON-safe, so decision metadata records it as
        ``"uncapped"``. This deliberately does NOT delegate to
        ``_finite_number``: ``+inf`` is the documented "uncapped" value here
        while it is refused for prices — the two helpers disagree on ``inf``
        on purpose (#601).
        """
        if is_bool_value(value):
            raise ValueError(f"{field_name} must be numeric")
        try:
            parsed = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"{field_name} must be numeric") from exc
        if math.isnan(parsed) or parsed == float("-inf") or parsed <= 0:
            raise ValueError(f"{field_name} must be > 0")
        return parsed

    @staticmethod
    def _caller_notional_limit(value: Any) -> float:
        """Caller-specific notional ceiling (fraction of balance).

        ``math.inf`` is the documented "uncapped" value: engines that apply
        their own post-size caps (the native engine's free-margin leverage
        clamp, #347) pass it so no engine-level ceiling binds.
        """
        return RiskEngine._caller_fraction_limit(
            value, "max_notional_per_trade"
        )

    @staticmethod
    def _caller_position_limit(value: Any) -> int | None:
        """Caller-specific concurrent-position ceiling.

        ``math.inf`` is the documented "uncapped" value (returned as
        ``None``): protocols whose reference implementation applies no
        position cap pass it. Finite values must be positive integers.
        """
        if is_bool_value(value):
            raise ValueError("max_positions must be an integer")
        try:
            numeric = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("max_positions must be an integer") from exc
        if math.isnan(numeric) or numeric == float("-inf") or numeric <= 0:
            raise ValueError("max_positions must be > 0")
        if math.isinf(numeric):
            return None
        if not numeric.is_integer():
            raise ValueError("max_positions must be an integer")
        return int(numeric)

    def calculate_position_size(
        self,
        signal: TradeSignal,
        account_balance: float,
        pip_value: float,
        current_exposure: float,
        *,
        allow_fallback_stop: bool | None = None,
        reject_missing_stop: bool | None = None,
        max_notional_per_trade: float | None = None,
        risk_amount_override: float | None = None,
        stop_distance_override: float | None = None,
        max_positions: int | float | None = None,
        max_total_exposure: float | None = None,
    ) -> SizedOrder:
        """Size one signal against the configured risk limits.

        Unit contract (all limits are fractions of ``account_balance``):
        - ``current_exposure``: aggregate open risk, fraction of balance.
        - ``config.max_total_exposure``: aggregate open-risk ceiling, fraction.
        - ``config.max_risk_per_trade``: maximum loss on this trade, fraction.
        - ``config.max_notional_per_trade``: default notional ceiling for the
          resulting position, as a fraction of balance; values above 1 are
          leverage and callers bound them by the broker maximum (#240 —
          ``risk.config.effective_max_notional_per_trade``). The position's
          notional is ``position_size * entry_price * pip_value`` in account
          currency.
        - ``pip_value``: account-currency P&L of one ``position_size`` unit per
          1.0 price move (1.0 for shares in the account currency; cTrader
          EURUSD on a USD account: 1000 per 0.01 lot).
        - ``max_notional_per_trade``: optional caller-specific ceiling, used by
          engines whose leverage policy is independent of the risk config.
          ``math.inf`` means explicitly uncapped (recorded as ``"uncapped"``
          in the decision metadata). **Callers that want the leverage bound
          must pass it explicitly** (``math.inf`` or the resolved leverage):
          an unset ``config.max_notional_per_trade`` falls back to the
          shared ``DEFAULT_MAX_NOTIONAL_PER_TRADE`` (1.0), not to leverage —
          the per-path unset rules live in the callers (live resolves via
          ``effective_max_notional_per_trade``, backtest engines pass
          ``exposure_limit``/``math.inf``).
        - ``risk_amount_override``: optional absolute per-trade risk in
          account currency (e.g. the native engine's ``fixed_risk_amount``
          MT5-alignment protocol, #279). It replaces the
          ``balance * max_risk_per_trade`` target — the declared amount IS
          the per-trade risk, so ``max_risk_per_trade`` does not apply — but
          the aggregate ``max_total_exposure`` ceiling still binds: the
          override is clamped to the remaining exposure budget, exactly like
          the pct path clamps ``risk_percent``.
        - ``stop_distance_override``: optional explicit risk distance per
          unit (the strategy's stop distance, e.g. ATR-based) used instead of
          ``|entry_price - stop_loss|``. ``max_positions``,
          ``max_total_exposure`` rejection and every input validation apply
          identically on both paths.
        - ``max_positions``: optional caller-specific concurrent-position
          ceiling (``None`` → ``config.max_positions``). ``math.inf`` means
          explicitly uncapped — for protocols whose reference implementation
          applies no position cap (the MT5-parity fixed-risk path, #279).
        - ``max_total_exposure``: optional caller-specific aggregate open-risk
          ceiling as a fraction of balance (``None`` →
          ``config.max_total_exposure``). ``math.inf`` means explicitly
          uncapped, same contract as ``max_notional_per_trade``.

        The returned ``SizedOrder.position_size`` is in account-currency units
        of the traded symbol (shares/lots); it is the only quantity in that
        unit domain. Caller-supplied state (``current_positions``,
        ``current_exposure``) must come from the portfolio/broker source of
        truth, never from untrusted signal payloads.
        """
        balance = self._finite_number(account_balance, "account_balance")
        if balance <= 0:
            raise ValueError("account_balance must be > 0")
        pip = self._finite_number(pip_value, "pip_value")
        if pip <= 0:
            raise ValueError("pip_value must be > 0")
        notional_limit = (
            self.config.max_notional_per_trade
            if max_notional_per_trade is None
            else self._caller_notional_limit(max_notional_per_trade)
        )
        if notional_limit is None:
            # Fallback for direct RiskEngine callers that pass no caller
            # ceiling and whose config left the cap unset: resolve to the
            # shared 1.0 default — fail closed. Paths that want the
            # leverage bound pass an explicit caller ceiling (``math.inf``
            # or the resolved leverage) instead: the live daemon resolves
            # via ``effective_max_notional_per_trade`` and the backtest
            # engines pass ``exposure_limit``/``math.inf``.
            notional_limit = DEFAULT_MAX_NOTIONAL_PER_TRADE
        # Caller-specific cap overrides (#279): ``None`` keeps the config
        # limit; ``math.inf`` is the documented uncapped value so a protocol
        # whose reference applies no such cap (MT5-parity fixed-risk) can
        # route through the engine without the cap binding.
        position_limit = (
            self.config.max_positions
            if max_positions is None
            else self._caller_position_limit(max_positions)
        )
        exposure_limit = (
            self.config.max_total_exposure
            if max_total_exposure is None
            else self._caller_fraction_limit(
                max_total_exposure, "max_total_exposure"
            )
        )
        limit_metadata: dict[str, object] = {
            "max_positions": (
                "uncapped" if position_limit is None else position_limit
            ),
            "max_total_exposure": (
                "uncapped" if math.isinf(exposure_limit) else exposure_limit
            ),
        }
        exposure = self._finite_number(current_exposure, "current_exposure")
        if exposure < 0:
            raise ValueError("current_exposure must be >= 0")
        raw_positions = signal.metadata.get("current_positions", 0)
        # The boolean check must precede ``or 0``: ``False or 0`` is ``0``,
        # so a falsy boolean would slip past the refusal as "no positions"
        # (pre-mortem on #601).
        if is_bool_value(raw_positions):
            raise ValueError("current_positions must be an integer")
        raw_positions = raw_positions or 0
        try:
            numeric_positions = float(raw_positions)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("current_positions must be an integer") from exc
        if not math.isfinite(numeric_positions) or not numeric_positions.is_integer():
            raise ValueError("current_positions must be an integer")
        current_positions = int(numeric_positions)
        if current_positions < 0:
            raise ValueError("current_positions must be >= 0")
        decision_signal_id = self._signal_id(signal)
        fallback_allowed = (
            self.config.allow_fallback_stop
            if allow_fallback_stop is None
            else RiskConfig._bool(allow_fallback_stop, "allow_fallback_stop")
        )
        if reject_missing_stop is None:
            reject_missing_stop = self.config.reject_missing_stop
        else:
            reject_missing_stop = RiskConfig._bool(reject_missing_stop, "reject_missing_stop")

        if position_limit is not None and current_positions >= position_limit:
            return self._sized_order(
                signal=signal,
                position_size=0.0,
                risk_amount=0.0,
                risk_percent=0.0,
                risk_reward_ratio=None,
                decision=self._decision(
                    signal,
                    signal_id=decision_signal_id,
                    accepted=False,
                    quantity=0.0,
                    risk_amount=0.0,
                    risk_percent=0.0,
                    risk_distance=None,
                    stop_price_used=signal.stop_loss,
                    rejection_reason="max_positions",
                    metadata={
                        **limit_metadata,
                        "current_positions": current_positions,
                    },
                ),
            )

        remaining_exposure = max(0.0, exposure_limit - exposure)
        override_amount: float | None = None
        if risk_amount_override is None:
            risk_percent = min(self.config.max_risk_per_trade, remaining_exposure)
        else:
            override_amount = self._finite_number(
                risk_amount_override, "risk_amount_override"
            )
            if override_amount <= 0:
                raise ValueError("risk_amount_override must be > 0")
            # The override is the declared absolute per-trade risk;
            # ``max_risk_per_trade`` deliberately does not apply — the
            # override IS the per-trade risk declaration. The aggregate
            # exposure ceiling still binds: the amount is clamped to the
            # remaining exposure budget, exactly like the pct path clamps
            # ``risk_percent`` to ``remaining_exposure``.
            # ``risk_percent`` is a fraction of balance and the order model
            # caps it at 1.0; a declared amount above the balance is a
            # legitimate state (only equity <= 0 raises — the
            # margin/leverage clamp applies after sizing), so the reported
            # fraction saturates at 1.0 while ``risk_amount`` below keeps
            # the declared dollars exact.
            risk_percent = min(
                override_amount / balance, remaining_exposure, 1.0
            )
        if risk_percent <= 0:
            return self._sized_order(
                signal=signal,
                position_size=0.0,
                risk_amount=0.0,
                risk_percent=0.0,
                risk_reward_ratio=None,
                decision=self._decision(
                    signal,
                    signal_id=decision_signal_id,
                    accepted=False,
                    quantity=0.0,
                    risk_amount=0.0,
                    risk_percent=0.0,
                    risk_distance=None,
                    stop_price_used=signal.stop_loss,
                    rejection_reason="max_total_exposure",
                    metadata={**limit_metadata, "current_exposure": exposure},
                ),
            )

        stop_loss = signal.stop_loss
        if stop_loss is not None and (
            not math.isfinite(float(stop_loss)) or float(stop_loss) <= 0
        ):
            raise ValueError("stop_loss must be finite and > 0")
        stop_source = "signal"
        if stop_loss is None and (reject_missing_stop or not fallback_allowed):
            # A managed ``trading.*`` logger, resolved at emission: the ops alert
            # handler is attached only to those, so the module logger
            # (``risk.engine``) would drop this ``data.alert`` marker unpaged (#304).
            get_logger("risk").warning(
                "Rejecting %s/%s: no signal stop_loss and fallback stops are disabled",
                signal.symbol,
                signal.timeframe,
                extra={
                    "data": {
                        "alert": "risk_refused_missing_stop",
                        "symbol": signal.symbol,
                        "timeframe": signal.timeframe,
                    }
                },
            )
            return self._sized_order(
                signal=signal,
                position_size=0.0,
                risk_amount=0.0,
                risk_percent=0.0,
                risk_reward_ratio=None,
                decision=self._decision(
                    signal,
                    signal_id=decision_signal_id,
                    accepted=False,
                    quantity=0.0,
                    risk_amount=0.0,
                    risk_percent=0.0,
                    risk_distance=None,
                    stop_price_used=None,
                    rejection_reason="missing_stop",
                    metadata={
                        **limit_metadata,
                        "current_exposure": exposure,
                        "stop_source": "missing",
                        "fallback_stop_allowed": False,
                    },
                ),
            )
        if stop_loss is None:
            stop_source = (
                "fallback_atr"
                if signal.metadata.get("atr") is not None
                else "fallback_percent"
            )
            # C1: a fallback stop is an explicit, logged event — sizing on
            # an invented distance must never be silent.
            logger.warning(
                "Sizing on %s fallback stop (no signal stop provided)",
                stop_source,
                extra={"data": {"symbol": signal.symbol, "stop_source": stop_source}},
            )
            stop_loss = self._fallback_stop_loss(signal)
        enforce_stop_direction = bool(signal.metadata.get("enforce_stop_direction", False))
        if enforce_stop_direction and not self._stop_matches_direction(signal, stop_loss):
            distance = abs(signal.entry_price - stop_loss)
            risk_distance: float | None = (
                distance if distance > 0 and math.isfinite(distance) else None
            )
            return self._sized_order(
                signal=signal,
                position_size=0.0,
                risk_amount=0.0,
                risk_percent=0.0,
                risk_reward_ratio=None,
                decision=self._decision(
                    signal,
                    signal_id=decision_signal_id,
                    accepted=False,
                    quantity=0.0,
                    risk_amount=0.0,
                    risk_percent=0.0,
                    risk_distance=risk_distance,
                    stop_price_used=stop_loss,
                    rejection_reason="bad_stop_direction",
                    metadata={
                        **limit_metadata,
                        "current_exposure": exposure,
                        "enforce_stop_direction": enforce_stop_direction,
                        "stop_source": stop_source,
                    },
                ),
            )

        if stop_distance_override is not None:
            override_distance = self._finite_number(
                stop_distance_override, "stop_distance_override"
            )
            if override_distance <= 0:
                raise ValueError("stop_distance_override must be > 0")
            risk_distance = override_distance
        else:
            risk_distance = abs(signal.entry_price - stop_loss)
        if risk_distance <= 0 or not math.isfinite(risk_distance):
            raise ValueError("entry_price and stop_loss must differ for risk sizing")

        # For the override path keep the declared dollars exact — routing
        # through ``balance * (override / balance)`` would add float dust to
        # quantities the MT5-parity protocol pins exactly.
        risk_amount = (
            min(override_amount, remaining_exposure * balance)
            if override_amount is not None
            else balance * risk_percent
        )
        raw_size = risk_amount / (risk_distance * pip)
        position_size = max(0.0, raw_size)
        max_notional = balance * notional_limit
        # #146: ``pip`` is the account-currency value of one size unit per 1.0
        # price move, so one unit's notional in account currency is
        # ``entry_price * pip`` (cTrader EURUSD, USD account: 1.10 * 1000 =
        # 1,100 USD per 0.01 lot). Comparing ``size * entry_price`` alone made
        # the cap 1000x too loose there. pip == 1.0 (shares) is unchanged.
        notional_per_unit = signal.entry_price * pip
        capped_by_notional = False
        if position_size * notional_per_unit > max_notional:
            position_size = max_notional / notional_per_unit
            capped_by_notional = True
        # risk_amount/risk_percent stay the policy figures sizing was asked for
        # (they anchor the validation-reference parity contract); the realized
        # stop-loss amount of a notional-capped position is reported here.
        realized_risk_amount = (
            position_size * risk_distance * pip if capped_by_notional else None
        )
        risk_reward_ratio = self._risk_reward_ratio(signal, stop_loss)

        return self._sized_order(
            signal=signal,
            position_size=position_size,
            risk_amount=risk_amount,
            risk_percent=risk_percent,
            risk_reward_ratio=risk_reward_ratio,
            decision=self._decision(
                signal,
                signal_id=decision_signal_id,
                accepted=True,
                quantity=position_size,
                risk_amount=risk_amount,
                risk_percent=risk_percent,
                risk_distance=risk_distance,
                stop_price_used=stop_loss,
                metadata={
                    **limit_metadata,
                    "current_exposure": exposure,
                    "pip_value": pip,
                    "stop_source": stop_source,
                    "fallback_stop_allowed": fallback_allowed and not reject_missing_stop,
                    "stop_price_provenance": stop_source,
                    "max_notional_per_trade": (
                        "uncapped" if math.isinf(notional_limit) else notional_limit
                    ),
                    "capped_by_notional": capped_by_notional,
                    **(
                        {"realized_risk_amount": realized_risk_amount}
                        if realized_risk_amount is not None
                        else {}
                    ),
                },
            ),
        )

    def apply_trailing_stop(
        self,
        signal: TradeSignal,
        *,
        market_price: float,
    ) -> float | None:
        # (#601) ``float(market_price)`` let NaN through ``<= 0`` (NaN compares
        # False) and ``float(True)`` became a 1.0 quote — validate before the
        # arithmetic, on every trailing mode.
        price = self._finite_number(market_price, "market_price")
        if price <= 0:
            raise ValueError("market_price must be > 0")

        # #150 fail closed: an unknown or removed mode, a malformed config, or
        # a mode the engine cannot execute raises — the
        # old warned no-op traded signals without the trailing they requested.
        # Executing paths must gate their own supported set BEFORE calling this
        # (replay: shared.trailing.REPLAY_SUPPORTED_TRAILING_MODES) so the
        # signal is refused instead of traded untrailed; this check is the
        # engine's own last line of defence.
        mode = validate_trailing_sl_config(
            signal.metadata.get("trailing_sl_config"),
            supported=RISK_ENGINE_SUPPORTED_TRAILING_MODES,
            context=f"risk engine trailing for {signal.symbol}",
        )
        if mode is None or mode == TRAILING_MODE_NONE:
            # No trailing requested, or explicit "initial stop only".
            return signal.stop_loss

        percent = validate_trailing_percent(
            signal.metadata["trailing_sl_config"],
            context=f"risk engine trailing for {signal.symbol}",
        )

        action = signal.action
        current_stop = signal.stop_loss
        if action in {"buy", "long"}:
            candidate = price * (1.0 - percent)
            if current_stop is None or candidate > current_stop:
                signal.stop_loss = candidate
        else:
            candidate = price * (1.0 + percent)
            if current_stop is None or candidate < current_stop:
                signal.stop_loss = candidate

        return signal.stop_loss
