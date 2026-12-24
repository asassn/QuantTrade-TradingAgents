"""Canonical domain contracts for the institutional-alpha product boundary.

These models are intentionally independent of databases, brokers, and web
frameworks.  They define the stable payloads shared by the coded frontend,
research pipeline, simulator, and future persistence adapters.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Annotated

from pydantic import (
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    computed_field,
    field_validator,
    model_validator,
)

Identifier = Annotated[
    str,
    Field(min_length=3, max_length=160, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$"),
]
CurrencyCode = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
Probability = Annotated[Decimal, Field(ge=Decimal("0"), le=Decimal("1"))]
PositiveDecimal = Annotated[Decimal, Field(gt=Decimal("0"))]
NonNegativeDecimal = Annotated[Decimal, Field(ge=Decimal("0"))]


class ContractModel(BaseModel):
    """Strict base used by every boundary payload."""

    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        validate_assignment=True,
        use_enum_values=False,
        allow_inf_nan=False,
    )


def _require_aware(value: datetime, field_name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must include a timezone offset")
    return value


class AssetClass(str, Enum):
    EQUITY = "equity"
    ETF = "etf"


class FreshnessState(str, Enum):
    FRESH = "fresh"
    AGING = "aging"
    STALE = "stale"
    UNKNOWN = "unknown"


class QualityState(str, Enum):
    VERIFIED = "verified"
    SUPPORTED = "supported"
    DISPUTED = "disputed"
    STALE = "stale"
    UNSUPPORTED = "unsupported"
    UNAVAILABLE = "unavailable"


class BlockingReason(str, Enum):
    MISSING_EVIDENCE = "missing_evidence"
    CONTRADICTORY_EVIDENCE = "contradictory_evidence"
    STALE_EVIDENCE = "stale_evidence"
    UNSUPPORTED_CLAIM = "unsupported_claim"
    UNAVAILABLE_DATA = "unavailable_data"
    FAILED_RISK_LIMIT = "failed_risk_limit"
    POLICY_VIOLATION = "policy_violation"


class Citation(ContractModel):
    """A human-navigable reference to immutable evidence."""

    evidence_id: Identifier
    label: str = Field(min_length=1, max_length=240)
    locator: str | None = Field(default=None, max_length=500)


class BlockingIssue(ContractModel):
    """Explicit reason an object cannot advance without resolution."""

    code: BlockingReason
    message: str = Field(min_length=1, max_length=1000)
    source_id: Identifier
    override_allowed: bool = False


class Evidence(ContractModel):
    """An immutable, point-in-time fact or source observation."""

    evidence_id: Identifier
    instrument_id: Identifier
    asset_class: AssetClass
    evidence_type: str = Field(min_length=1, max_length=80)
    title: str = Field(min_length=1, max_length=240)
    value: str | int | float | bool | None = None
    unit: str | None = Field(default=None, max_length=40)
    currency: CurrencyCode | None = None
    source_name: str = Field(min_length=1, max_length=120)
    source_uri: AnyHttpUrl | None = None
    vendor_record_id: str | None = Field(default=None, max_length=240)
    raw_snapshot_id: Identifier
    content_hash: str = Field(min_length=32, max_length=128)
    event_time: datetime | None = None
    published_at: datetime | None = None
    retrieved_at: datetime
    as_of_time: datetime
    freshness_state: FreshnessState
    quality_state: QualityState

    @field_validator("event_time", "published_at", "retrieved_at", "as_of_time")
    @classmethod
    def timestamps_are_aware(cls, value: datetime | None, info) -> datetime | None:
        return None if value is None else _require_aware(value, info.field_name)

    @model_validator(mode="after")
    def validate_time_order(self) -> Evidence:
        if self.published_at and self.published_at > self.retrieved_at:
            raise ValueError("published_at cannot be later than retrieved_at")
        if self.event_time and self.event_time > self.retrieved_at:
            raise ValueError("event_time cannot be later than retrieved_at")
        if self.as_of_time > self.retrieved_at:
            raise ValueError("as_of_time cannot be later than retrieved_at")
        return self


class Claim(ContractModel):
    """A research assertion with machine-checkable support and blocking state."""

    claim_id: Identifier
    run_id: Identifier
    instrument_id: Identifier
    statement: str = Field(min_length=1, max_length=4000)
    claim_type: str = Field(min_length=1, max_length=80)
    material: bool = True
    quality_state: QualityState
    evidence_ids: list[Identifier] = Field(default_factory=list)
    citations: list[Citation] = Field(default_factory=list)
    validation_messages: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def citations_match_evidence(self) -> Claim:
        cited = {citation.evidence_id for citation in self.citations}
        if not cited.issubset(set(self.evidence_ids)):
            raise ValueError("every citation must reference an evidence_id on the claim")
        if self.quality_state in {QualityState.VERIFIED, QualityState.SUPPORTED} and (
            not self.evidence_ids or not self.citations
        ):
            raise ValueError("verified and supported claims require evidence and citations")
        return self

    @computed_field
    @property
    def blocking_issues(self) -> list[BlockingIssue]:
        if not self.material:
            return []
        reason_by_state = {
            QualityState.DISPUTED: BlockingReason.CONTRADICTORY_EVIDENCE,
            QualityState.STALE: BlockingReason.STALE_EVIDENCE,
            QualityState.UNSUPPORTED: BlockingReason.UNSUPPORTED_CLAIM,
            QualityState.UNAVAILABLE: BlockingReason.UNAVAILABLE_DATA,
        }
        if not self.evidence_ids:
            reason = BlockingReason.MISSING_EVIDENCE
        else:
            reason = reason_by_state.get(self.quality_state)
        if reason is None:
            return []
        return [
            BlockingIssue(
                code=reason,
                message=f"Material claim is {self.quality_state.value.replace('_', ' ')}.",
                source_id=self.claim_id,
            )
        ]

    @computed_field
    @property
    def blocks_approval(self) -> bool:
        return bool(self.blocking_issues)


class Forecast(ContractModel):
    """A time-bounded numerical expectation derived from cited evidence."""

    forecast_id: Identifier
    run_id: Identifier
    instrument_id: Identifier
    metric: str = Field(min_length=1, max_length=120)
    value: Decimal
    unit: str = Field(min_length=1, max_length=40)
    currency: CurrencyCode | None = None
    as_of_time: datetime
    target_time: datetime
    confidence: Probability
    methodology: str = Field(min_length=1, max_length=1000)
    evidence_ids: list[Identifier] = Field(min_length=1)
    citations: list[Citation] = Field(min_length=1)
    quality_state: QualityState

    @field_validator("as_of_time", "target_time")
    @classmethod
    def timestamps_are_aware(cls, value: datetime, info) -> datetime:
        return _require_aware(value, info.field_name)

    @model_validator(mode="after")
    def validate_forecast(self) -> Forecast:
        if self.target_time <= self.as_of_time:
            raise ValueError("target_time must be later than as_of_time")
        cited = {citation.evidence_id for citation in self.citations}
        if not cited.issubset(set(self.evidence_ids)):
            raise ValueError("forecast citations must reference forecast evidence_ids")
        return self

    @computed_field
    @property
    def blocking_issues(self) -> list[BlockingIssue]:
        reason_by_state = {
            QualityState.DISPUTED: BlockingReason.CONTRADICTORY_EVIDENCE,
            QualityState.STALE: BlockingReason.STALE_EVIDENCE,
            QualityState.UNSUPPORTED: BlockingReason.UNSUPPORTED_CLAIM,
            QualityState.UNAVAILABLE: BlockingReason.UNAVAILABLE_DATA,
        }
        reason = reason_by_state.get(self.quality_state)
        if reason is None:
            return []
        return [
            BlockingIssue(
                code=reason,
                message=f"Forecast is {self.quality_state.value.replace('_', ' ')}.",
                source_id=self.forecast_id,
            )
        ]

    @computed_field
    @property
    def blocks_approval(self) -> bool:
        return bool(self.blocking_issues)


class Scenario(ContractModel):
    """One probability-weighted path in an investment decision."""

    scenario_id: Identifier
    name: str = Field(min_length=1, max_length=80)
    probability: Probability
    narrative: str = Field(min_length=1, max_length=3000)
    forecast_ids: list[Identifier] = Field(default_factory=list)
    evidence_ids: list[Identifier] = Field(default_factory=list)
    catalysts: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    invalidation_conditions: list[str] = Field(default_factory=list)


class Recommendation(str, Enum):
    BUY = "buy"
    OVERWEIGHT = "overweight"
    HOLD = "hold"
    UNDERWEIGHT = "underweight"
    SELL = "sell"


class DecisionStatus(str, Enum):
    DRAFT = "draft"
    BLOCKED = "blocked"
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    REJECTED = "rejected"


class DecisionPacket(ContractModel):
    """The concise, auditable Investment Committee decision payload."""

    decision_id: Identifier
    run_id: Identifier
    instrument_id: Identifier
    asset_class: AssetClass
    as_of_time: datetime
    horizon_end: datetime
    recommendation: Recommendation
    confidence: Probability
    executive_summary: str = Field(min_length=1, max_length=2000)
    claims: list[Claim] = Field(default_factory=list)
    forecasts: list[Forecast] = Field(default_factory=list)
    scenarios: list[Scenario] = Field(default_factory=list)
    entry_price: PositiveDecimal | None = None
    stop_price: PositiveDecimal | None = None
    target_price: PositiveDecimal | None = None
    currency: CurrencyCode | None = None
    reward_risk_ratio: NonNegativeDecimal | None = None
    expected_return: Decimal | None = None
    proposed_order_id: Identifier | None = None
    status: DecisionStatus = DecisionStatus.DRAFT
    policy_issues: list[BlockingIssue] = Field(default_factory=list)

    @field_validator("as_of_time", "horizon_end")
    @classmethod
    def timestamps_are_aware(cls, value: datetime, info) -> datetime:
        return _require_aware(value, info.field_name)

    @model_validator(mode="after")
    def validate_packet(self) -> DecisionPacket:
        if self.horizon_end <= self.as_of_time:
            raise ValueError("horizon_end must be later than as_of_time")
        claim_ids = [claim.claim_id for claim in self.claims]
        forecast_ids = [forecast.forecast_id for forecast in self.forecasts]
        scenario_ids = [scenario.scenario_id for scenario in self.scenarios]
        if len(set(claim_ids)) != len(claim_ids):
            raise ValueError("claim IDs must be unique within a decision packet")
        if len(set(forecast_ids)) != len(forecast_ids):
            raise ValueError("forecast IDs must be unique within a decision packet")
        if len(set(scenario_ids)) != len(scenario_ids):
            raise ValueError("scenario IDs must be unique within a decision packet")
        if any(
            claim.run_id != self.run_id or claim.instrument_id != self.instrument_id
            for claim in self.claims
        ):
            raise ValueError("all claims must match the decision run and instrument")
        if any(
            forecast.run_id != self.run_id or forecast.instrument_id != self.instrument_id
            for forecast in self.forecasts
        ):
            raise ValueError("all forecasts must match the decision run and instrument")
        if any(forecast.target_time > self.horizon_end for forecast in self.forecasts):
            raise ValueError("forecast target_time cannot exceed the decision horizon")
        included_forecasts = set(forecast_ids)
        if any(
            not set(scenario.forecast_ids).issubset(included_forecasts)
            for scenario in self.scenarios
        ):
            raise ValueError("scenario forecast_ids must reference forecasts in the packet")
        if self.scenarios:
            total = sum((scenario.probability for scenario in self.scenarios), Decimal("0"))
            if abs(total - Decimal("1")) > Decimal("0.0001"):
                raise ValueError("scenario probabilities must sum to 1")
        if self.currency is None and any(
            price is not None for price in (self.entry_price, self.stop_price, self.target_price)
        ):
            raise ValueError("currency is required when packet price levels are present")
        if self.status is DecisionStatus.APPROVED and self.approval_blockers:
            raise ValueError("an approved decision cannot contain blocking issues")
        if self.status is DecisionStatus.BLOCKED and not self.approval_blockers:
            raise ValueError("a blocked decision must contain a blocking issue")
        return self

    @computed_field
    @property
    def approval_blockers(self) -> list[BlockingIssue]:
        claim_issues = [issue for claim in self.claims for issue in claim.blocking_issues]
        forecast_issues = [issue for forecast in self.forecasts for issue in forecast.blocking_issues]
        missing_research = []
        if not self.claims:
            missing_research = [
                BlockingIssue(
                    code=BlockingReason.MISSING_EVIDENCE,
                    message="A decision requires at least one evidence-backed claim.",
                    source_id=self.decision_id,
                )
            ]
        return [*missing_research, *claim_issues, *forecast_issues, *self.policy_issues]

    @computed_field
    @property
    def approval_eligible(self) -> bool:
        return not self.approval_blockers


class OrderSide(str, Enum):
    BUY = "buy"
    SELL = "sell"


class OrderType(str, Enum):
    MARKET = "market"
    LIMIT = "limit"


class TimeInForce(str, Enum):
    DAY = "day"
    GTC = "gtc"


class OrderIntent(ContractModel):
    """A proposed paper order; never an instruction to a live broker."""

    order_intent_id: Identifier
    run_id: Identifier
    decision_id: Identifier
    portfolio_id: Identifier
    instrument_id: Identifier
    side: OrderSide
    order_type: OrderType
    time_in_force: TimeInForce = TimeInForce.DAY
    quantity: Annotated[int, Field(gt=0)]
    limit_price: PositiveDecimal | None = None
    currency: CurrencyCode
    created_at: datetime
    price_as_of_time: datetime
    eligible_session: date
    idempotency_key: Identifier
    rationale: str = Field(min_length=1, max_length=1000)
    paper_only: bool = True

    @field_validator("created_at", "price_as_of_time")
    @classmethod
    def timestamps_are_aware(cls, value: datetime, info) -> datetime:
        return _require_aware(value, info.field_name)

    @model_validator(mode="after")
    def validate_order_prices(self) -> OrderIntent:
        if not self.paper_only:
            raise ValueError("the institutional-alpha contract permits paper orders only")
        if self.price_as_of_time > self.created_at:
            raise ValueError("price_as_of_time cannot be later than created_at")
        if self.eligible_session <= self.price_as_of_time.date():
            raise ValueError("eligible_session must be later than the price as-of date")
        if self.order_type is OrderType.LIMIT and self.limit_price is None:
            raise ValueError("limit_price is required for limit orders")
        if self.order_type is OrderType.MARKET and self.limit_price is not None:
            raise ValueError("market orders cannot include limit_price")
        return self


class RiskCheckStatus(str, Enum):
    PASS = "pass"
    WARN = "warn"
    FAIL = "fail"


class RiskCheck(ContractModel):
    check_id: Identifier
    rule_code: str = Field(min_length=1, max_length=120)
    status: RiskCheckStatus
    message: str = Field(min_length=1, max_length=1000)
    measured_value: Decimal | None = None
    limit_value: Decimal | None = None
    unit: str | None = Field(default=None, max_length=40)
    hard_limit: bool = True


class RiskDecisionStatus(str, Enum):
    APPROVED = "approved"
    APPROVED_WITH_WARNINGS = "approved_with_warnings"
    REJECTED = "rejected"


class RiskDecision(ContractModel):
    """Deterministic pre-trade result; hard failures always reject."""

    risk_decision_id: Identifier
    order_intent_id: Identifier
    evaluated_at: datetime
    status: RiskDecisionStatus
    checks: list[RiskCheck] = Field(min_length=1)
    policy_version: str = Field(min_length=1, max_length=120)
    evaluator: str = Field(min_length=1, max_length=120)

    @field_validator("evaluated_at")
    @classmethod
    def timestamp_is_aware(cls, value: datetime) -> datetime:
        return _require_aware(value, "evaluated_at")

    @model_validator(mode="after")
    def validate_risk_status(self) -> RiskDecision:
        check_ids = [check.check_id for check in self.checks]
        if len(set(check_ids)) != len(check_ids):
            raise ValueError("risk check IDs must be unique")
        hard_failure = any(
            check.hard_limit and check.status is RiskCheckStatus.FAIL for check in self.checks
        )
        if hard_failure and self.status is not RiskDecisionStatus.REJECTED:
            raise ValueError("a hard risk failure requires a rejected decision")
        if not hard_failure and self.status is RiskDecisionStatus.REJECTED:
            raise ValueError("a rejected decision requires at least one hard risk failure")
        return self

    @computed_field
    @property
    def blocks_order(self) -> bool:
        return self.status is RiskDecisionStatus.REJECTED


class Fill(ContractModel):
    """One simulated execution against a paper order."""

    fill_id: Identifier
    order_intent_id: Identifier
    execution_id: Identifier
    executed_at: datetime
    quantity: PositiveDecimal
    price: PositiveDecimal
    currency: CurrencyCode
    fees: NonNegativeDecimal = Decimal("0")
    venue: str = Field(min_length=1, max_length=80)
    simulated: bool = True

    @field_validator("executed_at")
    @classmethod
    def timestamp_is_aware(cls, value: datetime) -> datetime:
        return _require_aware(value, "executed_at")

    @model_validator(mode="after")
    def paper_fill_only(self) -> Fill:
        if not self.simulated:
            raise ValueError("the institutional-alpha contract permits simulated fills only")
        return self


class PositionSnapshot(ContractModel):
    position_snapshot_id: Identifier
    portfolio_id: Identifier
    instrument_id: Identifier
    asset_class: AssetClass
    as_of_time: datetime
    quantity: Decimal
    average_cost: NonNegativeDecimal
    mark_price: NonNegativeDecimal
    market_value: Decimal
    realized_pnl: Decimal = Decimal("0")
    unrealized_pnl: Decimal = Decimal("0")
    currency: CurrencyCode

    @field_validator("as_of_time")
    @classmethod
    def timestamp_is_aware(cls, value: datetime) -> datetime:
        return _require_aware(value, "as_of_time")


class PortfolioSnapshot(ContractModel):
    portfolio_snapshot_id: Identifier
    portfolio_id: Identifier
    as_of_time: datetime
    base_currency: CurrencyCode
    nav: NonNegativeDecimal
    cash: Decimal
    positions: list[PositionSnapshot] = Field(default_factory=list)
    gross_exposure: NonNegativeDecimal
    net_exposure: Decimal
    daily_pnl: Decimal = Decimal("0")
    drawdown: Probability = Decimal("0")

    @field_validator("as_of_time")
    @classmethod
    def timestamp_is_aware(cls, value: datetime) -> datetime:
        return _require_aware(value, "as_of_time")

    @model_validator(mode="after")
    def positions_are_not_from_the_future(self) -> PortfolioSnapshot:
        if any(position.as_of_time > self.as_of_time for position in self.positions):
            raise ValueError("position snapshots cannot be later than the portfolio snapshot")
        if any(position.portfolio_id != self.portfolio_id for position in self.positions):
            raise ValueError("all positions must belong to the snapshot portfolio")
        if self.gross_exposure < abs(self.net_exposure):
            raise ValueError("gross_exposure cannot be smaller than absolute net_exposure")
        return self


class RunStatus(str, Enum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RunManifest(ContractModel):
    """Reproducibility record for research, simulation, or paper-order runs."""

    run_id: Identifier
    schema_version: str = Field(min_length=1, max_length=40)
    run_type: str = Field(min_length=1, max_length=80)
    status: RunStatus
    started_at: datetime
    completed_at: datetime | None = None
    analysis_as_of_time: datetime
    code_version: str = Field(min_length=1, max_length=120)
    configuration_hash: str = Field(min_length=32, max_length=128)
    manifest_hash: str | None = Field(default=None, min_length=32, max_length=128)
    model_versions: dict[str, str] = Field(default_factory=dict)
    prompt_versions: dict[str, str] = Field(default_factory=dict)
    data_snapshot_ids: list[Identifier] = Field(default_factory=list)
    input_hashes: dict[str, str] = Field(default_factory=dict)
    output_artifact_ids: list[Identifier] = Field(default_factory=list)
    asset_scope: list[AssetClass] = Field(default_factory=lambda: [AssetClass.EQUITY, AssetClass.ETF])
    instruments: list[Identifier] = Field(default_factory=list)
    assumptions: dict[str, JsonValue] = Field(default_factory=dict)

    @field_validator("started_at", "completed_at", "analysis_as_of_time")
    @classmethod
    def timestamps_are_aware(cls, value: datetime | None, info) -> datetime | None:
        return None if value is None else _require_aware(value, info.field_name)

    @model_validator(mode="after")
    def validate_run_lifecycle(self) -> RunManifest:
        terminal = {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED}
        if self.status in terminal and self.completed_at is None:
            raise ValueError("terminal runs require completed_at")
        if self.status is RunStatus.RUNNING and self.completed_at is not None:
            raise ValueError("running runs cannot have completed_at")
        if self.completed_at and self.completed_at < self.started_at:
            raise ValueError("completed_at cannot be earlier than started_at")
        if self.status is RunStatus.COMPLETED and self.manifest_hash is None:
            raise ValueError("completed runs require manifest_hash")
        return self
