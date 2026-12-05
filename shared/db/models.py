"""SQLModel table definitions for backtest and background-task storage.

These models are shared schema: importing this module registers their tables
on ``SQLModel.metadata`` so ``create_all`` sees them regardless of which
store module is imported first.
"""

from __future__ import annotations

from typing import (
    Any,
)

from sqlalchemy import (
    JSON,
    Column,
    Float,
    String,
    text,
)
from sqlmodel import (
    Field,
    SQLModel,
)

from shared.models import (
    Portfolio as PortfolioModel,
)
from shared.models import (
    PortfolioComponent as PortfolioComponentModel,
)
from shared.models import (
    VerificationEvidenceStatus,
)


class BacktestRecord(SQLModel, table=True):
    __tablename__ = "backtests"

    id: str = Field(primary_key=True)
    strategies: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    engine: str = Field(default="native", index=True)
    backtest_start: str = Field(default="")
    backtest_end: str = Field(default="")
    data: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    initial_capital: float = Field(default=100_000.0)
    parameters: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    tags_json: list[str] = Field(
        default_factory=list,
        sa_column=Column("tags", JSON, nullable=False, server_default=text("'[]'")),
    )
    stats: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    notes: str = Field(default="")
    created_at: str = Field(default="", index=True)
    equity_curve: list[dict[str, Any]] = Field(
        default_factory=list,
        # Production has this column NULLABLE with DEFAULT '[]'; the model says NOT NULL. The
        # nullability difference is left alone on purpose - narrowing it is a separate decision, and
        # a model that claimed NOT NULL where production allows NULL is a much smaller problem than
        # one that writes where it cannot.
        sa_column=Column("equity_curve", JSON, nullable=False, server_default=text("'[]'")),
    )
    # These four columns have existed in the physical table for some time - NOT NULL, with defaults
    # 0.0/0.0/0.0/1.0 - but the model never mapped them. Two consequences, both live:
    #
    #   * every INSERT took `DEFAULT 0.0`, so the fabricated 0.0 a corpus audit kept finding
    #     was **manufactured by the schema**, not by a legacy backward-compatibility path;
    #   * `session.merge()` issues an UPDATE over *mapped* columns only, so re-saving a backtest
    #     with freshly computed stats left the scalar column at its old value forever - so the JSON
    #     `stats` blob and the scalar column could disagree permanently, by construction.
    #
    # Mapped here so the columns can hold what the code computed. The defaults match the physical
    # definitions exactly, so a row that says nothing still stores what it stored before.
    # `Field(default=...)` is a *Python-side* default only, so `create_all` would produce NOT NULL
    # columns with **no database default** - a schema that diverges from production's, where these
    # carry DEFAULT 0.0/0.0/0.0/1.0. Any INSERT not going through the ORM would then fail outright,
    # and a fresh install would not match the database it is supposed to replace. So the defaults
    # are declared at the schema level too, matching production exactly - verified read-only
    # against the production database.
    sharpe_ratio: float = Field(
        default=0.0,
        sa_column=Column("sharpe_ratio", Float, nullable=False, server_default="0.0"),
    )
    psr: float = Field(
        default=0.0,
        sa_column=Column("psr", Float, nullable=False, server_default="0.0"),
    )
    cagr: float = Field(
        default=0.0,
        sa_column=Column("cagr", Float, nullable=False, server_default="0.0"),
    )
    p_value: float = Field(
        default=1.0,
        sa_column=Column("p_value", Float, nullable=False, server_default="1.0"),
    )



class PortfolioRecord(SQLModel, table=True):
    __tablename__ = "portfolios"

    id: str = Field(primary_key=True)
    name: str = Field(default="", index=True)
    created_at: str = Field(default="", index=True)
    account_capital: float = Field(default=100_000.0)
    combined_stats: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    combined_equity: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    strategy_contributions: list[dict[str, Any]] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
    )
    component_contributions: list[dict[str, Any]] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
    )
    trades: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))

    @classmethod
    def from_portfolio(cls, portfolio: PortfolioModel) -> "PortfolioRecord":
        return cls(
            id=str(portfolio.id),
            name=portfolio.name,
            created_at=portfolio.created_at,
            account_capital=portfolio.account_capital,
            combined_stats=portfolio.combined_stats or {},
            combined_equity=portfolio.combined_equity or [],
            strategy_contributions=portfolio.strategy_contributions or [],
            component_contributions=portfolio.component_contributions or [],
            trades=portfolio.trades or [],
        )

    def to_portfolio(self, components: list["PortfolioComponentRecord"]) -> PortfolioModel:
        return PortfolioModel(
            id=self.id,
            name=self.name or "",
            created_at=self.created_at or "",
            account_capital=float(self.account_capital or 100_000.0),
            components=[item.to_model() for item in components],
            combined_stats=self.combined_stats or {},
            combined_equity=self.combined_equity or [],
            strategy_contributions=self.strategy_contributions or [],
            component_contributions=self.component_contributions or [],
            trades=self.trades or [],
        )



class PortfolioComponentRecord(SQLModel, table=True):
    __tablename__ = "portfolio_components"

    id: int | None = Field(default=None, primary_key=True)
    portfolio_id: str = Field(foreign_key="portfolios.id", index=True)
    component_id: str = Field(default="", index=True)
    strategy_name: str = Field(default="", index=True)
    symbol: str = Field(default="", index=True)
    timeframe: str = Field(default="", index=True)
    weight: float = Field(default=1.0)
    risk_config: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    settings: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    backtest_id: str = Field(default="", index=True)

    @classmethod
    def from_model(
        cls,
        *,
        portfolio_id: str,
        component_id: str,
        component: PortfolioComponentModel,
    ) -> "PortfolioComponentRecord":
        return cls(
            portfolio_id=portfolio_id,
            component_id=component_id,
            strategy_name=component.strategy_name,
            symbol=component.symbol,
            timeframe=component.timeframe,
            weight=component.weight,
            risk_config=component.risk_config or {},
            settings=component.settings or {},
            backtest_id=str(component.backtest_id or ""),
        )

    def to_model(self) -> PortfolioComponentModel:
        return PortfolioComponentModel(
            strategy_name=self.strategy_name or "",
            symbol=self.symbol or "",
            timeframe=self.timeframe or "1h",
            weight=float(self.weight or 1.0),
            risk_config=self.risk_config or {},
            settings=self.settings or {},
            backtest_id=self.backtest_id or None,
        )



_BACKTESTS_FK = "backtests.id"



class TradeRecord(SQLModel, table=True):
    __tablename__ = "trades"

    id: int | None = Field(default=None, primary_key=True)
    backtest_id: str = Field(foreign_key=_BACKTESTS_FK, index=True)
    trade_nr: int = Field(index=True)
    symbol: str = Field(default="", index=True)
    direction: str = Field(default="LONG")
    entry_time: str = Field(default="", index=True)
    entry_price: float = Field(default=0.0)
    quantity: float = Field(default=0.0)
    position_size: float | None = Field(default=None)
    risk_amount: float | None = Field(default=None)
    risk_percent: float | None = Field(default=None)
    exits: list[dict[str, Any]] = Field(
        default_factory=list, sa_column=Column(JSON, nullable=False)
    )
    pnl: float = Field(default=0.0)
    pnl_pct: float | None = Field(default=None)
    fees: float | None = Field(default=None)
    net_pnl: float | None = Field(default=None)
    r_multiple: float | None = Field(default=None)
    mae: float | None = Field(default=None)
    mfe: float | None = Field(default=None)
    holding_bars: int | None = Field(default=None)
    exit_reason: str | None = Field(default=None)
    meta: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    tags: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))



class EquityPoint(SQLModel, table=True):
    __tablename__ = "equity_points"

    id: int | None = Field(default=None, primary_key=True)
    backtest_id: str = Field(foreign_key=_BACKTESTS_FK, index=True)
    time: str = Field(sa_column=Column(String, index=True))
    equity: float = Field(default=0.0)



class DrawingRecord(SQLModel, table=True):
    __tablename__ = "drawings"

    id: int | None = Field(default=None, primary_key=True)
    backtest_id: str = Field(foreign_key=_BACKTESTS_FK, index=True)
    trade_nr: int | None = Field(default=None, index=True)
    type: str = Field(default="", index=True)
    data: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))



class IndicatorRecord(SQLModel, table=True):
    __tablename__ = "indicators"

    id: int | None = Field(default=None, primary_key=True)
    backtest_id: str = Field(foreign_key=_BACKTESTS_FK, index=True)
    series_nr: int = Field(default=0, index=True)
    data: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))



class GridRecord(SQLModel, table=True):
    """Model for grid strategy tester results stored in SQLite."""

    __tablename__ = "grid_results"

    id: str = Field(primary_key=True)
    strategy: str = Field(index=True)
    created_at: str = Field(default="", index=True)
    symbols_json: list[str] = Field(
        default_factory=list,
        sa_column=Column("symbols", JSON, nullable=False),
    )
    timeframes_json: list[str] = Field(
        default_factory=list,
        sa_column=Column("timeframes", JSON, nullable=False),
    )
    results_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column("results", JSON, nullable=False),
    )
    engine: str = Field(default="native", index=True)



class BackgroundTaskRecord(SQLModel, table=True):
    __tablename__ = "background_tasks"

    id: str = Field(primary_key=True)
    type: str = Field(index=True)
    status: str = Field(index=True)
    config_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column("config_json", JSON, nullable=False),
    )
    progress_message: str = Field(default="")
    name: str = Field(default="")
    description: str = Field(default="")
    source: str = Field(default="")
    created_at: str = Field(default="", index=True)
    updated_at: str = Field(default="", index=True)



class VerificationEvidenceModel(SQLModel, table=True):
    __tablename__ = "verification_evidence"

    id: str = Field(primary_key=True)
    run_id: str = Field(
        sa_column=Column(String, nullable=False, unique=True, index=True),
    )
    component: str = Field(default="", index=True)
    flow_name: str = Field(default="", index=True)
    category: str = Field(default="", index=True)
    status: str = Field(default=VerificationEvidenceStatus.SKIPPED.value, index=True)
    started_at: str = Field(default="", index=True)
    finished_at: str = Field(default="", index=True)
    duration_seconds: float | None = Field(default=None)
    git_sha: str = Field(default="", index=True)
    environment: str = Field(default="", index=True)
    mode: str = Field(default="", index=True)
    metadata_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column("metadata", JSON, nullable=False),
    )
    error_summary: str = Field(default="")
    evidence_ref: str = Field(default="")
    manual_validation_required: bool = Field(default=False, index=True)
    source: str = Field(default="", index=True)
    created_at: str = Field(default="", index=True)
    updated_at: str = Field(default="", index=True)
