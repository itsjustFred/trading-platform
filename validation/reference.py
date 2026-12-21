"""ValidationReference domain model.

Normalizes backtest results imported from external frameworks into a
common, validated structure that can be compared with platform-native
BacktestResult objects.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from shared.models import BacktestMeta, BacktestResult, EquityPoint, Trade

logger = logging.getLogger(__name__)

ALLOWED_FRAMEWORKS = frozenset(
    {
        "mt5_html",
        # Legacy alias: stored ValidationReference JSONs written before the
        # XLSX importer was removed still carry this value and must
        # deserialize. No importer produces it anymore; remove once stored
        # references are migrated.
        "mt5_xlsx",
        # #318: native is the only engine that can produce a BacktestResult,
        # and scripts/backtest_to_validation_ref.py maps
        # source_framework=result.meta.engine — the conversion must accept
        # the artifacts this repo actually produces.
        "native",
        # Deserialization-only aliases for stored artifacts (#318 removed
        # the engines/importers that produced them). ``unknown`` is not an
        # alias — scripts still emit it as the catch-all framework.
        "stockkit",
        "vectorbt",
        "pynecore",
        "unknown",
        # ``lean`` is not deserialization-only: the QuantConnect result
        # importer (validation/importers/quantconnect_result.py) still emits
        # it for imported QC backtests, alongside stored pre-#318 artifacts.
        "lean",
    }
)

ALLOWED_STATUSES = frozenset({"pending", "validated", "failed", "skipped"})

# Frameworks whose imported ``stats`` carry win_rate/max_drawdown_pct as
# percentages (0-100) instead of fractions; report generation converts them
# to the canonical fraction scale. This is the single registration point:
# ``source_framework`` values are validated against ``ALLOWED_FRAMEWORKS``
# above, so every framework that can reach report generation is classified
# in one of the two sets below. Add a framework only when its importer
# really reports percent-scale values; ``mt5_xlsx`` is a legacy alias kept
# for stored references whose stats were percent-scale.
PERCENT_SCALE_FRAMEWORKS = frozenset({"mt5_html", "mt5_xlsx"})

# Every other allowed framework reports fraction-scale (0-1) statistics.
# Kept next to ``PERCENT_SCALE_FRAMEWORKS`` so the stat-scale classification
# of ``ALLOWED_FRAMEWORKS`` is single-sourced; the contract test asserts the
# two sets partition ``ALLOWED_FRAMEWORKS``.
FRACTION_SCALE_FRAMEWORKS = frozenset(
    {
        # QuantConnect/lean normalises % statistics to fractions on import;
        # native BacktestResult stats are fraction-scale too; the rest are
        # legacy deserialization-only aliases whose stored stats predate
        # percent normalization concerns.
        "native",
        "lean",
        "stockkit",
        "vectorbt",
        "pynecore",
        "unknown",
    }
)


class ValidationReference(BaseModel):
    """Canonical representation of an imported external backtest result."""

    model_config = ConfigDict(from_attributes=True, arbitrary_types_allowed=True)

    # ── Required fields ──────────────────────────────────────────────────
    strategy_name: str
    source_framework: str
    symbol: str
    timeframe: str
    settings: dict[str, Any]
    trades: list[Trade]
    stats: dict[str, Any]
    raw_metadata: dict[str, Any]
    equity_curve: list[EquityPoint] = Field(default_factory=list)
    equity_evidence_status: Literal["available", "missing"] = "missing"

    # ── Optional fields ──────────────────────────────────────────────────
    source_path: str | None = None
    source_hash: str | None = None
    # C4: timezone-aware import stamp (naive utcnow mixed with aware
    # timestamps downstream).
    imported_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc)
    )
    validation_status: str = Field(default="pending")
    allow_empty: bool = False

    @field_validator("source_framework")
    @classmethod
    def _validate_source_framework(cls, v: str) -> str:
        if v not in ALLOWED_FRAMEWORKS:
            allowed = ", ".join(sorted(ALLOWED_FRAMEWORKS))
            raise ValueError(
                f"source_framework must be one of {allowed}, got '{v}'"
            )
        return v

    @field_validator("validation_status")
    @classmethod
    def _validate_validation_status(cls, v: str) -> str:
        if v not in ALLOWED_STATUSES:
            allowed = ", ".join(sorted(ALLOWED_STATUSES))
            raise ValueError(
                f"validation_status must be one of {allowed}, got '{v}'"
            )
        return v

    @model_validator(mode="after")
    def _check_trades_not_empty(self) -> "ValidationReference":
        if not self.allow_empty and len(self.trades) == 0:
            raise ValueError("trades must not be empty when allow_empty=False")
        if self.equity_curve:
            self.equity_evidence_status = "available"
        elif self.equity_evidence_status == "available":
            raise ValueError("equity_evidence_status=available requires an equity curve")
        return self

    def to_backtest_result(self) -> BacktestResult:
        """Convert this ValidationReference into a platform-native BacktestResult.

        Fields that are not available on the external import are populated
        with sensible defaults or ``None``. An explicitly supplied equity
        curve and its evidence status are preserved; absent curve evidence
        remains explicit rather than being converted into numeric zeroes.
        """
        initial_capital = resolve_initial_capital(self)

        meta = BacktestMeta(
            id=f"{self.strategy_name}_{self.source_framework}_{self.imported_at.strftime('%Y%m%d-%H%M%S')}",
            created_at=self.imported_at.isoformat(),
            engine=self.source_framework,
            strategies=[self.strategy_name],
            initial_capital=initial_capital,
            data={
                "symbols": [self.symbol],
                "timeframes": [self.timeframe],
                "universe": "",
                "source": self.source_framework,
            },
            parameters=self.settings,
            notes=f"Imported from {self.source_framework}"
            + (f" (path: {self.source_path})" if self.source_path else ""),
        )

        return BacktestResult(
            meta=meta,
            trades=self.trades,
            stats=self.stats,
            equity_curve=list(self.equity_curve),
            indicators=[],
            drawings=[],
            equity_evidence_status=self.equity_evidence_status,
        )


def resolve_initial_capital(reference: ValidationReference) -> float:
    for source in (reference.settings, reference.raw_metadata.get("parsed_meta")):
        if not isinstance(source, dict):
            continue
        try:
            value = float(source.get("initial_capital"))
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(value) and value > 0:
            return value
    logger.warning(
        "No usable initial_capital in reference %r settings/meta; "
        "falling back to the 100000.0 default",
        reference.strategy_name,
    )
    return 100_000.0
