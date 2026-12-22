"""MT5 custom-symbol contract specs for the CI parity runs (#477).

The platform side sizes in *quantity units* (EUR for FX, ounces for metals,
index points for CFDs) while MT5 sizes in *lots*.  ``contract_size`` is the
bridge: one lot is ``contract_size`` quantity units.  The native engine reads
the same bridge through ``tick_size``/``tick_value``/``lot_step``/``min_lot``/
``max_lot`` strategy parameters, so both sides must be configured from one
table or the comparison measures a sizing-convention difference, not a
strategy difference.

Only the symbols the OHLCV store can actually serve are listed; an unknown
symbol fails loudly at export time rather than guessing a contract.
"""

from __future__ import annotations

from dataclasses import dataclass

#: The calc_mode names ``ImportCustomSymbol.mq5`` maps to an
#: ENUM_SYMBOL_CALC_MODE. A name outside this set has no safe default —
#: the EA must fail the import rather than silently fall back to forex
#: margin/profit maths (#758). ``tests/tools/test_mt5_ci_import_symbol.py``
#: pins this set to the names the .mq5 actually accepts.
CALC_MODES = frozenset({"forex", "cfd", "cfdindex", "cfdleverage"})


@dataclass(frozen=True)
class ContractSpec:
    """One symbol's MT5 custom-symbol contract and native sizing bridge."""

    symbol: str
    digits: int
    point: float
    contract_size: float
    tick_value: float  # SYMBOL_TRADE_TICK_VALUE: account ccy per lot per point
    volume_min: float
    volume_step: float
    volume_max: float
    currency_base: str
    currency_profit: str
    currency_margin: str
    calc_mode: str  # one of CALC_MODES

    def __post_init__(self) -> None:
        if self.calc_mode not in CALC_MODES:
            raise ValueError(
                f"calc_mode {self.calc_mode!r} is not one of "
                f"{sorted(CALC_MODES)}; ImportCustomSymbol.mq5 cannot map it "
                "and would silently import forex margin/profit maths"
            )

    @property
    def custom_symbol(self) -> str:
        """Deterministic custom-symbol name (MT5 limit is 31 chars)."""
        name = f"{self.symbol}_CI"
        if len(name) > 31:
            name = name[:31]
        return name

    @staticmethod
    def _num(value: float) -> str:
        # Fixed notation: MQL5 StringToDouble does not parse scientific
        # notation, so "1e-05" would silently import as 0.
        return f"{value:.12f}".rstrip("0").rstrip(".") or "0"

    def mt5_params(self) -> dict[str, object]:
        """Key=value pairs consumed by ``ImportCustomSymbol.mq5``."""
        return {
            "symbol": self.custom_symbol,
            "digits": self.digits,
            "point": self._num(self.point),
            "contract_size": self._num(self.contract_size),
            "tick_value": self._num(self.tick_value),
            "volume_min": self._num(self.volume_min),
            "volume_step": self._num(self.volume_step),
            "volume_max": self._num(self.volume_max),
            "currency_base": self.currency_base,
            "currency_profit": self.currency_profit,
            "currency_margin": self.currency_margin,
            "calc_mode": self.calc_mode,
        }

    def native_params(self) -> dict[str, float]:
        """Sizing parameters that make the native engine's quantity units
        equal ``lots * contract_size`` with the same broker grid.

        The native formula is ``shares = (risk / distance) *
        (tick_size / tick_value)`` floored to ``lot_step``.  Setting
        ``tick_size == tick_value == point`` makes the conversion factor 1,
        i.e. shares are plain quantity units; ``lot_step``/``min_lot``/
        ``max_lot`` are the lot grid expressed in those units.
        """
        return {
            "tick_size": self.point,
            "tick_value": self.point,
            "lot_step": self.volume_step * self.contract_size,
            "min_lot": self.volume_min * self.contract_size,
            "max_lot": self.volume_max * self.contract_size,
        }


_FOREX = {
    "contract_size": 100_000.0,
    "tick_value": 1.0,  # point(1e-5) * 100_000 units = 1.0 account ccy per lot
    "volume_min": 0.01,
    "volume_step": 0.01,
    "volume_max": 100.0,
    "calc_mode": "forex",
}

# Indices/metals must use CFDLEVERAGE, not plain CFD: SYMBOL_CALC_MODE_CFD
# computes margin as lots*contract_size*price*margin_rate with NO leverage
# term (MQL5 docs, ENUM_SYMBOL_CALC_MODE), so tester.ini's Leverage=100
# would be ignored and every order above deposit/contract-size notional
# would be refused. CFDLEVERAGE divides by the account leverage, matching
# the native side's max_leverage cap (#564).
_INDEX = {
    "contract_size": 1.0,
    "tick_value": 0.001,  # point(0.001) * 1 unit = 0.001 account ccy per lot
    "volume_min": 0.01,
    "volume_step": 0.01,
    "volume_max": 100.0,
    "calc_mode": "cfdleverage",
    "currency_base": "USD",
    "currency_profit": "USD",
    "currency_margin": "USD",
}

_CONTRACT_SPECS: dict[str, ContractSpec] = {
    spec.symbol: spec
    for spec in (
        ContractSpec(
            symbol="EURUSD",
            digits=5,
            point=0.00001,
            currency_base="EUR",
            currency_profit="USD",
            currency_margin="EUR",
            **_FOREX,
        ),
        ContractSpec(
            symbol="GBPUSD",
            digits=5,
            point=0.00001,
            currency_base="GBP",
            currency_profit="USD",
            currency_margin="GBP",
            **_FOREX,
        ),
        ContractSpec(
            symbol="USDJPY",
            digits=3,
            point=0.001,
            currency_base="USD",
            currency_profit="JPY",
            currency_margin="USD",
            **{**_FOREX, "tick_value": 100.0},  # 0.001 * 100_000 = 100 JPY
        ),
        ContractSpec(
            symbol="NAS100",
            digits=3,
            point=0.001,
            **_INDEX,
        ),
        ContractSpec(
            symbol="SP500",
            digits=3,
            point=0.001,
            **_INDEX,
        ),
        ContractSpec(
            symbol="US30",
            digits=3,
            point=0.001,
            **_INDEX,
        ),
        ContractSpec(
            symbol="XAUUSD",
            digits=3,
            point=0.001,
            contract_size=100.0,
            tick_value=0.1,  # 0.001 * 100 oz = 0.1 account ccy per lot
            volume_min=0.01,
            volume_step=0.01,
            volume_max=100.0,
            currency_base="XAU",
            currency_profit="USD",
            currency_margin="USD",
            calc_mode="cfdleverage",
        ),
    )
}


def contract_spec(symbol: str) -> ContractSpec:
    """Return the contract spec for ``symbol`` or raise ``KeyError``."""
    key = str(symbol or "").strip().upper()
    try:
        return _CONTRACT_SPECS[key]
    except KeyError as exc:
        raise KeyError(
            f"no MT5 contract spec for {symbol!r}; add it to "
            "tools/mt5_ci/contract_specs.py before using it in a parity run"
        ) from exc


def known_symbols() -> tuple[str, ...]:
    return tuple(sorted(_CONTRACT_SPECS))
