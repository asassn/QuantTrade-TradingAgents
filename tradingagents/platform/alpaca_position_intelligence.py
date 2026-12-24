"""Restart-safe TradingAgents review loop for Alpaca Paper positions.

The broker remains the source of truth for quantities, marks, and P&L.  This
module persists only plan lineage and read-only research/risk reviews.  It
never creates, replaces, cancels, or closes a broker order.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import tempfile
import threading
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Literal, Protocol

from pydantic import Field, ValidationError, field_validator, model_validator

from tradingagents.platform.alpaca_paper_read_only import (
    AlpacaPaperOpenOrder,
    AlpacaPaperPosition,
    AlpacaPaperSnapshot,
)
from tradingagents.platform.alpaca_paper_reconciliation import (
    AlpacaPaperReconciliation,
    broker_snapshot_hash,
)
from tradingagents.platform.contracts import (
    ContractModel,
    Identifier,
    NonNegativeDecimal,
    PositiveDecimal,
)

ROLE_ORDER = [
    "MARKET_ANALYST",
    "FUNDAMENTALS_ANALYST",
    "NEWS_ANALYST",
    "BULL_RESEARCHER",
    "BEAR_RESEARCHER",
    "RESEARCH_MANAGER_OR_SYNTHESIS",
    "TRADER",
    "RISK_MANAGER",
    "PORTFOLIO_MANAGER",
]

CALIBRATION_ACTIVATION_CHECKLIST_VERSION = (
    "alpaca-calibration-activation-checklist-1.1.0"
)
LEGACY_CALIBRATION_ACTIVATION_ACKNOWLEDGEMENTS = (
    "PACKET_HASH_VERIFIED",
    "CANDIDATE_DELTAS_REVIEWED",
    "EVIDENCE_COVERAGE_REVIEWED",
    "ROLLBACK_ANCHOR_ACKNOWLEDGED",
    "PROTECTED_BOUNDARIES_ACKNOWLEDGED",
)
CALIBRATION_ACTIVATION_ACKNOWLEDGEMENTS = (
    *LEGACY_CALIBRATION_ACTIVATION_ACKNOWLEDGEMENTS,
    "PROMOTION_DRY_RUN_REVIEWED",
)
CalibrationActivationAcknowledgement = Literal[
    "PACKET_HASH_VERIFIED",
    "CANDIDATE_DELTAS_REVIEWED",
    "EVIDENCE_COVERAGE_REVIEWED",
    "ROLLBACK_ANCHOR_ACKNOWLEDGED",
    "PROTECTED_BOUNDARIES_ACKNOWLEDGED",
    "PROMOTION_DRY_RUN_REVIEWED",
]


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


def _next_weekday(value: date) -> date:
    candidate = value + timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate += timedelta(days=1)
    return candidate


class AlpacaPositionPlan(ContractModel):
    scenario_id: Identifier
    trade_plan_id: Identifier
    symbol: str = Field(pattern=r"^[A-Z][A-Z0-9.]{0,9}$")
    company_name: str = Field(min_length=1, max_length=200)
    sector: str = Field(min_length=1, max_length=120)
    entry_zone_low: PositiveDecimal
    entry_zone_high: PositiveDecimal
    stop_price: PositiveDecimal
    target_price: PositiveDecimal
    maximum_holding_sessions: int = Field(ge=1, le=252)
    maximum_quantity: int = Field(ge=1)
    plan_content_hash: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def levels_are_coherent(self) -> AlpacaPositionPlan:
        if not self.stop_price < self.entry_zone_low <= self.entry_zone_high < self.target_price:
            raise ValueError("position intelligence plan levels are incoherent")
        return self

    @classmethod
    def create(
        cls,
        *,
        scenario_id: str,
        trade_plan_id: str,
        symbol: str,
        company_name: str,
        sector: str,
        entry_zone_low: Decimal | str,
        entry_zone_high: Decimal | str,
        stop_price: Decimal | str,
        target_price: Decimal | str,
        maximum_holding_sessions: int,
        maximum_quantity: int,
    ) -> AlpacaPositionPlan:
        material = {
            "scenario_id": scenario_id,
            "trade_plan_id": trade_plan_id,
            "symbol": symbol,
            "company_name": company_name,
            "sector": sector,
            "entry_zone_low": str(entry_zone_low),
            "entry_zone_high": str(entry_zone_high),
            "stop_price": str(stop_price),
            "target_price": str(target_price),
            "maximum_holding_sessions": maximum_holding_sessions,
            "maximum_quantity": maximum_quantity,
        }
        return cls(
            **material,
            plan_content_hash=hashlib.sha256(_canonical_bytes(material)).hexdigest(),
        )


class AlpacaPositionPlanBinding(ContractModel):
    binding_id: Identifier
    account_reference: str = Field(pattern=r"^••••.{4}$")
    order_reference: str = Field(pattern=r"^••••[A-Za-z0-9]{6}$")
    symbol: str = Field(pattern=r"^[A-Z][A-Z0-9.]{0,9}$")
    quantity: PositiveDecimal
    scenario_id: Identifier
    trade_plan_id: Identifier
    plan_content_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    stop_price: PositiveDecimal
    target_price: PositiveDecimal
    maximum_holding_sessions: int = Field(ge=1, le=252)
    created_at: datetime
    lineage: Literal["CONFIRMED_AEGIS_SUBMISSION", "RECOVERED_EXACT_OPEN_ORDER"]
    broker_mutation: Literal[False] = False
    live_capital_authorized: Literal[False] = False

    @field_validator("created_at")
    @classmethod
    def created_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("binding created_at must include a timezone")
        return value


class AlpacaPositionRoleReview(ContractModel):
    role: str
    conclusion: str = Field(min_length=1, max_length=4_000)
    evidence_state: Literal["BROKER_CITED", "LIVE_CITED", "UNAVAILABLE"]
    stance: Literal[
        "SUPPORT", "CHALLENGE", "CAUTION", "NEUTRAL", "DECISION", "GUARDRAIL"
    ] = "NEUTRAL"
    argument_effect: Literal[
        "SUPPORTS", "CHALLENGES", "CONSTRAINS", "NEUTRAL"
    ] = "NEUTRAL"
    review_weight: int = Field(default=0, ge=0, le=100)
    weight_basis: Literal[
        "EVIDENCE_COVERAGE", "RULE_PRIORITY", "PORTFOLIO_CONTEXT"
    ] = "EVIDENCE_COVERAGE"
    cited_evidence_types: list[
        Literal["MARKET", "NEWS", "FUNDAMENTALS"]
    ] = Field(default_factory=list, max_length=3)
    control_effect: Literal[False] = False
    order_action_allowed: Literal[False] = False


class AlpacaPositionEvidenceItem(ContractModel):
    evidence_type: Literal["MARKET", "NEWS", "FUNDAMENTALS"]
    availability: Literal["AVAILABLE", "UNAVAILABLE"]
    source_name: str = Field(min_length=1, max_length=120)
    as_of_time: datetime
    retrieved_at: datetime
    summary: str = Field(min_length=1, max_length=1_200)
    content_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    unavailable_reason: str | None = Field(default=None, min_length=1, max_length=500)

    @field_validator("as_of_time", "retrieved_at")
    @classmethod
    def evidence_time_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("evidence timestamps must include a timezone")
        return value

    @model_validator(mode="after")
    def evidence_state_is_coherent(self) -> AlpacaPositionEvidenceItem:
        if self.as_of_time > self.retrieved_at:
            raise ValueError("evidence as-of time cannot follow retrieval")
        if self.availability == "AVAILABLE":
            if self.content_hash is None or self.unavailable_reason is not None:
                raise ValueError("available evidence requires a hash and no unavailable reason")
        elif self.content_hash is not None or self.unavailable_reason is None:
            raise ValueError("unavailable evidence requires a reason and no content hash")
        return self


class AlpacaPositionEvidenceBundle(ContractModel):
    schema_version: Literal["alpaca-position-evidence-1.0.0"] = (
        "alpaca-position-evidence-1.0.0"
    )
    symbol: str = Field(pattern=r"^[A-Z][A-Z0-9.]{0,9}$")
    collected_at: datetime
    items: list[AlpacaPositionEvidenceItem] = Field(min_length=3, max_length=3)
    bundle_hash: str = Field(pattern=r"^[a-f0-9]{64}$")

    @field_validator("collected_at")
    @classmethod
    def collected_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("collected_at must include a timezone")
        return value

    @model_validator(mode="after")
    def evidence_types_are_exact(self) -> AlpacaPositionEvidenceBundle:
        if [item.evidence_type for item in self.items] != [
            "MARKET",
            "NEWS",
            "FUNDAMENTALS",
        ]:
            raise ValueError("position evidence types or order are invalid")
        material = {
            "symbol": self.symbol,
            "collected_at": self.collected_at.isoformat(),
            "items": [item.model_dump(mode="json") for item in self.items],
        }
        if hashlib.sha256(_canonical_bytes(material)).hexdigest() != self.bundle_hash:
            raise ValueError("position evidence bundle hash is invalid")
        return self


class AlpacaPositionEvidenceChange(ContractModel):
    evidence_type: Literal["MARKET", "NEWS", "FUNDAMENTALS"]
    change_state: Literal[
        "NEW",
        "UNCHANGED",
        "CHANGED",
        "BECAME_AVAILABLE",
        "BECAME_UNAVAILABLE",
    ]
    previous_availability: Literal["AVAILABLE", "UNAVAILABLE"] | None = None
    current_availability: Literal["AVAILABLE", "UNAVAILABLE"]
    summary_changed: bool


class AlpacaPositionRoleChange(ContractModel):
    role: str
    previous_stance: Literal[
        "SUPPORT", "CHALLENGE", "CAUTION", "NEUTRAL", "DECISION", "GUARDRAIL"
    ] | None = None
    current_stance: Literal[
        "SUPPORT", "CHALLENGE", "CAUTION", "NEUTRAL", "DECISION", "GUARDRAIL"
    ]
    previous_argument_effect: Literal[
        "SUPPORTS", "CHALLENGES", "CONSTRAINS", "NEUTRAL"
    ] | None = None
    current_argument_effect: Literal[
        "SUPPORTS", "CHALLENGES", "CONSTRAINS", "NEUTRAL"
    ]
    weight_delta: int = Field(ge=-100, le=100)
    conclusion_changed: bool


class AlpacaPositionReviewComparison(ContractModel):
    previous_review_id: Identifier
    previous_reviewed_at: datetime
    evidence_changes: list[AlpacaPositionEvidenceChange] = Field(
        min_length=3, max_length=3
    )
    role_changes: list[AlpacaPositionRoleChange] = Field(min_length=9, max_length=9)
    deterministic_action_changed: bool
    primary_alert_changed: bool
    summary: str = Field(min_length=1, max_length=500)

    @field_validator("previous_reviewed_at")
    @classmethod
    def previous_reviewed_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("previous review time must include a timezone")
        return value


class AlpacaPositionDailyReview(ContractModel):
    review_id: Identifier
    account_reference: str = Field(pattern=r"^••••.{4}$")
    broker_snapshot_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    binding_id: Identifier | None
    symbol: str
    review_session: date
    reviewed_at: datetime
    sessions_reviewed: int = Field(ge=1)
    quantity: PositiveDecimal
    average_entry_price: NonNegativeDecimal
    current_price: NonNegativeDecimal
    market_value: Decimal
    unrealized_pnl: Decimal
    stop_price: PositiveDecimal | None
    target_price: PositiveDecimal | None
    research_state: Literal[
        "EVIDENCE_CONNECTED",
        "EVIDENCE_PARTIAL",
        "BROKER_ONLY",
        "PLAN_LINK_REQUIRED",
    ]
    evidence_bundle: AlpacaPositionEvidenceBundle | None = None
    monitoring_state: Literal["WATCH", "EXIT_REVIEW", "BLOCKED"]
    primary_alert: Literal[
        "PRICE_INSIDE_PLAN",
        "STOP_BREACH",
        "TARGET_REACHED",
        "PLAN_LINK_REQUIRED",
    ]
    deterministic_action: Literal["NO_EXIT", "EXIT_REVIEW_REQUIRED", "BLOCKED"]
    next_review_due: date
    role_reviews: list[AlpacaPositionRoleReview] = Field(min_length=9, max_length=9)
    comparison: AlpacaPositionReviewComparison | None = None
    agent_weight_version: str = "agent-weights-baseline-v1"
    calibration_packet_id: Identifier | None = None
    paper_only: Literal[True] = True
    tradingagents_interpretation_only: Literal[True] = True
    broker_action_authorized: Literal[False] = False
    live_capital_authorized: Literal[False] = False

    @field_validator("reviewed_at")
    @classmethod
    def reviewed_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("reviewed_at must include a timezone")
        return value

    @model_validator(mode="after")
    def review_is_fail_closed(self) -> AlpacaPositionDailyReview:
        if [item.role for item in self.role_reviews] != ROLE_ORDER:
            raise ValueError("position review roles differ from TradingAgents order")
        if self.binding_id is None and self.research_state != "PLAN_LINK_REQUIRED":
            raise ValueError("unbound position review must require plan lineage")
        if self.deterministic_action == "EXIT_REVIEW_REQUIRED" and self.monitoring_state != "EXIT_REVIEW":
            raise ValueError("exit review action and state differ")
        return self


class AlpacaPositionReviewHistoryItem(ContractModel):
    review_id: Identifier
    review_session: date
    reviewed_at: datetime
    current_price: NonNegativeDecimal
    research_state: Literal[
        "EVIDENCE_CONNECTED",
        "EVIDENCE_PARTIAL",
        "BROKER_ONLY",
        "PLAN_LINK_REQUIRED",
    ]
    primary_alert: Literal[
        "PRICE_INSIDE_PLAN",
        "STOP_BREACH",
        "TARGET_REACHED",
        "PLAN_LINK_REQUIRED",
    ]
    deterministic_action: Literal["NO_EXIT", "EXIT_REVIEW_REQUIRED", "BLOCKED"]
    support_weight: int = Field(ge=0, le=900)
    challenge_weight: int = Field(ge=0, le=900)
    constraint_weight: int = Field(ge=0, le=900)
    changed_evidence_count: int = Field(ge=0, le=3)
    moved_role_count: int = Field(ge=0, le=9)
    comparison_summary: str | None = Field(default=None, max_length=500)

    @field_validator("reviewed_at")
    @classmethod
    def reviewed_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("review history time must include a timezone")
        return value


class AlpacaPositionReviewSubject(ContractModel):
    symbol: str
    quantity: PositiveDecimal
    current_price: NonNegativeDecimal
    market_value: Decimal
    unrealized_pnl: Decimal
    binding_id: Identifier | None
    plan_status: Literal["LINKED", "LINK_REQUIRED"]
    review_due: bool
    latest_review: AlpacaPositionDailyReview | None
    review_history: list[AlpacaPositionReviewHistoryItem] = Field(
        default_factory=list, max_length=8
    )


class AlpacaCompletedTradeRoleAttribution(ContractModel):
    role: str
    stance: Literal[
        "SUPPORT", "CHALLENGE", "CAUTION", "NEUTRAL", "DECISION", "GUARDRAIL"
    ]
    argument_effect: Literal[
        "SUPPORTS", "CHALLENGES", "CONSTRAINS", "NEUTRAL"
    ]
    review_weight: int = Field(ge=0, le=100)
    weight_basis: Literal[
        "EVIDENCE_COVERAGE", "RULE_PRIORITY", "PORTFOLIO_CONTEXT"
    ]


class AlpacaCompletedTradeRecord(ContractModel):
    trade_id: Identifier
    symbol: str = Field(pattern=r"^[A-Z][A-Z0-9.]{0,9}$")
    quantity: PositiveDecimal
    entry_order_reference: str
    exit_order_reference: str
    entry_price: PositiveDecimal
    exit_price: PositiveDecimal
    entry_filled_at: datetime
    exit_filled_at: datetime
    gross_realized_pnl: Decimal
    gross_return_fraction: Decimal
    scenario_id: Identifier | None = None
    trade_plan_id: Identifier | None = None
    entry_fees: NonNegativeDecimal | None = None
    exit_fees: NonNegativeDecimal | None = None
    total_fees: NonNegativeDecimal | None = None
    net_realized_pnl: Decimal | None = None
    net_return_fraction: Decimal | None = None
    holding_seconds: int = Field(ge=0)
    source: Literal["alpaca_paper_exact_matched_fills"] = (
        "alpaca_paper_exact_matched_fills"
    )
    exact_cost_basis: Literal[True] = True
    fees_included: bool = False
    fee_source: Literal["broker_supplied_order_fields"] | None = None
    paper_only: Literal[True] = True
    live_capital_authorized: Literal[False] = False

    @field_validator("entry_filled_at", "exit_filled_at")
    @classmethod
    def fill_times_are_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("completed trade fill time must include a timezone")
        return value

    @model_validator(mode="after")
    def fill_order_is_coherent(self) -> AlpacaCompletedTradeRecord:
        if self.exit_filled_at < self.entry_filled_at:
            raise ValueError("completed trade exit precedes entry")
        if self.fees_included:
            if None in {
                self.entry_fees,
                self.exit_fees,
                self.total_fees,
                self.net_realized_pnl,
                self.net_return_fraction,
                self.fee_source,
            }:
                raise ValueError("fee-aware completed trade is incomplete")
            if self.total_fees != self.entry_fees + self.exit_fees:
                raise ValueError("completed trade fees do not reconcile")
            if self.net_realized_pnl != self.gross_realized_pnl - self.total_fees:
                raise ValueError("completed trade net P&L does not reconcile")
            entry_notional = self.entry_price * self.quantity
            if self.net_return_fraction != self.net_realized_pnl / entry_notional:
                raise ValueError("completed trade net return does not reconcile")
        elif any(
            value is not None
            for value in (
                self.entry_fees,
                self.exit_fees,
                self.total_fees,
                self.net_realized_pnl,
                self.net_return_fraction,
                self.fee_source,
            )
        ):
            raise ValueError("fees cannot be partially inferred")
        return self


class AlpacaCompletedTradeBenchmark(ContractModel):
    trade_id: Identifier
    symbol: str = Field(pattern=r"^[A-Z][A-Z0-9.]{0,9}$")
    exit_order_reference: str
    benchmark_symbol: Literal["SPY"] = "SPY"
    entry_session: date
    exit_session: date
    entry_price: PositiveDecimal
    exit_price: PositiveDecimal
    benchmark_return_fraction: Decimal
    excess_return_fraction: Decimal
    holding_regime: Literal[
        "BROAD_MARKET_UP", "BROAD_MARKET_DOWN", "BROAD_MARKET_FLAT"
    ]
    methodology: Literal["SPY_SESSION_OPEN_ON_FILL_DATE"] = (
        "SPY_SESSION_OPEN_ON_FILL_DATE"
    )
    source_name: str = Field(min_length=1, max_length=80)
    paper_only: Literal[True] = True
    live_capital_authorized: Literal[False] = False

    @model_validator(mode="after")
    def benchmark_math_is_exact(self) -> AlpacaCompletedTradeBenchmark:
        expected = (self.exit_price - self.entry_price) / self.entry_price
        if self.benchmark_return_fraction != expected:
            raise ValueError("benchmark return does not reconcile")
        if self.exit_session < self.entry_session:
            raise ValueError("benchmark exit session precedes entry session")
        return self


class AlpacaCompletedTradeAttribution(ContractModel):
    symbol: str = Field(pattern=r"^[A-Z][A-Z0-9.]{0,9}$")
    exit_order_reference: str
    review_id: Identifier
    reviewed_at: datetime
    primary_alert: Literal[
        "PRICE_INSIDE_PLAN",
        "STOP_BREACH",
        "TARGET_REACHED",
        "PLAN_LINK_REQUIRED",
    ]
    deterministic_action: Literal["NO_EXIT", "EXIT_REVIEW_REQUIRED", "BLOCKED"]
    support_weight: int = Field(ge=0, le=900)
    challenge_weight: int = Field(ge=0, le=900)
    constraint_weight: int = Field(ge=0, le=900)
    leading_roles: list[AlpacaCompletedTradeRoleAttribution] = Field(
        min_length=1, max_length=3
    )
    role_attributions: list[AlpacaCompletedTradeRoleAttribution] = Field(
        min_length=9, max_length=9
    )
    previous_review_id: Identifier | None = None
    evidence_changes: list[AlpacaPositionEvidenceChange] = Field(
        default_factory=list, max_length=3
    )
    moved_role_count: int = Field(default=0, ge=0, le=9)
    comparison_summary: str | None = Field(default=None, max_length=500)
    agent_weight_version: str = "agent-weights-baseline-v1"
    calibration_packet_id: Identifier | None = None
    attribution_basis: Literal["LATEST_REVIEW_AT_OR_BEFORE_EXIT"] = (
        "LATEST_REVIEW_AT_OR_BEFORE_EXIT"
    )
    deterministic_rule_owned: Literal[True] = True
    paper_only: Literal[True] = True
    broker_action_authorized: Literal[False] = False
    live_capital_authorized: Literal[False] = False

    @field_validator("reviewed_at")
    @classmethod
    def reviewed_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("trade attribution review time must include a timezone")
        return value


class AlpacaCompletedTradeQuality(ContractModel):
    trade_id: Identifier
    symbol: str = Field(pattern=r"^[A-Z][A-Z0-9.]{0,9}$")
    exit_order_reference: str
    gross_metrics_qualified: Literal[True] = True
    fee_metrics_qualified: bool
    scorecard_qualified: bool
    role_coverage_count: int = Field(ge=0, le=9)
    qualification_issues: list[
        Literal[
            "ENTRY_OR_EXIT_FEES_MISSING",
            "HISTORICAL_REVIEW_MISSING",
            "NINE_ROLE_COVERAGE_INCOMPLETE",
        ]
    ] = Field(default_factory=list)
    paper_only: Literal[True] = True
    live_capital_authorized: Literal[False] = False


class AlpacaAgentWeightCandidate(ContractModel):
    role: str
    baseline_weight: int = Field(ge=0, le=100)
    candidate_weight: int = Field(ge=0, le=100)
    weight_delta: int = Field(ge=-5, le=5)
    directional_observations: int = Field(ge=0)
    protected_role: bool
    state: Literal["PROTECTED", "SAMPLE_GATE", "PROPOSED"]


class AlpacaCalibrationGovernance(ContractModel):
    schema_version: Literal["alpaca-calibration-governance-1.0.0"] = (
        "alpaca-calibration-governance-1.0.0"
    )
    baseline_version: Literal["agent-weights-baseline-v1"] = (
        "agent-weights-baseline-v1"
    )
    shadow_version: str = "shadow-candidate-v1:no-exit"
    promotion_version: str | None = None
    qualified_exit_count: int = Field(default=0, ge=0)
    shadow_exit_minimum: Literal[10] = 10
    promotion_exit_minimum: Literal[30] = 30
    observed_spy_regime_count: int = Field(default=0, ge=0, le=3)
    promotion_spy_regime_minimum: Literal[2] = 2
    per_agent_directional_minimum: Literal[10] = 10
    affected_agent_count: int = Field(default=0, ge=0, le=9)
    affected_agent_ready_count: int = Field(default=0, ge=0, le=9)
    shadow_ready: bool = False
    promotion_review_ready: bool = False
    candidates: list[AlpacaAgentWeightCandidate] = Field(
        default_factory=list, max_length=9
    )
    maximum_weight_delta: Literal[5] = 5
    human_approval_required: Literal[True] = True
    automatic_promotion_authorized: Literal[False] = False
    deterministic_controls_reweighted: Literal[False] = False
    broker_mutation: Literal[False] = False
    live_capital_authorized: Literal[False] = False


class AlpacaCalibrationPromotionPacket(ContractModel):
    schema_version: Literal["alpaca-calibration-promotion-packet-1.0.0"] = (
        "alpaca-calibration-promotion-packet-1.0.0"
    )
    packet_id: Identifier
    generated_at: datetime
    baseline_version: Literal["agent-weights-baseline-v1"] = (
        "agent-weights-baseline-v1"
    )
    shadow_version: str
    candidate_version: str
    qualified_exit_count: int = Field(ge=30)
    spy_regimes: list[
        Literal["BROAD_MARKET_UP", "BROAD_MARKET_DOWN", "BROAD_MARKET_FLAT"]
    ] = Field(min_length=2, max_length=3)
    source_exit_references: list[str] = Field(min_length=30)
    proposed_candidates: list[AlpacaAgentWeightCandidate] = Field(
        min_length=1, max_length=6
    )
    maximum_weight_delta: Literal[5] = 5
    per_agent_directional_minimum: Literal[10] = 10
    human_approval_required: Literal[True] = True
    typed_confirmation_required: Literal[True] = True
    rollback_baseline_version: Literal["agent-weights-baseline-v1"] = (
        "agent-weights-baseline-v1"
    )
    automatic_promotion_authorized: Literal[False] = False
    deterministic_controls_reweighted: Literal[False] = False
    broker_mutation: Literal[False] = False
    live_capital_authorized: Literal[False] = False
    packet_hash: str = Field(pattern=r"^[a-f0-9]{64}$")

    @field_validator("generated_at")
    @classmethod
    def generated_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("promotion packet time must include a timezone")
        return value

    @model_validator(mode="after")
    def packet_hash_is_exact(self) -> AlpacaCalibrationPromotionPacket:
        material = self.model_dump(mode="json", exclude={"packet_hash"})
        expected = hashlib.sha256(_canonical_bytes(material)).hexdigest()
        if self.packet_hash != expected:
            raise ValueError("calibration promotion packet hash is invalid")
        return self


class AlpacaCalibrationDryRunDriver(ContractModel):
    role: str
    argument_effect: Literal[
        "SUPPORTS", "CHALLENGES", "CONSTRAINS", "NEUTRAL"
    ]
    baseline_weight: int = Field(ge=0, le=100)
    candidate_weight: int = Field(ge=0, le=100)
    weight_delta: int = Field(ge=-5, le=5)
    signed_influence_delta: int = Field(ge=-5, le=5)


class AlpacaCalibrationDryRunEntry(ContractModel):
    symbol: str = Field(pattern=r"^[A-Z][A-Z0-9.]{0,9}$")
    exit_order_reference: str
    review_id: Identifier
    reviewed_at: datetime
    deterministic_action: Literal["NO_EXIT", "EXIT_REVIEW_REQUIRED", "BLOCKED"]
    baseline_support_weight: int = Field(ge=0, le=900)
    baseline_challenge_weight: int = Field(ge=0, le=900)
    candidate_support_weight: int = Field(ge=0, le=900)
    candidate_challenge_weight: int = Field(ge=0, le=900)
    baseline_advisory: Literal[
        "SUPPORT_LEADS", "CHALLENGE_LEADS", "BALANCED"
    ]
    candidate_advisory: Literal[
        "SUPPORT_LEADS", "CHALLENGE_LEADS", "BALANCED"
    ]
    advisory_changed: bool
    baseline_disagreement_score: Decimal = Field(ge=0, le=1)
    candidate_disagreement_score: Decimal = Field(ge=0, le=1)
    disagreement_delta: Decimal = Field(ge=-1, le=1)
    agent_drivers: list[AlpacaCalibrationDryRunDriver] = Field(
        min_length=1, max_length=6
    )
    historical_record_mutated: Literal[False] = False

    @field_validator("reviewed_at")
    @classmethod
    def reviewed_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("calibration replay time must include a timezone")
        return value


class AlpacaCalibrationPromotionDryRun(ContractModel):
    schema_version: Literal["alpaca-calibration-promotion-dry-run-1.0.0"] = (
        "alpaca-calibration-promotion-dry-run-1.0.0"
    )
    packet_id: Identifier
    packet_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    generated_at: datetime
    baseline_version: str
    candidate_version: str
    qualified_exit_count: int = Field(ge=30)
    changed_advisory_count: int = Field(ge=0)
    unchanged_advisory_count: int = Field(ge=0)
    disagreement_increased_count: int = Field(ge=0)
    disagreement_decreased_count: int = Field(ge=0)
    disagreement_unchanged_count: int = Field(ge=0)
    entries: list[AlpacaCalibrationDryRunEntry] = Field(min_length=30)
    methodology: Literal[
        "REWEIGHT_RECORDED_DIRECTIONAL_ARGUMENTS_WITHOUT_HINDSIGHT"
    ] = "REWEIGHT_RECORDED_DIRECTIONAL_ARGUMENTS_WITHOUT_HINDSIGHT"
    historical_decisions_rewritten: Literal[False] = False
    deterministic_controls_reweighted: Literal[False] = False
    broker_mutation: Literal[False] = False
    live_capital_authorized: Literal[False] = False
    replay_hash: str = Field(pattern=r"^[a-f0-9]{64}$")

    @field_validator("generated_at")
    @classmethod
    def generated_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("calibration dry-run time must include a timezone")
        return value

    @model_validator(mode="after")
    def replay_is_exact(self) -> AlpacaCalibrationPromotionDryRun:
        if self.qualified_exit_count != len(self.entries):
            raise ValueError("calibration dry-run exit count is invalid")
        if self.changed_advisory_count != sum(
            item.advisory_changed for item in self.entries
        ):
            raise ValueError("calibration dry-run advisory count is invalid")
        if self.unchanged_advisory_count != (
            len(self.entries) - self.changed_advisory_count
        ):
            raise ValueError("calibration dry-run unchanged count is invalid")
        disagreement_counts = (
            self.disagreement_increased_count
            + self.disagreement_decreased_count
            + self.disagreement_unchanged_count
        )
        if disagreement_counts != len(self.entries):
            raise ValueError("calibration dry-run disagreement count is invalid")
        material = self.model_dump(mode="json", exclude={"replay_hash"})
        expected = hashlib.sha256(_canonical_bytes(material)).hexdigest()
        if self.replay_hash != expected:
            raise ValueError("calibration promotion dry-run hash is invalid")
        return self


class AlpacaCalibrationDecisionError(ValueError):
    """Fail-closed paper calibration decision error."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class AlpacaCalibrationDecisionRecord(ContractModel):
    schema_version: Literal[
        "alpaca-calibration-decision-1.0.0",
        "alpaca-calibration-decision-1.1.0",
        "alpaca-calibration-decision-1.2.0",
    ] = "alpaca-calibration-decision-1.2.0"
    record_id: Identifier
    action: Literal["PROMOTE", "RETAIN", "ROLLBACK"]
    recorded_at: datetime
    reviewer_id: str = Field(min_length=3, max_length=120)
    reviewer_count_required: Literal[1] = 1
    future_live_capital_reviewer_minimum: Literal[2] = 2
    packet_id: Identifier
    packet_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    from_version: str = Field(min_length=1, max_length=160)
    to_version: str = Field(min_length=1, max_length=160)
    proposed_candidates: list[AlpacaAgentWeightCandidate] = Field(
        min_length=1, max_length=6
    )
    confirmation_phrase_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    activation_checklist_version: Literal[
        "alpaca-calibration-activation-checklist-1.0.0",
        "alpaca-calibration-activation-checklist-1.1.0",
    ] | None = None
    activation_acknowledged_at: datetime | None = None
    activation_acknowledgements: list[
        CalibrationActivationAcknowledgement
    ] = Field(default_factory=list, max_length=6)
    activation_acknowledgement_hash: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{64}$"
    )
    activation_dry_run_hash: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{64}$"
    )
    post_promotion_recommendation: Literal["RETAIN", "ROLLBACK"] | None = None
    post_promotion_qualified_exit_count: int | None = Field(default=None, ge=10)
    post_promotion_spy_regime_count: int | None = Field(
        default=None, ge=2, le=3
    )
    candidate_alignment_score: Decimal | None = None
    baseline_alignment_score: Decimal | None = None
    alignment_delta: Decimal | None = None
    rollback_baseline_version: Literal["agent-weights-baseline-v1"] = (
        "agent-weights-baseline-v1"
    )
    paper_only: Literal[True] = True
    automatic_promotion_authorized: Literal[False] = False
    deterministic_controls_reweighted: Literal[False] = False
    broker_mutation: Literal[False] = False
    order_action_authorized: Literal[False] = False
    live_capital_authorized: Literal[False] = False
    record_hash: str = Field(pattern=r"^[a-f0-9]{64}$")

    @field_validator("recorded_at")
    @classmethod
    def recorded_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("calibration decision time must include a timezone")
        return value

    @field_validator("activation_acknowledged_at")
    @classmethod
    def activation_acknowledged_at_is_aware(
        cls, value: datetime | None
    ) -> datetime | None:
        if value is not None and (
            value.tzinfo is None or value.utcoffset() is None
        ):
            raise ValueError(
                "activation acknowledgement time must include a timezone"
            )
        return value

    @model_validator(mode="after")
    def record_hash_is_exact(self) -> AlpacaCalibrationDecisionRecord:
        acknowledgement_values = (
            self.activation_checklist_version,
            self.activation_acknowledged_at,
            self.activation_acknowledgement_hash,
            self.activation_dry_run_hash,
        )
        if self.schema_version in {
            "alpaca-calibration-decision-1.1.0",
            "alpaca-calibration-decision-1.2.0",
        }:
            if self.action == "PROMOTE":
                required_values = (
                    acknowledgement_values[:3]
                    if self.schema_version
                    == "alpaca-calibration-decision-1.1.0"
                    else acknowledgement_values
                )
                if any(value is None for value in required_values):
                    raise ValueError(
                        "promotion decision requires activation acknowledgements"
                    )
                expected_version = (
                    "alpaca-calibration-activation-checklist-1.0.0"
                    if self.schema_version
                    == "alpaca-calibration-decision-1.1.0"
                    else CALIBRATION_ACTIVATION_CHECKLIST_VERSION
                )
                expected_acknowledgements = (
                    LEGACY_CALIBRATION_ACTIVATION_ACKNOWLEDGEMENTS
                    if self.schema_version
                    == "alpaca-calibration-decision-1.1.0"
                    else CALIBRATION_ACTIVATION_ACKNOWLEDGEMENTS
                )
                if self.activation_checklist_version != expected_version or tuple(
                    self.activation_acknowledgements
                ) != expected_acknowledgements:
                    raise ValueError(
                        "promotion decision acknowledgement set is invalid"
                    )
                acknowledgement_material = {
                    "version": self.activation_checklist_version,
                    "acknowledged_at": self.activation_acknowledged_at.isoformat(),
                    "packet_id": self.packet_id,
                    "packet_hash": self.packet_hash,
                    "acknowledgements": self.activation_acknowledgements,
                }
                if self.schema_version == "alpaca-calibration-decision-1.2.0":
                    acknowledgement_material["dry_run_hash"] = (
                        self.activation_dry_run_hash
                    )
                expected_acknowledgement_hash = hashlib.sha256(
                    _canonical_bytes(acknowledgement_material)
                ).hexdigest()
                if (
                    self.activation_acknowledgement_hash
                    != expected_acknowledgement_hash
                ):
                    raise ValueError(
                        "activation acknowledgement hash is invalid"
                    )
            elif any(value is not None for value in acknowledgement_values) or (
                self.activation_acknowledgements
            ):
                raise ValueError(
                    "non-promotion decision cannot include activation acknowledgements"
                )
        elif any(value is not None for value in acknowledgement_values) or (
            self.activation_acknowledgements
        ):
            raise ValueError(
                "legacy decision cannot include activation acknowledgements"
            )
        observation_values = (
            self.post_promotion_recommendation,
            self.post_promotion_qualified_exit_count,
            self.post_promotion_spy_regime_count,
            self.candidate_alignment_score,
            self.baseline_alignment_score,
            self.alignment_delta,
        )
        if self.action == "RETAIN" and any(
            value is None for value in observation_values
        ):
            raise ValueError("retain decision requires exact observation evidence")
        if self.action != "RETAIN" and any(
            value is not None for value in observation_values
        ):
            raise ValueError("non-retain decision cannot include observation evidence")
        excluded_fields = {"record_hash"}
        if self.schema_version == "alpaca-calibration-decision-1.0.0":
            excluded_fields.update(
                {
                    "activation_checklist_version",
                    "activation_acknowledged_at",
                    "activation_acknowledgements",
                    "activation_acknowledgement_hash",
                    "activation_dry_run_hash",
                }
            )
        elif self.schema_version == "alpaca-calibration-decision-1.1.0":
            excluded_fields.add("activation_dry_run_hash")
        material = self.model_dump(mode="json", exclude=excluded_fields)
        expected = hashlib.sha256(_canonical_bytes(material)).hexdigest()
        if self.record_hash != expected:
            raise ValueError("calibration decision record hash is invalid")
        return self


class AlpacaCalibrationDeployment(ContractModel):
    schema_version: Literal["alpaca-calibration-deployment-1.0.0"] = (
        "alpaca-calibration-deployment-1.0.0"
    )
    state: Literal["BASELINE", "PAPER_CANDIDATE_ACTIVE"] = "BASELINE"
    active_version: str = "agent-weights-baseline-v1"
    active_packet_id: Identifier | None = None
    effective_candidates: list[AlpacaAgentWeightCandidate] = Field(
        default_factory=list, max_length=6
    )
    decision_records: list[AlpacaCalibrationDecisionRecord] = Field(
        default_factory=list
    )
    decision_chain_hash: str = Field(
        default="4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945",
        pattern=r"^[a-f0-9]{64}$",
    )
    paper_reviewer_minimum: Literal[1] = 1
    future_live_capital_reviewer_minimum: Literal[2] = 2
    typed_confirmation_required: Literal[True] = True
    rollback_available: bool = False
    retention_acknowledged: bool = False
    paper_only: Literal[True] = True
    automatic_promotion_authorized: Literal[False] = False
    deterministic_controls_reweighted: Literal[False] = False
    broker_mutation: Literal[False] = False
    order_action_authorized: Literal[False] = False
    live_capital_authorized: Literal[False] = False

    @model_validator(mode="after")
    def decision_chain_hash_is_exact(self) -> AlpacaCalibrationDeployment:
        expected = hashlib.sha256(
            _canonical_bytes([item.record_hash for item in self.decision_records])
        ).hexdigest()
        if self.decision_chain_hash != expected:
            raise ValueError("calibration decision chain hash is invalid")
        return self


class AlpacaCalibrationDecisionLedgerExport(ContractModel):
    schema_version: Literal["alpaca-calibration-decision-ledger-1.0.0"] = (
        "alpaca-calibration-decision-ledger-1.0.0"
    )
    generated_at: datetime
    deployment_state: Literal["BASELINE", "PAPER_CANDIDATE_ACTIVE"]
    active_version: str = Field(min_length=1, max_length=160)
    active_packet_id: Identifier | None = None
    record_count: int = Field(ge=0)
    decision_records: list[AlpacaCalibrationDecisionRecord] = Field(
        default_factory=list
    )
    record_chain_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    report_scope: Literal["PAPER_CALIBRATION_DECISION_LEDGER"] = (
        "PAPER_CALIBRATION_DECISION_LEDGER"
    )
    paper_only: Literal[True] = True
    automatic_decision_authorized: Literal[False] = False
    broker_mutation: Literal[False] = False
    order_action_authorized: Literal[False] = False
    live_capital_authorized: Literal[False] = False
    export_hash: str = Field(pattern=r"^[a-f0-9]{64}$")

    @field_validator("generated_at")
    @classmethod
    def generated_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("calibration decision ledger time must include a timezone")
        return value

    @model_validator(mode="after")
    def export_hash_is_exact(self) -> AlpacaCalibrationDecisionLedgerExport:
        if self.record_count != len(self.decision_records):
            raise ValueError("calibration decision ledger count is invalid")
        expected_chain_hash = hashlib.sha256(
            _canonical_bytes([item.record_hash for item in self.decision_records])
        ).hexdigest()
        if self.record_chain_hash != expected_chain_hash:
            raise ValueError("calibration decision ledger chain hash is invalid")
        material = self.model_dump(mode="json", exclude={"export_hash"})
        expected = hashlib.sha256(_canonical_bytes(material)).hexdigest()
        if self.export_hash != expected:
            raise ValueError("calibration decision ledger export hash is invalid")
        return self

    @classmethod
    def from_deployment(
        cls,
        deployment: AlpacaCalibrationDeployment,
        *,
        generated_at: datetime,
    ) -> AlpacaCalibrationDecisionLedgerExport:
        material = {
            "schema_version": "alpaca-calibration-decision-ledger-1.0.0",
            "generated_at": generated_at,
            "deployment_state": deployment.state,
            "active_version": deployment.active_version,
            "active_packet_id": deployment.active_packet_id,
            "record_count": len(deployment.decision_records),
            "decision_records": deployment.decision_records,
            "record_chain_hash": deployment.decision_chain_hash,
            "report_scope": "PAPER_CALIBRATION_DECISION_LEDGER",
            "paper_only": True,
            "automatic_decision_authorized": False,
            "broker_mutation": False,
            "order_action_authorized": False,
            "live_capital_authorized": False,
        }
        draft = cls.model_construct(**material, export_hash="0" * 64)
        export_hash = hashlib.sha256(
            _canonical_bytes(draft.model_dump(mode="json", exclude={"export_hash"}))
        ).hexdigest()
        return cls.model_validate({**material, "export_hash": export_hash})


class AlpacaCalibrationDecisionDossier(ContractModel):
    """Packet-bound, human-readable paper calibration audit artifact."""

    schema_version: Literal[
        "alpaca-calibration-decision-dossier-1.0.0"
    ] = "alpaca-calibration-decision-dossier-1.0.0"
    dossier_state: Literal["READY_FOR_HUMAN_REVIEW", "PAPER_CANDIDATE_ACTIVATED"]
    issued_at: datetime
    promotion_packet: AlpacaCalibrationPromotionPacket
    historical_dry_run: AlpacaCalibrationPromotionDryRun
    activation_decision: AlpacaCalibrationDecisionRecord | None = None
    deployment_decision_records: list[AlpacaCalibrationDecisionRecord] = Field(
        default_factory=list
    )
    deployment_record_chain_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    reviewer_identity: str | None = Field(default=None, min_length=3, max_length=120)
    activation_acknowledged_at: datetime | None = None
    activation_checklist_version: str | None = None
    activation_acknowledgements: list[
        CalibrationActivationAcknowledgement
    ] = Field(default_factory=list, max_length=6)
    activation_receipt_hash: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{64}$"
    )
    human_readable_summary: list[str] = Field(min_length=4, max_length=6)
    report_scope: Literal["PAPER_CALIBRATION_DECISION_DOSSIER"] = (
        "PAPER_CALIBRATION_DECISION_DOSSIER"
    )
    paper_only: Literal[True] = True
    automatic_decision_authorized: Literal[False] = False
    broker_mutation: Literal[False] = False
    order_action_authorized: Literal[False] = False
    live_capital_authorized: Literal[False] = False
    dossier_hash: str = Field(pattern=r"^[a-f0-9]{64}$")

    @field_validator("issued_at", "activation_acknowledged_at")
    @classmethod
    def dossier_times_are_aware(
        cls, value: datetime | None
    ) -> datetime | None:
        if value is not None and (
            value.tzinfo is None or value.utcoffset() is None
        ):
            raise ValueError("calibration dossier time must include a timezone")
        return value

    @model_validator(mode="after")
    def dossier_hash_is_exact(self) -> AlpacaCalibrationDecisionDossier:
        packet = self.promotion_packet
        dry_run = self.historical_dry_run
        if (
            dry_run.packet_id != packet.packet_id
            or dry_run.packet_hash != packet.packet_hash
            or dry_run.baseline_version != packet.baseline_version
            or dry_run.candidate_version != packet.candidate_version
        ):
            raise ValueError("calibration dossier packet lineage is invalid")
        expected_chain_hash = hashlib.sha256(
            _canonical_bytes(
                [item.record_hash for item in self.deployment_decision_records]
            )
        ).hexdigest()
        if self.deployment_record_chain_hash != expected_chain_hash:
            raise ValueError("calibration dossier decision chain is invalid")
        activation_values = (
            self.reviewer_identity,
            self.activation_acknowledged_at,
            self.activation_checklist_version,
            self.activation_receipt_hash,
        )
        if self.activation_decision is None:
            if self.dossier_state != "READY_FOR_HUMAN_REVIEW":
                raise ValueError("calibration dossier state is invalid")
            if any(value is not None for value in activation_values) or (
                self.activation_acknowledgements
            ):
                raise ValueError(
                    "review-ready dossier cannot include an activation receipt"
                )
        else:
            decision = self.activation_decision
            if (
                self.dossier_state != "PAPER_CANDIDATE_ACTIVATED"
                or decision.action != "PROMOTE"
                or decision.packet_id != packet.packet_id
                or decision.packet_hash != packet.packet_hash
                or decision.activation_dry_run_hash != dry_run.replay_hash
                or self.reviewer_identity != decision.reviewer_id
                or self.activation_acknowledged_at
                != decision.activation_acknowledged_at
                or self.activation_checklist_version
                != decision.activation_checklist_version
                or self.activation_acknowledgements
                != decision.activation_acknowledgements
                or self.activation_receipt_hash
                != decision.activation_acknowledgement_hash
                or not any(
                    item.record_hash == decision.record_hash
                    for item in self.deployment_decision_records
                )
            ):
                raise ValueError("calibration dossier activation receipt is invalid")
        material = self.model_dump(mode="json", exclude={"dossier_hash"})
        expected = hashlib.sha256(_canonical_bytes(material)).hexdigest()
        if self.dossier_hash != expected:
            raise ValueError("calibration decision dossier hash is invalid")
        return self

    @classmethod
    def from_components(
        cls,
        *,
        packet: AlpacaCalibrationPromotionPacket,
        dry_run: AlpacaCalibrationPromotionDryRun,
        deployment: AlpacaCalibrationDeployment,
    ) -> AlpacaCalibrationDecisionDossier:
        activation = next(
            (
                item
                for item in reversed(deployment.decision_records)
                if item.action == "PROMOTE"
                and item.packet_id == packet.packet_id
                and item.packet_hash == packet.packet_hash
                and item.activation_dry_run_hash == dry_run.replay_hash
            ),
            None,
        )
        state = (
            "PAPER_CANDIDATE_ACTIVATED"
            if activation is not None
            else "READY_FOR_HUMAN_REVIEW"
        )
        summary = [
            (
                f"{packet.candidate_version} proposes "
                f"{len(packet.proposed_candidates)} bounded research-role "
                f"weight changes from {packet.baseline_version}."
            ),
            (
                f"The historical dry run replayed {dry_run.qualified_exit_count} "
                f"exact exits; {dry_run.changed_advisory_count} advisory outcomes "
                "changed while deterministic actions remained unchanged."
            ),
            (
                f"SPY regime coverage includes {len(packet.spy_regimes)} regimes; "
                f"the rollback anchor is {packet.rollback_baseline_version}."
            ),
            (
                f"Reviewer {activation.reviewer_id} activated the paper candidate "
                f"at {activation.recorded_at.isoformat()}."
                if activation is not None
                else "No activation decision has been recorded; named human review "
                "and exact typed confirmation remain required."
            ),
            (
                "This dossier is read only and authorizes no broker mutation, order "
                "action, deterministic-rule change, or live capital."
            ),
        ]
        material = {
            "schema_version": "alpaca-calibration-decision-dossier-1.0.0",
            "dossier_state": state,
            "issued_at": (
                activation.recorded_at
                if activation is not None
                else packet.generated_at
            ),
            "promotion_packet": packet,
            "historical_dry_run": dry_run,
            "activation_decision": activation,
            "deployment_decision_records": deployment.decision_records,
            "deployment_record_chain_hash": deployment.decision_chain_hash,
            "reviewer_identity": (
                activation.reviewer_id if activation is not None else None
            ),
            "activation_acknowledged_at": (
                activation.activation_acknowledged_at
                if activation is not None
                else None
            ),
            "activation_checklist_version": (
                activation.activation_checklist_version
                if activation is not None
                else None
            ),
            "activation_acknowledgements": (
                activation.activation_acknowledgements
                if activation is not None
                else []
            ),
            "activation_receipt_hash": (
                activation.activation_acknowledgement_hash
                if activation is not None
                else None
            ),
            "human_readable_summary": summary,
            "report_scope": "PAPER_CALIBRATION_DECISION_DOSSIER",
            "paper_only": True,
            "automatic_decision_authorized": False,
            "broker_mutation": False,
            "order_action_authorized": False,
            "live_capital_authorized": False,
        }
        draft = cls.model_construct(**material, dossier_hash="0" * 64)
        dossier_hash = hashlib.sha256(
            _canonical_bytes(
                draft.model_dump(mode="json", exclude={"dossier_hash"})
            )
        ).hexdigest()
        return cls.model_validate({**material, "dossier_hash": dossier_hash})


class AlpacaCalibrationDossierVerificationCheck(ContractModel):
    code: Identifier
    passed: bool
    detail: str = Field(min_length=1, max_length=240)


class AlpacaCalibrationDossierVerificationReport(ContractModel):
    """Read-only integrity result for an exported calibration dossier."""

    schema_version: Literal[
        "alpaca-calibration-dossier-verification-1.0.0"
    ] = "alpaca-calibration-dossier-verification-1.0.0"
    valid: bool
    dossier_state: str | None = None
    dossier_hash: str | None = None
    checks: list[AlpacaCalibrationDossierVerificationCheck] = Field(
        min_length=1
    )
    report_scope: Literal["LOCAL_CALIBRATION_DOSSIER_VERIFICATION"] = (
        "LOCAL_CALIBRATION_DOSSIER_VERIFICATION"
    )
    uploaded: Literal[False] = False
    imported: Literal[False] = False
    persisted: Literal[False] = False
    authority_granted: Literal[False] = False


def verify_calibration_decision_dossier(
    payload: object,
) -> AlpacaCalibrationDossierVerificationReport:
    """Validate a dossier without importing, persisting, or granting authority."""

    try:
        dossier = AlpacaCalibrationDecisionDossier.model_validate(payload)
    except (ValidationError, TypeError, ValueError) as exc:
        return AlpacaCalibrationDossierVerificationReport(
            valid=False,
            checks=[
                AlpacaCalibrationDossierVerificationCheck(
                    code="DOSSIER_INTEGRITY",
                    passed=False,
                    detail=f"Integrity validation failed: {str(exc)[:200]}",
                )
            ],
        )
    return AlpacaCalibrationDossierVerificationReport(
        valid=True,
        dossier_state=dossier.dossier_state,
        dossier_hash=dossier.dossier_hash,
        checks=[
            AlpacaCalibrationDossierVerificationCheck(
                code="DOSSIER_INTEGRITY",
                passed=True,
                detail=(
                    "Schema, packet, dry-run, activation receipt, decision chain, "
                    "authority boundaries, and dossier hash are valid."
                ),
            )
        ],
    )


class AlpacaPostPromotionRegimePerformance(ContractModel):
    holding_regime: Literal[
        "BROAD_MARKET_UP", "BROAD_MARKET_DOWN", "BROAD_MARKET_FLAT"
    ]
    exit_count: int = Field(ge=1)
    gross_realized_pnl: Decimal
    average_gross_return_fraction: Decimal
    average_excess_return_fraction: Decimal


class AlpacaCalibrationPostPromotionMonitor(ContractModel):
    schema_version: Literal[
        "alpaca-calibration-post-promotion-monitor-1.0.0"
    ] = "alpaca-calibration-post-promotion-monitor-1.0.0"
    state: Literal["NOT_ACTIVE", "OBSERVING", "REVIEW_READY"] = "NOT_ACTIVE"
    active_version: str = "agent-weights-baseline-v1"
    active_packet_id: Identifier | None = None
    qualified_exit_count: int = Field(default=0, ge=0)
    review_exit_minimum: Literal[10] = 10
    remaining_exit_count: int = Field(default=10, ge=0)
    observed_spy_regime_count: int = Field(default=0, ge=0, le=3)
    review_spy_regime_minimum: Literal[2] = 2
    candidate_alignment_score: Decimal | None = None
    baseline_alignment_score: Decimal | None = None
    alignment_delta: Decimal | None = None
    regime_performance: list[AlpacaPostPromotionRegimePerformance] = Field(
        default_factory=list, max_length=3
    )
    recommendation: Literal["KEEP_OBSERVING", "RETAIN", "ROLLBACK"] = (
        "KEEP_OBSERVING"
    )
    human_decision_required: bool = False
    comparison_basis: Literal["DIRECTIONAL_INFLUENCE_ALIGNMENT"] = (
        "DIRECTIONAL_INFLUENCE_ALIGNMENT"
    )
    automatic_retain_authorized: Literal[False] = False
    automatic_rollback_authorized: Literal[False] = False
    paper_only: Literal[True] = True
    broker_mutation: Literal[False] = False
    order_action_authorized: Literal[False] = False
    live_capital_authorized: Literal[False] = False


class AlpacaUnmatchedExitDiagnostic(ContractModel):
    symbol: str = Field(pattern=r"^[A-Z][A-Z0-9.]{0,9}$")
    exit_order_reference: str
    exit_filled_at: datetime
    reason_code: Literal[
        "ORDER_STILL_OPEN",
        "SYMBOL_STILL_OPEN",
        "EXIT_FILL_PRICE_MISSING",
        "ENTRY_FILL_NOT_FOUND",
        "QUANTITY_MISMATCH",
        "INTERVENING_EXIT",
    ]
    detail: str = Field(min_length=1, max_length=300)
    gross_metrics_qualified: Literal[False] = False
    fee_metrics_qualified: Literal[False] = False
    scorecard_qualified: Literal[False] = False
    paper_only: Literal[True] = True
    live_capital_authorized: Literal[False] = False

    @field_validator("exit_filled_at")
    @classmethod
    def exit_filled_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("unmatched exit time must include a timezone")
        return value


class AlpacaLifecycleCheckpoint(ContractModel):
    checkpoint: Literal[
        "PLAN_LINEAGE",
        "PAPER_ORDER",
        "BROKER_FILL",
        "FIRST_TRADINGAGENTS_REVIEW",
        "BROKER_RECONCILIATION",
    ]
    status: Literal["COMPLETE", "PENDING", "BLOCKED"]
    observed_at: datetime | None = None
    evidence_reference: str | None = Field(default=None, max_length=180)
    detail: str = Field(min_length=1, max_length=500)

    @field_validator("observed_at")
    @classmethod
    def observed_at_is_aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("lifecycle checkpoint time must include a timezone")
        return value


class AlpacaLifecycleAcceptance(ContractModel):
    schema_version: Literal["alpaca-paper-lifecycle-acceptance-1.0.0"] = (
        "alpaca-paper-lifecycle-acceptance-1.0.0"
    )
    acceptance_id: Identifier
    account_reference: str = Field(pattern=r"^••••.{4}$")
    symbol: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9.]{0,9}$")
    binding_id: Identifier | None = None
    status: Literal[
        "WAITING_FOR_QUALIFIED_ORDER",
        "WAITING_FOR_FILL",
        "WAITING_FOR_FIRST_REVIEW",
        "WAITING_FOR_RECONCILIATION",
        "COMPLETE",
        "CLOSED_WITHOUT_FILL",
        "BLOCKED",
    ]
    generated_at: datetime
    broker_snapshot_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    checkpoints: list[AlpacaLifecycleCheckpoint] = Field(min_length=5, max_length=5)
    acceptance_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    paper_only: Literal[True] = True
    human_submission_required: Literal[True] = True
    automatic_order_creation_authorized: Literal[False] = False
    automatic_broker_submission_authorized: Literal[False] = False
    live_capital_authorized: Literal[False] = False

    @field_validator("generated_at")
    @classmethod
    def generated_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("lifecycle acceptance time must include a timezone")
        return value

    @model_validator(mode="after")
    def lifecycle_shape_is_exact(self) -> AlpacaLifecycleAcceptance:
        expected = [
            "PLAN_LINEAGE",
            "PAPER_ORDER",
            "BROKER_FILL",
            "FIRST_TRADINGAGENTS_REVIEW",
            "BROKER_RECONCILIATION",
        ]
        if [item.checkpoint for item in self.checkpoints] != expected:
            raise ValueError("lifecycle acceptance checkpoints differ")
        material = self.model_dump(mode="json", exclude={"acceptance_hash"})
        if hashlib.sha256(_canonical_bytes(material)).hexdigest() != self.acceptance_hash:
            raise ValueError("lifecycle acceptance hash is invalid")
        return self


class AlpacaPositionAlert(ContractModel):
    alert_id: Identifier
    symbol: str = Field(pattern=r"^[A-Z][A-Z0-9.]{0,9}$")
    severity: Literal["INFO", "WARNING", "CRITICAL"]
    category: Literal[
        "POSITION", "RISK", "NEWS", "EVIDENCE", "PLAN", "ANALYTICS"
    ]
    title: str = Field(min_length=1, max_length=160)
    detail: str = Field(min_length=1, max_length=600)
    recommended_action: Literal[
        "NO_ACTION",
        "REVIEW_POSITION",
        "RESTORE_EVIDENCE",
        "LINK_PLAN",
        "REVIEW_ANALYTICS",
    ]
    source_review_id: Identifier | None = None
    detected_at: datetime
    human_confirmation_required: bool
    broker_action_authorized: Literal[False] = False
    live_capital_authorized: Literal[False] = False

    @field_validator("detected_at")
    @classmethod
    def detected_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("alert detected_at must include a timezone")
        return value


class AlpacaPositionIntelligenceSnapshot(ContractModel):
    schema_version: Literal["alpaca-position-intelligence-1.0.0"] = (
        "alpaca-position-intelligence-1.0.0"
    )
    account_reference: str = Field(pattern=r"^••••.{4}$")
    broker_snapshot_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    broker_synced_at: datetime
    positions: list[AlpacaPositionReviewSubject]
    prepared_bindings: int = Field(ge=0)
    review_due_count: int = Field(ge=0)
    reviewed_position_count: int = Field(ge=0)
    completed_trades: list[AlpacaCompletedTradeRecord] = Field(default_factory=list)
    completed_trade_benchmarks: list[AlpacaCompletedTradeBenchmark] = Field(
        default_factory=list
    )
    completed_trade_attributions: list[AlpacaCompletedTradeAttribution] = Field(
        default_factory=list
    )
    completed_trade_quality: list[AlpacaCompletedTradeQuality] = Field(
        default_factory=list
    )
    calibration_governance: AlpacaCalibrationGovernance = Field(
        default_factory=AlpacaCalibrationGovernance
    )
    calibration_promotion_packet: AlpacaCalibrationPromotionPacket | None = None
    calibration_promotion_dry_run: AlpacaCalibrationPromotionDryRun | None = None
    calibration_deployment: AlpacaCalibrationDeployment = Field(
        default_factory=AlpacaCalibrationDeployment
    )
    calibration_post_promotion_monitor: AlpacaCalibrationPostPromotionMonitor = Field(
        default_factory=AlpacaCalibrationPostPromotionMonitor
    )
    unmatched_exit_diagnostics: list[AlpacaUnmatchedExitDiagnostic] = Field(
        default_factory=list
    )
    alerts: list[AlpacaPositionAlert] = Field(default_factory=list)
    action_required_count: int = Field(default=0, ge=0)
    lifecycle_acceptance: AlpacaLifecycleAcceptance
    recorded_lifecycle_transitions: int = Field(default=0, ge=0)
    source_of_truth: Literal["alpaca_paper"] = "alpaca_paper"
    review_engine: Literal["tradingagents_bounded_position_review"] = (
        "tradingagents_bounded_position_review"
    )
    evidence_adapter_state: Literal["CONFIGURED", "NOT_CONFIGURED"] = "NOT_CONFIGURED"
    evidence_status: Literal[
        "AWAITING_POSITION", "VERIFIED", "PARTIAL", "UNAVAILABLE"
    ] = "AWAITING_POSITION"
    news_and_fundamentals_connected: bool = False
    background_monitoring_active: bool = False
    background_poll_seconds: int | None = Field(default=None, ge=30, le=86_400)
    automatic_review_policy: Literal["ONCE_PER_BROKER_SESSION_OR_STATE_CHANGE"] = (
        "ONCE_PER_BROKER_SESSION_OR_STATE_CHANGE"
    )
    broker_mutation: Literal[False] = False
    order_action_authorized: Literal[False] = False
    live_capital_authorized: Literal[False] = False


class AlpacaAnalyticsAuditSummary(ContractModel):
    archived_exit_count: int = Field(ge=0)
    gross_ready_count: int = Field(ge=0)
    net_fee_ready_count: int = Field(ge=0)
    scorecard_ready_count: int = Field(ge=0)
    benchmark_ready_count: int = Field(ge=0)
    unmatched_exit_count: int = Field(ge=0)
    coverage_gap_count: int = Field(ge=0)


class AlpacaAnalyticsAuditExport(ContractModel):
    schema_version: Literal["alpaca-analytics-audit-export-1.0.0"] = (
        "alpaca-analytics-audit-export-1.0.0"
    )
    generated_at: datetime
    account_reference: str = Field(pattern=r"^••••.{4}$")
    broker_snapshot_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    broker_synced_at: datetime
    summary: AlpacaAnalyticsAuditSummary
    completed_trades: list[AlpacaCompletedTradeRecord]
    completed_trade_benchmarks: list[AlpacaCompletedTradeBenchmark]
    completed_trade_attributions: list[AlpacaCompletedTradeAttribution]
    completed_trade_quality: list[AlpacaCompletedTradeQuality]
    calibration_governance: AlpacaCalibrationGovernance
    calibration_promotion_packet: AlpacaCalibrationPromotionPacket | None
    calibration_promotion_dry_run: AlpacaCalibrationPromotionDryRun | None
    calibration_deployment: AlpacaCalibrationDeployment
    calibration_post_promotion_monitor: AlpacaCalibrationPostPromotionMonitor
    unmatched_exit_diagnostics: list[AlpacaUnmatchedExitDiagnostic]
    report_scope: Literal["BROKER_CONFIRMED_CLOSED_TRADE_ANALYTICS"] = (
        "BROKER_CONFIRMED_CLOSED_TRADE_ANALYTICS"
    )
    source_of_truth: Literal["alpaca_paper"] = "alpaca_paper"
    broker_mutation: Literal[False] = False
    order_action_authorized: Literal[False] = False
    live_capital_authorized: Literal[False] = False
    export_hash: str = Field(pattern=r"^[a-f0-9]{64}$")

    @field_validator("generated_at", "broker_synced_at")
    @classmethod
    def timestamps_are_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("analytics audit timestamps must include a timezone")
        return value

    @model_validator(mode="after")
    def export_hash_is_exact(self) -> AlpacaAnalyticsAuditExport:
        material = self.model_dump(mode="json", exclude={"export_hash"})
        expected = hashlib.sha256(_canonical_bytes(material)).hexdigest()
        if self.export_hash != expected:
            raise ValueError("analytics audit export hash is invalid")
        return self

    @classmethod
    def from_snapshot(
        cls,
        snapshot: AlpacaPositionIntelligenceSnapshot,
        *,
        generated_at: datetime,
    ) -> AlpacaAnalyticsAuditExport:
        quality = snapshot.completed_trade_quality
        material = {
            "schema_version": "alpaca-analytics-audit-export-1.0.0",
            "generated_at": generated_at,
            "account_reference": snapshot.account_reference,
            "broker_snapshot_hash": snapshot.broker_snapshot_hash,
            "broker_synced_at": snapshot.broker_synced_at,
            "summary": AlpacaAnalyticsAuditSummary(
                archived_exit_count=len(quality),
                gross_ready_count=sum(item.gross_metrics_qualified for item in quality),
                net_fee_ready_count=sum(item.fee_metrics_qualified for item in quality),
                scorecard_ready_count=sum(item.scorecard_qualified for item in quality),
                benchmark_ready_count=len(snapshot.completed_trade_benchmarks),
                unmatched_exit_count=len(snapshot.unmatched_exit_diagnostics),
                coverage_gap_count=sum(
                    len(item.qualification_issues) for item in quality
                )
                + len(snapshot.unmatched_exit_diagnostics),
            ),
            "completed_trades": snapshot.completed_trades,
            "completed_trade_benchmarks": snapshot.completed_trade_benchmarks,
            "completed_trade_attributions": snapshot.completed_trade_attributions,
            "completed_trade_quality": quality,
            "calibration_governance": snapshot.calibration_governance,
            "calibration_promotion_packet": snapshot.calibration_promotion_packet,
            "calibration_promotion_dry_run": snapshot.calibration_promotion_dry_run,
            "calibration_deployment": snapshot.calibration_deployment,
            "calibration_post_promotion_monitor": (
                snapshot.calibration_post_promotion_monitor
            ),
            "unmatched_exit_diagnostics": snapshot.unmatched_exit_diagnostics,
            "report_scope": "BROKER_CONFIRMED_CLOSED_TRADE_ANALYTICS",
            "source_of_truth": "alpaca_paper",
            "broker_mutation": False,
            "order_action_authorized": False,
            "live_capital_authorized": False,
        }
        draft = cls.model_construct(**material, export_hash="0" * 64)
        export_hash = hashlib.sha256(
            _canonical_bytes(draft.model_dump(mode="json", exclude={"export_hash"}))
        ).hexdigest()
        return cls.model_validate({**material, "export_hash": export_hash})


def alpaca_analytics_audit_csv(report: AlpacaAnalyticsAuditExport) -> bytes:
    """Serialize exact trades and unmatched exits into a stable audit ledger."""

    fields = [
        "record_type",
        "symbol",
        "scenario_id",
        "trade_plan_id",
        "entry_order_reference",
        "exit_order_reference",
        "entry_filled_at",
        "exit_filled_at",
        "quantity",
        "entry_price",
        "exit_price",
        "gross_realized_pnl",
        "net_realized_pnl",
        "benchmark_symbol",
        "benchmark_entry_price",
        "benchmark_exit_price",
        "benchmark_return_fraction",
        "excess_return_fraction",
        "holding_regime",
        "benchmark_methodology",
        "benchmark_source",
        "holding_seconds",
        "exit_reason",
        "deterministic_action",
        "dominant_agent_role",
        "dominant_agent_force",
        "gross_metrics_qualified",
        "fee_metrics_qualified",
        "scorecard_qualified",
        "qualification_issues",
        "diagnostic_detail",
    ]
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    trade_by_exit = {
        item.exit_order_reference: item for item in report.completed_trades
    }
    attribution_by_exit = {
        item.exit_order_reference: item
        for item in report.completed_trade_attributions
    }
    benchmark_by_exit = {
        item.exit_order_reference: item
        for item in report.completed_trade_benchmarks
    }
    for quality in report.completed_trade_quality:
        trade = trade_by_exit[quality.exit_order_reference]
        attribution = attribution_by_exit.get(quality.exit_order_reference)
        benchmark = benchmark_by_exit.get(quality.exit_order_reference)
        leading = attribution.leading_roles[0] if attribution is not None else None
        writer.writerow(
            {
                "record_type": "COMPLETED_TRADE",
                "symbol": trade.symbol,
                "scenario_id": trade.scenario_id or "",
                "trade_plan_id": trade.trade_plan_id or "",
                "entry_order_reference": trade.entry_order_reference,
                "exit_order_reference": trade.exit_order_reference,
                "entry_filled_at": trade.entry_filled_at.isoformat(),
                "exit_filled_at": trade.exit_filled_at.isoformat(),
                "quantity": str(trade.quantity),
                "entry_price": str(trade.entry_price),
                "exit_price": str(trade.exit_price),
                "gross_realized_pnl": str(trade.gross_realized_pnl),
                "net_realized_pnl": (
                    str(trade.net_realized_pnl)
                    if trade.net_realized_pnl is not None
                    else ""
                ),
                "benchmark_symbol": benchmark.benchmark_symbol if benchmark else "",
                "benchmark_entry_price": str(benchmark.entry_price) if benchmark else "",
                "benchmark_exit_price": str(benchmark.exit_price) if benchmark else "",
                "benchmark_return_fraction": (
                    str(benchmark.benchmark_return_fraction) if benchmark else ""
                ),
                "excess_return_fraction": (
                    str(benchmark.excess_return_fraction) if benchmark else ""
                ),
                "holding_regime": benchmark.holding_regime if benchmark else "",
                "benchmark_methodology": benchmark.methodology if benchmark else "",
                "benchmark_source": benchmark.source_name if benchmark else "",
                "holding_seconds": trade.holding_seconds,
                "exit_reason": attribution.primary_alert if attribution else "",
                "deterministic_action": (
                    attribution.deterministic_action if attribution else ""
                ),
                "dominant_agent_role": leading.role if leading else "",
                "dominant_agent_force": leading.argument_effect if leading else "",
                "gross_metrics_qualified": str(
                    quality.gross_metrics_qualified
                ).lower(),
                "fee_metrics_qualified": str(
                    quality.fee_metrics_qualified
                ).lower(),
                "scorecard_qualified": str(
                    quality.scorecard_qualified
                ).lower(),
                "qualification_issues": "|".join(quality.qualification_issues),
                "diagnostic_detail": "",
            }
        )
    for item in report.unmatched_exit_diagnostics:
        writer.writerow(
            {
                "record_type": "UNMATCHED_EXIT",
                "symbol": item.symbol,
                "exit_order_reference": item.exit_order_reference,
                "exit_filled_at": item.exit_filled_at.isoformat(),
                "exit_reason": item.reason_code,
                "gross_metrics_qualified": "false",
                "fee_metrics_qualified": "false",
                "scorecard_qualified": "false",
                "qualification_issues": item.reason_code,
                "diagnostic_detail": item.detail,
            }
        )
    return output.getvalue().encode("utf-8")


class AlpacaPositionIntelligenceState(ContractModel):
    schema_version: Literal["alpaca-position-intelligence-store-1.0.0"] = (
        "alpaca-position-intelligence-store-1.0.0"
    )
    revision: int = Field(default=0, ge=0)
    bindings: list[AlpacaPositionPlanBinding] = Field(default_factory=list)
    reviews: list[AlpacaPositionDailyReview] = Field(default_factory=list)
    completed_trades: list[AlpacaCompletedTradeRecord] = Field(default_factory=list)
    completed_trade_benchmarks: list[AlpacaCompletedTradeBenchmark] = Field(
        default_factory=list
    )
    lifecycle_acceptance_records: list[AlpacaLifecycleAcceptance] = Field(
        default_factory=list
    )
    calibration_decision_records: list[AlpacaCalibrationDecisionRecord] = Field(
        default_factory=list
    )


class PositionResearchRunner(Protocol):
    def review(
        self,
        *,
        position: AlpacaPaperPosition,
        binding: AlpacaPositionPlanBinding | None,
        primary_alert: str,
        evidence: AlpacaPositionEvidenceBundle | None,
    ) -> list[AlpacaPositionRoleReview]: ...


class PositionEvidenceProvider(Protocol):
    def fetch(
        self, *, position: AlpacaPaperPosition, as_of_time: datetime
    ) -> AlpacaPositionEvidenceBundle: ...

    def refresh_market(
        self,
        *,
        position: AlpacaPaperPosition,
        as_of_time: datetime,
        previous: AlpacaPositionEvidenceBundle,
    ) -> AlpacaPositionEvidenceBundle: ...


class CompletedTradeBenchmarkProvider(Protocol):
    def compare(
        self, trade: AlpacaCompletedTradeRecord
    ) -> AlpacaCompletedTradeBenchmark | None: ...


def _bounded_text(value: str, *, limit: int = 1_000) -> str:
    return " ".join(str(value).split())[:limit]


def _content_item(
    *, evidence_type: str, source_name: str, value: str, as_of_time: datetime,
    retrieved_at: datetime, summary: str,
) -> AlpacaPositionEvidenceItem:
    return AlpacaPositionEvidenceItem(
        evidence_type=evidence_type,
        availability="AVAILABLE",
        source_name=source_name,
        as_of_time=as_of_time,
        retrieved_at=retrieved_at,
        summary=_bounded_text(summary),
        content_hash=hashlib.sha256(value.encode("utf-8")).hexdigest(),
    )


def _unavailable_item(
    *, evidence_type: str, source_name: str, as_of_time: datetime,
    retrieved_at: datetime, reason: str,
) -> AlpacaPositionEvidenceItem:
    clean_reason = _bounded_text(reason, limit=500)
    return AlpacaPositionEvidenceItem(
        evidence_type=evidence_type,
        availability="UNAVAILABLE",
        source_name=source_name,
        as_of_time=as_of_time,
        retrieved_at=retrieved_at,
        summary=f"{evidence_type.title()} evidence is unavailable: {clean_reason}",
        unavailable_reason=clean_reason,
    )


class TradingAgentsLiveEvidenceProvider:
    """Fetch bounded live evidence through the framework's configured vendors."""

    def __init__(
        self,
        *,
        news_lookback_days: int = 7,
        now: Callable[[], datetime] | None = None,
        vendor_call: Callable[..., str] | None = None,
        vendor_name: Callable[[str, str], str] | None = None,
    ) -> None:
        if not 1 <= news_lookback_days <= 30:
            raise ValueError("news lookback must be between 1 and 30 days")
        self.news_lookback_days = news_lookback_days
        self.now = now or (lambda: datetime.now(timezone.utc))
        self._vendor_call = vendor_call
        self._vendor_name = vendor_name

    def _call(self, method: str, *args) -> str:
        if self._vendor_call is not None:
            return self._vendor_call(method, *args)
        from tradingagents.dataflows.interface import route_to_vendor

        return route_to_vendor(method, *args)

    def _source(self, category: str, method: str) -> str:
        if self._vendor_name is not None:
            return self._vendor_name(category, method)
        from tradingagents.dataflows.interface import get_vendor

        return get_vendor(category, method)

    @staticmethod
    def _is_unavailable(value: str) -> bool:
        normalized = value.strip().lower()
        return (
            not normalized
            or normalized.startswith("no_data_available:")
            or normalized.startswith("data_unavailable:")
            or normalized.startswith("no news found")
            or "coverage gap" in normalized
            or normalized.startswith("<data unavailable")
        )

    @staticmethod
    def _news_summary(value: str) -> str:
        headlines = [
            line[4:].strip()
            for line in value.splitlines()
            if line.startswith("### ")
        ][:3]
        return (
            "Recent cited headlines: " + " | ".join(headlines)
            if headlines
            else _bounded_text(value, limit=800)
        )

    @staticmethod
    def _fundamental_summary(value: str) -> str:
        preferred = {
            "Market Cap",
            "PE Ratio (TTM)",
            "Forward PE",
            "EPS (TTM)",
            "Revenue (TTM)",
            "Profit Margin",
            "Debt to Equity",
            "Free Cash Flow",
        }
        facts = [
            line.strip()
            for line in value.splitlines()
            if line.partition(":")[0] in preferred
        ]
        return (
            "Current company facts: " + "; ".join(facts)
            if facts
            else _bounded_text(value, limit=800)
        )

    def fetch(
        self, *, position: AlpacaPaperPosition, as_of_time: datetime
    ) -> AlpacaPositionEvidenceBundle:
        retrieved_at = self.now()
        if retrieved_at < as_of_time:
            retrieved_at = as_of_time
        market_value = (
            f"symbol={position.symbol};current_price={position.current_price};"
            f"market_value={position.market_value};unrealized_pnl={position.unrealized_pnl}"
        )
        items = [
            _content_item(
                evidence_type="MARKET",
                source_name="alpaca_paper",
                value=market_value,
                as_of_time=as_of_time,
                retrieved_at=retrieved_at,
                summary=(
                    f"Alpaca Paper mark {position.current_price}; market value "
                    f"{position.market_value}; unrealized paper P&L {position.unrealized_pnl}."
                ),
            )
        ]
        end = as_of_time.date()
        start = end - timedelta(days=self.news_lookback_days)
        requests = [
            (
                "NEWS",
                "news_data",
                "get_news",
                (position.symbol, start.isoformat(), end.isoformat()),
                self._news_summary,
            ),
            (
                "FUNDAMENTALS",
                "fundamental_data",
                "get_fundamentals",
                (position.symbol, end.isoformat()),
                self._fundamental_summary,
            ),
        ]
        for evidence_type, category, method, args, summarize in requests:
            source = self._source(category, method)
            try:
                value = str(self._call(method, *args))
                if self._is_unavailable(value):
                    items.append(
                        _unavailable_item(
                            evidence_type=evidence_type,
                            source_name=source,
                            as_of_time=as_of_time,
                            retrieved_at=retrieved_at,
                            reason=_bounded_text(value, limit=350),
                        )
                    )
                else:
                    items.append(
                        _content_item(
                            evidence_type=evidence_type,
                            source_name=source,
                            value=value,
                            as_of_time=as_of_time,
                            retrieved_at=retrieved_at,
                            summary=summarize(value),
                        )
                    )
            except Exception as exc:
                items.append(
                    _unavailable_item(
                        evidence_type=evidence_type,
                        source_name=source,
                        as_of_time=as_of_time,
                        retrieved_at=retrieved_at,
                        reason=f"configured vendor request failed ({type(exc).__name__})",
                    )
                )
        material = {
            "symbol": position.symbol,
            "collected_at": retrieved_at.isoformat(),
            "items": [item.model_dump(mode="json") for item in items],
        }
        return AlpacaPositionEvidenceBundle(
            symbol=position.symbol,
            collected_at=retrieved_at,
            items=items,
            bundle_hash=hashlib.sha256(_canonical_bytes(material)).hexdigest(),
        )

    def refresh_market(
        self,
        *,
        position: AlpacaPaperPosition,
        as_of_time: datetime,
        previous: AlpacaPositionEvidenceBundle,
    ) -> AlpacaPositionEvidenceBundle:
        """Refresh broker facts while reusing same-session external evidence."""

        retrieved_at = max(self.now(), as_of_time)
        market_value = (
            f"symbol={position.symbol};current_price={position.current_price};"
            f"market_value={position.market_value};unrealized_pnl={position.unrealized_pnl}"
        )
        market = _content_item(
            evidence_type="MARKET",
            source_name="alpaca_paper",
            value=market_value,
            as_of_time=as_of_time,
            retrieved_at=retrieved_at,
            summary=(
                f"Alpaca Paper mark {position.current_price}; market value "
                f"{position.market_value}; unrealized paper P&L {position.unrealized_pnl}."
            ),
        )
        external = [
            item for item in previous.items if item.evidence_type in {"NEWS", "FUNDAMENTALS"}
        ]
        items = [market, *external]
        material = {
            "symbol": position.symbol,
            "collected_at": retrieved_at.isoformat(),
            "items": [item.model_dump(mode="json") for item in items],
        }
        return AlpacaPositionEvidenceBundle(
            symbol=position.symbol,
            collected_at=retrieved_at,
            items=items,
            bundle_hash=hashlib.sha256(_canonical_bytes(material)).hexdigest(),
        )


class TradingAgentsSpyBenchmarkProvider:
    """Build an exact SPY session-open comparison for one completed trade."""

    def __init__(
        self,
        *,
        vendor_call: Callable[..., str] | None = None,
        vendor_name: Callable[[str, str], str] | None = None,
    ) -> None:
        self._vendor_call = vendor_call
        self._vendor_name = vendor_name

    def _call(self, method: str, *args) -> str:
        if self._vendor_call is not None:
            return str(self._vendor_call(method, *args))
        from tradingagents.dataflows.interface import route_to_vendor

        return str(route_to_vendor(method, *args))

    def _source(self, category: str, method: str) -> str:
        if self._vendor_name is not None:
            return self._vendor_name(category, method)
        from tradingagents.dataflows.interface import get_vendor

        return get_vendor(category, method)

    @staticmethod
    def _session_opens(value: str) -> dict[date, Decimal]:
        lines = value.splitlines()
        header_index = next(
            (index for index, line in enumerate(lines) if line.startswith("Date,")),
            None,
        )
        if header_index is None:
            return {}
        observations: dict[date, Decimal] = {}
        for row in csv.DictReader(lines[header_index:]):
            try:
                session = date.fromisoformat(str(row.get("Date", ""))[:10])
                opening_price = Decimal(str(row.get("Open", "")))
            except (ArithmeticError, TypeError, ValueError):
                continue
            if opening_price > 0:
                observations[session] = opening_price
        return observations

    def compare(
        self, trade: AlpacaCompletedTradeRecord
    ) -> AlpacaCompletedTradeBenchmark | None:
        entry_session = trade.entry_filled_at.date()
        exit_session = trade.exit_filled_at.date()
        try:
            raw = self._call(
                "get_stock_data",
                "SPY",
                entry_session.isoformat(),
                exit_session.isoformat(),
            )
            observations = self._session_opens(raw)
            entry_price = observations.get(entry_session)
            exit_price = observations.get(exit_session)
            if entry_price is None or exit_price is None:
                return None
            benchmark_return = (exit_price - entry_price) / entry_price
            regime = (
                "BROAD_MARKET_UP"
                if benchmark_return >= Decimal("0.01")
                else "BROAD_MARKET_DOWN"
                if benchmark_return <= Decimal("-0.01")
                else "BROAD_MARKET_FLAT"
            )
            return AlpacaCompletedTradeBenchmark(
                trade_id=trade.trade_id,
                symbol=trade.symbol,
                exit_order_reference=trade.exit_order_reference,
                entry_session=entry_session,
                exit_session=exit_session,
                entry_price=entry_price,
                exit_price=exit_price,
                benchmark_return_fraction=benchmark_return,
                excess_return_fraction=(
                    trade.gross_return_fraction - benchmark_return
                ),
                holding_regime=regime,
                source_name=_bounded_text(
                    self._source("core_stock_apis", "get_stock_data"), limit=80
                ),
            )
        except Exception:
            return None


class BoundedPositionResearchRunner:
    """A deterministic, broker-cited adapter at the TradingAgents role boundary.

    Price, risk, and portfolio observations are current broker facts.  News and
    fundamentals explicitly remain unavailable until those live adapters are
    connected; no thesis evidence is invented.
    """

    def review(self, *, position, binding, primary_alert, evidence=None):
        price = str(position.current_price)
        risk = (
            "No plan is linked; deterministic risk evaluation is blocked."
            if binding is None
            else f"Plan stop {binding.stop_price} and target {binding.target_price}; current broker mark {price}."
        )
        evidence_by_type = {
            item.evidence_type: item for item in evidence.items
        } if evidence else {}
        news = evidence_by_type.get("NEWS")
        fundamentals = evidence_by_type.get("FUNDAMENTALS")
        news_available = news is not None and news.availability == "AVAILABLE"
        fundamentals_available = (
            fundamentals is not None and fundamentals.availability == "AVAILABLE"
        )
        conclusions = {
            "MARKET_ANALYST": evidence_by_type.get("MARKET").summary if evidence_by_type.get("MARKET") else f"Alpaca Paper reports {position.symbol} at {price}; no independent daily-bar trend is inferred.",
            "FUNDAMENTALS_ANALYST": fundamentals.summary if fundamentals_available else "Current point-in-time fundamental evidence is unavailable.",
            "NEWS_ANALYST": news.summary if news_available else "Current cited news evidence is unavailable; a news conclusion is blocked.",
            "BULL_RESEARCHER": "Current news and fundamental evidence are available for thesis support review." if news_available and fundamentals_available else "A supporting thesis cannot be fully refreshed without complete current cited evidence.",
            "BEAR_RESEARCHER": f"The deterministic risk case remains primary. {risk}",
            "RESEARCH_MANAGER_OR_SYNTHESIS": "Broker, recent news, and company-fundamental evidence are current; deterministic risk rules remain controlling." if news_available and fundamentals_available else "Broker facts are current, while thesis evidence remains incomplete.",
            "TRADER": "No new broker instruction is authorized by this review.",
            "RISK_MANAGER": f"{primary_alert.replace('_', ' ').title()}. {risk}",
            "PORTFOLIO_MANAGER": f"Broker market value is {position.market_value} with unrealized paper P&L {position.unrealized_pnl}.",
        }
        broker_roles = {"MARKET_ANALYST", "BEAR_RESEARCHER", "RISK_MANAGER", "PORTFOLIO_MANAGER"}
        live_roles = set()
        if fundamentals_available:
            live_roles.add("FUNDAMENTALS_ANALYST")
        if news_available:
            live_roles.add("NEWS_ANALYST")
        if news_available and fundamentals_available:
            live_roles.update({"BULL_RESEARCHER", "RESEARCH_MANAGER_OR_SYNTHESIS"})
        market_stance = (
            "CHALLENGE"
            if primary_alert == "STOP_BREACH"
            else "CAUTION"
            if primary_alert in {"TARGET_REACHED", "PLAN_LINK_REQUIRED"}
            else "SUPPORT"
        )
        market_effect = (
            "CHALLENGES"
            if primary_alert == "STOP_BREACH"
            else "CONSTRAINS"
            if primary_alert in {"TARGET_REACHED", "PLAN_LINK_REQUIRED"}
            else "SUPPORTS"
        )
        stances = {
            "MARKET_ANALYST": market_stance,
            "FUNDAMENTALS_ANALYST": "SUPPORT" if fundamentals_available else "NEUTRAL",
            "NEWS_ANALYST": "NEUTRAL" if news_available else "CAUTION",
            "BULL_RESEARCHER": "SUPPORT",
            "BEAR_RESEARCHER": "CHALLENGE",
            "RESEARCH_MANAGER_OR_SYNTHESIS": "NEUTRAL" if news_available and fundamentals_available else "CAUTION",
            "TRADER": "DECISION",
            "RISK_MANAGER": "GUARDRAIL",
            "PORTFOLIO_MANAGER": "CAUTION",
        }
        effects = {
            "MARKET_ANALYST": market_effect,
            "FUNDAMENTALS_ANALYST": "SUPPORTS" if fundamentals_available else "NEUTRAL",
            "NEWS_ANALYST": "NEUTRAL",
            "BULL_RESEARCHER": "SUPPORTS",
            "BEAR_RESEARCHER": "CHALLENGES",
            "RESEARCH_MANAGER_OR_SYNTHESIS": "NEUTRAL",
            "TRADER": "CONSTRAINS",
            "RISK_MANAGER": "CONSTRAINS",
            "PORTFOLIO_MANAGER": "CONSTRAINS",
        }
        weights = {
            "MARKET_ANALYST": 72,
            "FUNDAMENTALS_ANALYST": 72 if fundamentals_available else 20,
            "NEWS_ANALYST": 72 if news_available else 20,
            "BULL_RESEARCHER": 66 if news_available and fundamentals_available else 25,
            "BEAR_RESEARCHER": 72,
            "RESEARCH_MANAGER_OR_SYNTHESIS": 78 if news_available and fundamentals_available else 55,
            "TRADER": 70,
            "RISK_MANAGER": 95,
            "PORTFOLIO_MANAGER": 68,
        }
        cited_types = {
            "MARKET_ANALYST": ["MARKET"],
            "FUNDAMENTALS_ANALYST": ["FUNDAMENTALS"],
            "NEWS_ANALYST": ["NEWS"],
            "BULL_RESEARCHER": ["NEWS", "FUNDAMENTALS"],
            "BEAR_RESEARCHER": ["MARKET"],
            "RESEARCH_MANAGER_OR_SYNTHESIS": ["MARKET", "NEWS", "FUNDAMENTALS"],
            "TRADER": ["MARKET"],
            "RISK_MANAGER": ["MARKET"],
            "PORTFOLIO_MANAGER": ["MARKET"],
        }
        return [
            AlpacaPositionRoleReview(
                role=role,
                conclusion=conclusions[role],
                evidence_state=(
                    "BROKER_CITED"
                    if role in broker_roles
                    else "LIVE_CITED"
                    if role in live_roles
                    else "UNAVAILABLE"
                ),
                stance=stances[role],
                argument_effect=effects[role],
                review_weight=weights[role],
                weight_basis=(
                    "RULE_PRIORITY"
                    if role in {"TRADER", "RISK_MANAGER"}
                    else "PORTFOLIO_CONTEXT"
                    if role == "PORTFOLIO_MANAGER"
                    else "EVIDENCE_COVERAGE"
                ),
                cited_evidence_types=cited_types[role],
            )
            for role in ROLE_ORDER
        ]


class AlpacaPositionIntelligenceStore:
    def __init__(
        self,
        root: Path | str,
        *,
        runner: PositionResearchRunner | None = None,
        evidence_provider: PositionEvidenceProvider | None = None,
        benchmark_provider: CompletedTradeBenchmarkProvider | None = None,
        background_monitoring_active: bool = False,
        background_poll_seconds: int | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.root = Path(root).resolve()
        self.path = self.root / "state.json"
        self.runner = runner or BoundedPositionResearchRunner()
        self.evidence_provider = evidence_provider
        self.benchmark_provider = benchmark_provider
        self.background_monitoring_active = background_monitoring_active
        self.background_poll_seconds = background_poll_seconds
        self.now = now
        self._lock = threading.RLock()
        if self.background_monitoring_active and self.background_poll_seconds is None:
            raise ValueError("active background monitoring requires a poll interval")

    def state(self) -> AlpacaPositionIntelligenceState:
        with self._lock:
            if not self.path.exists():
                return AlpacaPositionIntelligenceState()
            return AlpacaPositionIntelligenceState.model_validate_json(self.path.read_text())

    def review(self, review_id: str) -> AlpacaPositionDailyReview | None:
        """Return one persisted read-only review without projecting broker state."""

        with self._lock:
            return next(
                (item for item in self.state().reviews if item.review_id == review_id),
                None,
            )

    def record_submission(
        self,
        *,
        account_reference: str,
        order_reference: str,
        quantity: Decimal,
        plan: AlpacaPositionPlan,
        created_at: datetime,
    ) -> AlpacaPositionPlanBinding:
        with self._lock:
            return self._record_binding(
                account_reference=account_reference,
                order_reference=order_reference,
                quantity=quantity,
                plan=plan,
                created_at=created_at,
                lineage="CONFIRMED_AEGIS_SUBMISSION",
            )

    def synchronize(
        self,
        broker: AlpacaPaperSnapshot,
        plans: list[AlpacaPositionPlan],
        reconciliation: AlpacaPaperReconciliation | None = None,
    ) -> AlpacaPositionIntelligenceSnapshot:
        with self._lock:
            for order in broker.open_orders:
                plan = self._exact_order_plan(order, plans)
                if plan is not None:
                    self._record_binding(
                        account_reference=broker.account_reference,
                        order_reference=order.order_reference,
                        quantity=order.quantity,
                        plan=plan,
                        created_at=order.submitted_at,
                        lineage="RECOVERED_EXACT_OPEN_ORDER",
                    )
            current_hash = broker_snapshot_hash(broker)
            state = self.state()
            for position in broker.positions:
                binding = self._binding_for(state, broker.account_reference, position.symbol)
                latest = self._latest_review(state, position.symbol)
                review_session = broker.synced_at.date()
                if (
                    latest is not None
                    and latest.broker_snapshot_hash == current_hash
                    and latest.review_session == review_session
                ):
                    continue
                self._append_review(
                    broker=broker,
                    position=position,
                    binding=binding,
                    review_session=review_session,
                )
                state = self.state()
            self._record_completed_trades(broker)
            self._record_completed_trade_benchmarks()
            projected = self.project(broker, reconciliation=reconciliation)
            self._record_lifecycle_transition(projected.lifecycle_acceptance)
            return self.project(broker, reconciliation=reconciliation)

    def project(
        self,
        broker: AlpacaPaperSnapshot,
        reconciliation: AlpacaPaperReconciliation | None = None,
    ) -> AlpacaPositionIntelligenceSnapshot:
        with self._lock:
            state = self.state()
            current_hash = broker_snapshot_hash(broker)
            subjects: list[AlpacaPositionReviewSubject] = []
            for position in broker.positions:
                binding = self._binding_for(state, broker.account_reference, position.symbol)
                recent_reviews = [
                    item for item in state.reviews if item.symbol == position.symbol
                ][-8:]
                latest = recent_reviews[-1] if recent_reviews else None
                due = (
                    latest is None
                    or latest.broker_snapshot_hash != current_hash
                    or latest.review_session != broker.synced_at.date()
                )
                subjects.append(
                    AlpacaPositionReviewSubject(
                        symbol=position.symbol,
                        quantity=position.quantity,
                        current_price=position.current_price,
                        market_value=position.market_value,
                        unrealized_pnl=position.unrealized_pnl,
                        binding_id=binding.binding_id if binding else None,
                        plan_status="LINKED" if binding else "LINK_REQUIRED",
                        review_due=due,
                        latest_review=latest,
                        review_history=[
                            self._history_item(item) for item in recent_reviews
                        ],
                    )
                )
            latest_reviews = [item.latest_review for item in subjects if item.latest_review]
            availability = [
                item.availability
                for review in latest_reviews
                for item in (review.evidence_bundle.items if review.evidence_bundle else [])
                if item.evidence_type in {"NEWS", "FUNDAMENTALS"}
            ]
            if not subjects:
                evidence_status = "AWAITING_POSITION"
            elif availability and all(item == "AVAILABLE" for item in availability) and len(availability) == 2 * len(subjects):
                evidence_status = "VERIFIED"
            elif any(item == "AVAILABLE" for item in availability):
                evidence_status = "PARTIAL"
            else:
                evidence_status = "UNAVAILABLE"
            lifecycle_acceptance = self._lifecycle_acceptance(
                broker=broker,
                state=state,
                reconciliation=reconciliation,
            )
            completed_trade_attributions = self._completed_trade_attributions(state)
            completed_trade_quality = self._completed_trade_quality(
                state.completed_trades, completed_trade_attributions
            )
            calibration_governance = self._calibration_governance(
                state.completed_trades,
                state.completed_trade_benchmarks,
                completed_trade_attributions,
                completed_trade_quality,
            )
            calibration_promotion_packet = self._calibration_promotion_packet(
                calibration_governance,
                state.completed_trades,
                state.completed_trade_benchmarks,
                completed_trade_quality,
            )
            calibration_promotion_dry_run = (
                self._calibration_promotion_dry_run(
                    calibration_promotion_packet,
                    state.completed_trades,
                    completed_trade_attributions,
                    completed_trade_quality,
                )
            )
            calibration_deployment = self._calibration_deployment(
                state.calibration_decision_records
            )
            calibration_post_promotion_monitor = (
                self._calibration_post_promotion_monitor(
                    trades=state.completed_trades,
                    benchmarks=state.completed_trade_benchmarks,
                    attributions=completed_trade_attributions,
                    quality=completed_trade_quality,
                    deployment=calibration_deployment,
                )
            )
            unmatched_exit_diagnostics = self._unmatched_exit_diagnostics(
                broker, state.completed_trades
            )
            alerts = [
                *self._alerts(subjects),
                *self._analytics_quality_alerts(
                    trades=state.completed_trades,
                    attributions=completed_trade_attributions,
                    quality=completed_trade_quality,
                    unmatched=unmatched_exit_diagnostics,
                ),
                *self._calibration_milestone_alerts(
                    governance=calibration_governance,
                    promotion_packet=calibration_promotion_packet,
                    trades=state.completed_trades,
                    quality=completed_trade_quality,
                ),
                *self._calibration_post_promotion_alerts(
                    monitor=calibration_post_promotion_monitor,
                    trades=state.completed_trades,
                ),
            ]
            alert_order = {"CRITICAL": 0, "WARNING": 1, "INFO": 2}
            alerts.sort(
                key=lambda item: (
                    alert_order[item.severity], item.symbol, item.category
                )
            )
            return AlpacaPositionIntelligenceSnapshot(
                account_reference=broker.account_reference,
                broker_snapshot_hash=current_hash,
                broker_synced_at=broker.synced_at,
                positions=subjects,
                prepared_bindings=len(
                    [item for item in state.bindings if item.account_reference == broker.account_reference]
                ),
                review_due_count=sum(item.review_due for item in subjects),
                reviewed_position_count=sum(item.latest_review is not None for item in subjects),
                completed_trades=state.completed_trades,
                completed_trade_benchmarks=state.completed_trade_benchmarks,
                completed_trade_attributions=completed_trade_attributions,
                completed_trade_quality=completed_trade_quality,
                calibration_governance=calibration_governance,
                calibration_promotion_packet=calibration_promotion_packet,
                calibration_promotion_dry_run=calibration_promotion_dry_run,
                calibration_deployment=calibration_deployment,
                calibration_post_promotion_monitor=(
                    calibration_post_promotion_monitor
                ),
                unmatched_exit_diagnostics=unmatched_exit_diagnostics,
                alerts=alerts,
                action_required_count=sum(
                    item.recommended_action != "NO_ACTION" for item in alerts
                ),
                lifecycle_acceptance=lifecycle_acceptance,
                recorded_lifecycle_transitions=len(
                    state.lifecycle_acceptance_records
                ),
                evidence_adapter_state=(
                    "CONFIGURED" if self.evidence_provider is not None else "NOT_CONFIGURED"
                ),
                evidence_status=evidence_status,
                news_and_fundamentals_connected=evidence_status == "VERIFIED",
                background_monitoring_active=self.background_monitoring_active,
                background_poll_seconds=self.background_poll_seconds,
            )

    @staticmethod
    def _completed_trade_attributions(
        state: AlpacaPositionIntelligenceState,
    ) -> list[AlpacaCompletedTradeAttribution]:
        attributions: list[AlpacaCompletedTradeAttribution] = []
        for trade in sorted(
            state.completed_trades, key=lambda item: item.exit_filled_at, reverse=True
        ):
            eligible_reviews = [
                item
                for item in state.reviews
                if item.symbol == trade.symbol
                and item.reviewed_at <= trade.exit_filled_at
            ]
            if not eligible_reviews:
                continue
            review = max(eligible_reviews, key=lambda item: item.reviewed_at)
            comparison = review.comparison
            leading_roles = sorted(
                review.role_reviews,
                key=lambda item: (-item.review_weight, ROLE_ORDER.index(item.role)),
            )[:3]
            attributions.append(
                AlpacaCompletedTradeAttribution(
                    symbol=trade.symbol,
                    exit_order_reference=trade.exit_order_reference,
                    review_id=review.review_id,
                    reviewed_at=review.reviewed_at,
                    primary_alert=review.primary_alert,
                    deterministic_action=review.deterministic_action,
                    support_weight=sum(
                        item.review_weight
                        for item in review.role_reviews
                        if item.argument_effect == "SUPPORTS"
                    ),
                    challenge_weight=sum(
                        item.review_weight
                        for item in review.role_reviews
                        if item.argument_effect == "CHALLENGES"
                    ),
                    constraint_weight=sum(
                        item.review_weight
                        for item in review.role_reviews
                        if item.argument_effect == "CONSTRAINS"
                    ),
                    leading_roles=[
                        AlpacaCompletedTradeRoleAttribution(
                            role=item.role,
                            stance=item.stance,
                            argument_effect=item.argument_effect,
                            review_weight=item.review_weight,
                            weight_basis=item.weight_basis,
                        )
                        for item in leading_roles
                    ],
                    role_attributions=[
                        AlpacaCompletedTradeRoleAttribution(
                            role=item.role,
                            stance=item.stance,
                            argument_effect=item.argument_effect,
                            review_weight=item.review_weight,
                            weight_basis=item.weight_basis,
                        )
                        for item in review.role_reviews
                    ],
                    previous_review_id=(
                        comparison.previous_review_id if comparison is not None else None
                    ),
                    evidence_changes=(
                        comparison.evidence_changes if comparison is not None else []
                    ),
                    moved_role_count=(
                        sum(
                            item.conclusion_changed
                            or item.weight_delta != 0
                            or item.previous_stance != item.current_stance
                            or item.previous_argument_effect != item.current_argument_effect
                            for item in comparison.role_changes
                        )
                        if comparison is not None
                        else 0
                    ),
                    comparison_summary=(
                        comparison.summary if comparison is not None else None
                    ),
                    agent_weight_version=review.agent_weight_version,
                    calibration_packet_id=review.calibration_packet_id,
                )
            )
        return attributions

    @staticmethod
    def _completed_trade_quality(
        trades: list[AlpacaCompletedTradeRecord],
        attributions: list[AlpacaCompletedTradeAttribution],
    ) -> list[AlpacaCompletedTradeQuality]:
        attribution_by_exit = {
            item.exit_order_reference: item for item in attributions
        }
        diagnostics: list[AlpacaCompletedTradeQuality] = []
        for trade in sorted(trades, key=lambda item: item.exit_filled_at, reverse=True):
            attribution = attribution_by_exit.get(trade.exit_order_reference)
            role_coverage = (
                len(attribution.role_attributions) if attribution is not None else 0
            )
            issues: list[str] = []
            if not trade.fees_included:
                issues.append("ENTRY_OR_EXIT_FEES_MISSING")
            if attribution is None:
                issues.append("HISTORICAL_REVIEW_MISSING")
            elif role_coverage != 9:
                issues.append("NINE_ROLE_COVERAGE_INCOMPLETE")
            diagnostics.append(
                AlpacaCompletedTradeQuality(
                    trade_id=trade.trade_id,
                    symbol=trade.symbol,
                    exit_order_reference=trade.exit_order_reference,
                    fee_metrics_qualified=trade.fees_included,
                    scorecard_qualified=attribution is not None and role_coverage == 9,
                    role_coverage_count=role_coverage,
                    qualification_issues=issues,
                )
            )
        return diagnostics

    @staticmethod
    def _calibration_governance(
        trades: list[AlpacaCompletedTradeRecord],
        benchmarks: list[AlpacaCompletedTradeBenchmark],
        attributions: list[AlpacaCompletedTradeAttribution],
        quality: list[AlpacaCompletedTradeQuality],
    ) -> AlpacaCalibrationGovernance:
        trade_by_exit = {item.exit_order_reference: item for item in trades}
        attribution_by_exit = {
            item.exit_order_reference: item for item in attributions
        }
        qualified_exits = [
            item.exit_order_reference
            for item in quality
            if item.scorecard_qualified
            and item.exit_order_reference in trade_by_exit
            and item.exit_order_reference in attribution_by_exit
        ]
        qualified_exit_set = set(qualified_exits)
        qualified_count = len(qualified_exits)
        shadow_ready = qualified_count >= 10
        regimes = {
            item.holding_regime
            for item in benchmarks
            if item.exit_order_reference in qualified_exit_set
        }
        ordered_attributions = sorted(
            (
                attribution_by_exit[reference]
                for reference in qualified_exits
            ),
            key=lambda item: item.reviewed_at,
            reverse=True,
        )
        baseline = ordered_attributions[0] if ordered_attributions else None
        candidates: list[AlpacaAgentWeightCandidate] = []
        for baseline_role in baseline.role_attributions if baseline else []:
            directional: list[tuple[AlpacaCompletedTradeRecord, AlpacaCompletedTradeRoleAttribution]] = []
            for reference in qualified_exits:
                role = next(
                    (
                        item
                        for item in attribution_by_exit[reference].role_attributions
                        if item.role == baseline_role.role
                    ),
                    None,
                )
                if role is not None and role.argument_effect in {
                    "SUPPORTS",
                    "CHALLENGES",
                }:
                    directional.append((trade_by_exit[reference], role))
            correct = sum(
                (
                    role.argument_effect == "SUPPORTS"
                    and trade.gross_realized_pnl > 0
                )
                or (
                    role.argument_effect == "CHALLENGES"
                    and trade.gross_realized_pnl < 0
                )
                for trade, role in directional
            )
            protected = baseline_role.role in {
                "TRADER",
                "RISK_MANAGER",
                "PORTFOLIO_MANAGER",
            } or baseline_role.argument_effect == "CONSTRAINS"
            eligible = shadow_ready and not protected and len(directional) >= 10
            if eligible:
                accuracy = Decimal(correct) / Decimal(len(directional))
                proposed_delta = int(
                    ((accuracy - Decimal("0.5")) * Decimal("10")).quantize(
                        Decimal("1"), rounding=ROUND_HALF_UP
                    )
                )
                delta = max(-5, min(5, proposed_delta))
            else:
                delta = 0
            candidate_weight = max(
                0, min(100, baseline_role.review_weight + delta)
            )
            candidates.append(
                AlpacaAgentWeightCandidate(
                    role=baseline_role.role,
                    baseline_weight=baseline_role.review_weight,
                    candidate_weight=candidate_weight,
                    weight_delta=delta,
                    directional_observations=len(directional),
                    protected_role=protected,
                    state=(
                        "PROTECTED"
                        if protected
                        else "PROPOSED"
                        if eligible
                        else "SAMPLE_GATE"
                    ),
                )
            )
        affected = [item for item in candidates if item.weight_delta != 0]
        affected_ready = [
            item for item in affected if item.directional_observations >= 10
        ]
        promotion_ready = (
            qualified_count >= 30
            and len(regimes) >= 2
            and bool(affected)
            and len(affected_ready) == len(affected)
        )
        latest_reference = (
            max(
                (trade_by_exit[reference] for reference in qualified_exits),
                key=lambda item: item.exit_filled_at,
            ).exit_order_reference
            if qualified_exits
            else "no-exit"
        )
        return AlpacaCalibrationGovernance(
            shadow_version=f"shadow-candidate-v1:{latest_reference}",
            promotion_version=(
                f"agent-weights-candidate-{qualified_count:03d}"
                if promotion_ready
                else None
            ),
            qualified_exit_count=qualified_count,
            observed_spy_regime_count=len(regimes),
            affected_agent_count=len(affected),
            affected_agent_ready_count=len(affected_ready),
            shadow_ready=shadow_ready,
            promotion_review_ready=promotion_ready,
            candidates=candidates,
        )

    @staticmethod
    def _calibration_promotion_packet(
        governance: AlpacaCalibrationGovernance,
        trades: list[AlpacaCompletedTradeRecord],
        benchmarks: list[AlpacaCompletedTradeBenchmark],
        quality: list[AlpacaCompletedTradeQuality],
    ) -> AlpacaCalibrationPromotionPacket | None:
        if not governance.promotion_review_ready or governance.promotion_version is None:
            return None
        qualified_references = {
            item.exit_order_reference for item in quality if item.scorecard_qualified
        }
        qualified_trades = sorted(
            (
                item
                for item in trades
                if item.exit_order_reference in qualified_references
            ),
            key=lambda item: (item.exit_filled_at, item.exit_order_reference),
        )
        regimes = sorted(
            {
                item.holding_regime
                for item in benchmarks
                if item.exit_order_reference in qualified_references
            }
        )
        proposed_candidates = [
            item for item in governance.candidates if item.weight_delta != 0
        ]
        if (
            len(qualified_trades) < governance.promotion_exit_minimum
            or len(regimes) < governance.promotion_spy_regime_minimum
            or not proposed_candidates
        ):
            return None
        material = {
            "schema_version": "alpaca-calibration-promotion-packet-1.0.0",
            "packet_id": f"calibration-packet:{governance.promotion_version}",
            "generated_at": qualified_trades[-1].exit_filled_at,
            "baseline_version": governance.baseline_version,
            "shadow_version": governance.shadow_version,
            "candidate_version": governance.promotion_version,
            "qualified_exit_count": len(qualified_trades),
            "spy_regimes": regimes,
            "source_exit_references": [
                item.exit_order_reference for item in qualified_trades
            ],
            "proposed_candidates": proposed_candidates,
            "maximum_weight_delta": governance.maximum_weight_delta,
            "per_agent_directional_minimum": (
                governance.per_agent_directional_minimum
            ),
            "human_approval_required": True,
            "typed_confirmation_required": True,
            "rollback_baseline_version": governance.baseline_version,
            "automatic_promotion_authorized": False,
            "deterministic_controls_reweighted": False,
            "broker_mutation": False,
            "live_capital_authorized": False,
        }
        draft = AlpacaCalibrationPromotionPacket.model_construct(
            **material, packet_hash="0" * 64
        )
        packet_hash = hashlib.sha256(
            _canonical_bytes(
                draft.model_dump(mode="json", exclude={"packet_hash"})
            )
        ).hexdigest()
        return AlpacaCalibrationPromotionPacket.model_validate(
            {**material, "packet_hash": packet_hash}
        )

    @staticmethod
    def _calibration_promotion_dry_run(
        packet: AlpacaCalibrationPromotionPacket | None,
        trades: list[AlpacaCompletedTradeRecord],
        attributions: list[AlpacaCompletedTradeAttribution],
        quality: list[AlpacaCompletedTradeQuality],
    ) -> AlpacaCalibrationPromotionDryRun | None:
        if packet is None:
            return None
        trade_by_exit = {item.exit_order_reference: item for item in trades}
        attribution_by_exit = {
            item.exit_order_reference: item for item in attributions
        }
        qualified_references = {
            item.exit_order_reference
            for item in quality
            if item.scorecard_qualified
        }
        source_references = packet.source_exit_references
        if any(
            reference not in qualified_references
            or reference not in trade_by_exit
            or reference not in attribution_by_exit
            for reference in source_references
        ):
            return None
        candidate_by_role = {
            item.role: item for item in packet.proposed_candidates
        }

        def advisory(support: int, challenge: int) -> str:
            if support > challenge:
                return "SUPPORT_LEADS"
            if challenge > support:
                return "CHALLENGE_LEADS"
            return "BALANCED"

        def disagreement(support: int, challenge: int) -> Decimal:
            total = support + challenge
            if total == 0:
                return Decimal("0")
            return (
                Decimal("1")
                - (Decimal(abs(support - challenge)) / Decimal(total))
            ).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

        entries: list[AlpacaCalibrationDryRunEntry] = []
        for reference in source_references:
            attribution = attribution_by_exit[reference]
            baseline_support = 0
            baseline_challenge = 0
            candidate_support = 0
            candidate_challenge = 0
            drivers: list[AlpacaCalibrationDryRunDriver] = []
            for role in attribution.role_attributions:
                candidate = candidate_by_role.get(role.role)
                candidate_weight = (
                    candidate.candidate_weight
                    if candidate is not None
                    else role.review_weight
                )
                if role.argument_effect == "SUPPORTS":
                    baseline_support += role.review_weight
                    candidate_support += candidate_weight
                elif role.argument_effect == "CHALLENGES":
                    baseline_challenge += role.review_weight
                    candidate_challenge += candidate_weight
                if candidate is not None:
                    signed_delta = (
                        candidate.weight_delta
                        if role.argument_effect == "SUPPORTS"
                        else -candidate.weight_delta
                        if role.argument_effect == "CHALLENGES"
                        else 0
                    )
                    drivers.append(
                        AlpacaCalibrationDryRunDriver(
                            role=role.role,
                            argument_effect=role.argument_effect,
                            baseline_weight=role.review_weight,
                            candidate_weight=candidate_weight,
                            weight_delta=candidate.weight_delta,
                            signed_influence_delta=signed_delta,
                        )
                    )
            if not drivers:
                return None
            drivers.sort(
                key=lambda item: (-abs(item.signed_influence_delta), item.role)
            )
            baseline_advisory = advisory(
                baseline_support, baseline_challenge
            )
            candidate_advisory = advisory(
                candidate_support, candidate_challenge
            )
            baseline_disagreement = disagreement(
                baseline_support, baseline_challenge
            )
            candidate_disagreement = disagreement(
                candidate_support, candidate_challenge
            )
            entries.append(
                AlpacaCalibrationDryRunEntry(
                    symbol=trade_by_exit[reference].symbol,
                    exit_order_reference=reference,
                    review_id=attribution.review_id,
                    reviewed_at=attribution.reviewed_at,
                    deterministic_action=attribution.deterministic_action,
                    baseline_support_weight=baseline_support,
                    baseline_challenge_weight=baseline_challenge,
                    candidate_support_weight=candidate_support,
                    candidate_challenge_weight=candidate_challenge,
                    baseline_advisory=baseline_advisory,
                    candidate_advisory=candidate_advisory,
                    advisory_changed=(
                        baseline_advisory != candidate_advisory
                    ),
                    baseline_disagreement_score=baseline_disagreement,
                    candidate_disagreement_score=candidate_disagreement,
                    disagreement_delta=(
                        candidate_disagreement - baseline_disagreement
                    ),
                    agent_drivers=drivers,
                )
            )
        increased = sum(item.disagreement_delta > 0 for item in entries)
        decreased = sum(item.disagreement_delta < 0 for item in entries)
        changed = sum(item.advisory_changed for item in entries)
        material = {
            "schema_version": "alpaca-calibration-promotion-dry-run-1.0.0",
            "packet_id": packet.packet_id,
            "packet_hash": packet.packet_hash,
            "generated_at": packet.generated_at,
            "baseline_version": packet.baseline_version,
            "candidate_version": packet.candidate_version,
            "qualified_exit_count": len(entries),
            "changed_advisory_count": changed,
            "unchanged_advisory_count": len(entries) - changed,
            "disagreement_increased_count": increased,
            "disagreement_decreased_count": decreased,
            "disagreement_unchanged_count": len(entries) - increased - decreased,
            "entries": entries,
            "methodology": (
                "REWEIGHT_RECORDED_DIRECTIONAL_ARGUMENTS_WITHOUT_HINDSIGHT"
            ),
            "historical_decisions_rewritten": False,
            "deterministic_controls_reweighted": False,
            "broker_mutation": False,
            "live_capital_authorized": False,
        }
        draft = AlpacaCalibrationPromotionDryRun.model_construct(
            **material, replay_hash="0" * 64
        )
        replay_hash = hashlib.sha256(
            _canonical_bytes(
                draft.model_dump(mode="json", exclude={"replay_hash"})
            )
        ).hexdigest()
        return AlpacaCalibrationPromotionDryRun.model_validate(
            {**material, "replay_hash": replay_hash}
        )

    @staticmethod
    def calibration_activation_phrase(
        packet: AlpacaCalibrationPromotionPacket,
    ) -> str:
        return f"ACTIVATE PAPER {packet.packet_id}"

    @staticmethod
    def calibration_rollback_phrase(packet_id: str) -> str:
        return f"ROLLBACK PAPER {packet_id}"

    @staticmethod
    def calibration_retain_phrase(packet_id: str) -> str:
        return f"RETAIN PAPER {packet_id}"

    @staticmethod
    def _calibration_deployment(
        records: list[AlpacaCalibrationDecisionRecord],
    ) -> AlpacaCalibrationDeployment:
        baseline = "agent-weights-baseline-v1"
        active_version = baseline
        active_packet_id: str | None = None
        active_candidates: list[AlpacaAgentWeightCandidate] = []
        retention_acknowledged = False
        for record in records:
            if record.from_version != active_version:
                raise ValueError("calibration decision chain is invalid")
            if record.action == "PROMOTE":
                if active_version != baseline or record.to_version == baseline:
                    raise ValueError("calibration promotion chain is invalid")
                active_version = record.to_version
                active_packet_id = record.packet_id
                active_candidates = record.proposed_candidates
                retention_acknowledged = False
            elif record.action == "RETAIN":
                if active_version == baseline or record.to_version != active_version:
                    raise ValueError("calibration retain chain is invalid")
                if record.packet_id != active_packet_id:
                    raise ValueError("calibration retain packet differs")
                if retention_acknowledged:
                    raise ValueError("calibration retain decision is duplicated")
                retention_acknowledged = True
            else:
                if active_version == baseline or record.to_version != baseline:
                    raise ValueError("calibration rollback chain is invalid")
                if record.packet_id != active_packet_id:
                    raise ValueError("calibration rollback packet differs")
                active_version = baseline
                active_packet_id = None
                active_candidates = []
                retention_acknowledged = False
        promoted = active_version != baseline
        return AlpacaCalibrationDeployment(
            state="PAPER_CANDIDATE_ACTIVE" if promoted else "BASELINE",
            active_version=active_version,
            active_packet_id=active_packet_id,
            effective_candidates=active_candidates,
            decision_records=records,
            decision_chain_hash=hashlib.sha256(
                _canonical_bytes([item.record_hash for item in records])
            ).hexdigest(),
            rollback_available=promoted,
            retention_acknowledged=retention_acknowledged,
        )

    def _calibration_decision_time(self) -> datetime:
        value = self.now() if self.now is not None else datetime.now(timezone.utc)
        if value.tzinfo is None or value.utcoffset() is None:
            raise AlpacaCalibrationDecisionError("decision_time_timezone_required")
        return value

    @staticmethod
    def _calibration_reviewer(value: str) -> str:
        reviewer = " ".join(value.split())
        if len(reviewer) < 3 or len(reviewer) > 120:
            raise AlpacaCalibrationDecisionError("named_reviewer_required")
        return reviewer

    @staticmethod
    def _calibration_decision_record(
        *,
        action: Literal["PROMOTE", "RETAIN", "ROLLBACK"],
        recorded_at: datetime,
        reviewer_id: str,
        packet_id: str,
        packet_hash: str,
        proposed_candidates: list[AlpacaAgentWeightCandidate],
        from_version: str,
        to_version: str,
        confirmation_phrase: str,
        monitor: AlpacaCalibrationPostPromotionMonitor | None = None,
        activation_checklist_version: str | None = None,
        activation_acknowledgements: tuple[str, ...] = (),
        activation_dry_run_hash: str | None = None,
    ) -> AlpacaCalibrationDecisionRecord:
        confirmation_hash = hashlib.sha256(
            confirmation_phrase.encode("utf-8")
        ).hexdigest()
        identity = (
            f"{action}:{packet_id}:{packet_hash}:"
            f"{reviewer_id}:{recorded_at.isoformat()}:{from_version}:{to_version}"
        )
        acknowledgement_hash: str | None = None
        if action == "PROMOTE":
            acknowledgement_hash = hashlib.sha256(
                _canonical_bytes(
                    {
                        "version": activation_checklist_version,
                        "acknowledged_at": recorded_at.isoformat(),
                        "packet_id": packet_id,
                        "packet_hash": packet_hash,
                        "acknowledgements": list(activation_acknowledgements),
                        "dry_run_hash": activation_dry_run_hash,
                    }
                )
            ).hexdigest()
        material = {
            "schema_version": "alpaca-calibration-decision-1.2.0",
            "record_id": (
                "calibration-decision:"
                + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
            ),
            "action": action,
            "recorded_at": recorded_at,
            "reviewer_id": reviewer_id,
            "reviewer_count_required": 1,
            "future_live_capital_reviewer_minimum": 2,
            "packet_id": packet_id,
            "packet_hash": packet_hash,
            "from_version": from_version,
            "to_version": to_version,
            "proposed_candidates": proposed_candidates,
            "confirmation_phrase_hash": confirmation_hash,
            "activation_checklist_version": (
                activation_checklist_version if action == "PROMOTE" else None
            ),
            "activation_acknowledged_at": (
                recorded_at if action == "PROMOTE" else None
            ),
            "activation_acknowledgements": (
                list(activation_acknowledgements) if action == "PROMOTE" else []
            ),
            "activation_acknowledgement_hash": acknowledgement_hash,
            "activation_dry_run_hash": (
                activation_dry_run_hash if action == "PROMOTE" else None
            ),
            "post_promotion_recommendation": (
                monitor.recommendation if monitor is not None else None
            ),
            "post_promotion_qualified_exit_count": (
                monitor.qualified_exit_count if monitor is not None else None
            ),
            "post_promotion_spy_regime_count": (
                monitor.observed_spy_regime_count if monitor is not None else None
            ),
            "candidate_alignment_score": (
                monitor.candidate_alignment_score if monitor is not None else None
            ),
            "baseline_alignment_score": (
                monitor.baseline_alignment_score if monitor is not None else None
            ),
            "alignment_delta": (
                monitor.alignment_delta if monitor is not None else None
            ),
            "rollback_baseline_version": "agent-weights-baseline-v1",
            "paper_only": True,
            "automatic_promotion_authorized": False,
            "deterministic_controls_reweighted": False,
            "broker_mutation": False,
            "order_action_authorized": False,
            "live_capital_authorized": False,
        }
        draft = AlpacaCalibrationDecisionRecord.model_construct(
            **material, record_hash="0" * 64
        )
        record_hash = hashlib.sha256(
            _canonical_bytes(draft.model_dump(mode="json", exclude={"record_hash"}))
        ).hexdigest()
        return AlpacaCalibrationDecisionRecord.model_validate(
            {**material, "record_hash": record_hash}
        )

    def activate_calibration_candidate(
        self,
        *,
        packet: AlpacaCalibrationPromotionPacket,
        dry_run: AlpacaCalibrationPromotionDryRun,
        reviewer_id: str,
        confirmation_phrase: str,
        activation_checklist_version: str,
        activation_acknowledgements: tuple[str, ...],
        acknowledged_packet_hash: str,
        acknowledged_dry_run_hash: str,
    ) -> AlpacaCalibrationDeployment:
        with self._lock:
            state = self.state()
            deployment = self._calibration_deployment(
                state.calibration_decision_records
            )
            if deployment.state != "BASELINE":
                raise AlpacaCalibrationDecisionError("candidate_already_active")
            if confirmation_phrase != self.calibration_activation_phrase(packet):
                raise AlpacaCalibrationDecisionError("confirmation_phrase_mismatch")
            if (
                activation_checklist_version
                != CALIBRATION_ACTIVATION_CHECKLIST_VERSION
            ):
                raise AlpacaCalibrationDecisionError(
                    "activation_checklist_version_mismatch"
                )
            if activation_acknowledgements != (
                CALIBRATION_ACTIVATION_ACKNOWLEDGEMENTS
            ):
                raise AlpacaCalibrationDecisionError(
                    "activation_acknowledgements_incomplete"
                )
            if acknowledged_packet_hash != packet.packet_hash:
                raise AlpacaCalibrationDecisionError(
                    "activation_packet_hash_mismatch"
                )
            if (
                dry_run.packet_id != packet.packet_id
                or dry_run.packet_hash != packet.packet_hash
                or dry_run.baseline_version != packet.baseline_version
                or dry_run.candidate_version != packet.candidate_version
            ):
                raise AlpacaCalibrationDecisionError(
                    "activation_dry_run_lineage_mismatch"
                )
            if acknowledged_dry_run_hash != dry_run.replay_hash:
                raise AlpacaCalibrationDecisionError(
                    "activation_dry_run_hash_mismatch"
                )
            reviewer = self._calibration_reviewer(reviewer_id)
            recorded_at = self._calibration_decision_time()
            record = self._calibration_decision_record(
                action="PROMOTE",
                recorded_at=recorded_at,
                reviewer_id=reviewer,
                packet_id=packet.packet_id,
                packet_hash=packet.packet_hash,
                proposed_candidates=packet.proposed_candidates,
                from_version=deployment.active_version,
                to_version=packet.candidate_version,
                confirmation_phrase=confirmation_phrase,
                activation_checklist_version=activation_checklist_version,
                activation_acknowledgements=activation_acknowledgements,
                activation_dry_run_hash=dry_run.replay_hash,
            )
            updated = [*state.calibration_decision_records, record]
            self._write(
                state.model_copy(
                    update={
                        "revision": state.revision + 1,
                        "calibration_decision_records": updated,
                    }
                )
            )
            return self._calibration_deployment(updated)

    def retain_calibration_candidate(
        self,
        *,
        reviewer_id: str,
        confirmation_phrase: str,
    ) -> AlpacaCalibrationDeployment:
        with self._lock:
            state = self.state()
            deployment = self._calibration_deployment(
                state.calibration_decision_records
            )
            if (
                deployment.state != "PAPER_CANDIDATE_ACTIVE"
                or deployment.active_packet_id is None
            ):
                raise AlpacaCalibrationDecisionError("no_matching_candidate_active")
            if deployment.retention_acknowledged:
                raise AlpacaCalibrationDecisionError("retain_already_recorded")
            active_packet_id = deployment.active_packet_id
            if confirmation_phrase != self.calibration_retain_phrase(
                active_packet_id
            ):
                raise AlpacaCalibrationDecisionError("confirmation_phrase_mismatch")
            attributions = self._completed_trade_attributions(state)
            quality = self._completed_trade_quality(
                state.completed_trades, attributions
            )
            monitor = self._calibration_post_promotion_monitor(
                trades=state.completed_trades,
                benchmarks=state.completed_trade_benchmarks,
                attributions=attributions,
                quality=quality,
                deployment=deployment,
            )
            if monitor.state != "REVIEW_READY":
                raise AlpacaCalibrationDecisionError(
                    "post_promotion_review_not_ready"
                )
            reviewer = self._calibration_reviewer(reviewer_id)
            source_record = next(
                item
                for item in reversed(state.calibration_decision_records)
                if item.action == "PROMOTE" and item.packet_id == active_packet_id
            )
            record = self._calibration_decision_record(
                action="RETAIN",
                recorded_at=self._calibration_decision_time(),
                reviewer_id=reviewer,
                packet_id=source_record.packet_id,
                packet_hash=source_record.packet_hash,
                proposed_candidates=source_record.proposed_candidates,
                from_version=deployment.active_version,
                to_version=deployment.active_version,
                confirmation_phrase=confirmation_phrase,
                monitor=monitor,
            )
            updated = [*state.calibration_decision_records, record]
            self._write(
                state.model_copy(
                    update={
                        "revision": state.revision + 1,
                        "calibration_decision_records": updated,
                    }
                )
            )
            return self._calibration_deployment(updated)

    def rollback_calibration_candidate(
        self,
        *,
        reviewer_id: str,
        confirmation_phrase: str,
    ) -> AlpacaCalibrationDeployment:
        with self._lock:
            state = self.state()
            deployment = self._calibration_deployment(
                state.calibration_decision_records
            )
            if (
                deployment.state != "PAPER_CANDIDATE_ACTIVE"
                or deployment.active_packet_id is None
            ):
                raise AlpacaCalibrationDecisionError("no_matching_candidate_active")
            active_packet_id = deployment.active_packet_id
            if confirmation_phrase != self.calibration_rollback_phrase(active_packet_id):
                raise AlpacaCalibrationDecisionError("confirmation_phrase_mismatch")
            reviewer = self._calibration_reviewer(reviewer_id)
            source_record = next(
                item
                for item in reversed(state.calibration_decision_records)
                if item.action == "PROMOTE" and item.packet_id == active_packet_id
            )
            record = self._calibration_decision_record(
                action="ROLLBACK",
                recorded_at=self._calibration_decision_time(),
                reviewer_id=reviewer,
                packet_id=source_record.packet_id,
                packet_hash=source_record.packet_hash,
                proposed_candidates=source_record.proposed_candidates,
                from_version=deployment.active_version,
                to_version=source_record.rollback_baseline_version,
                confirmation_phrase=confirmation_phrase,
            )
            updated = [*state.calibration_decision_records, record]
            self._write(
                state.model_copy(
                    update={
                        "revision": state.revision + 1,
                        "calibration_decision_records": updated,
                    }
                )
            )
            return self._calibration_deployment(updated)

    @staticmethod
    def _unmatched_exit_diagnostics(
        broker: AlpacaPaperSnapshot,
        completed_trades: list[AlpacaCompletedTradeRecord],
    ) -> list[AlpacaUnmatchedExitDiagnostic]:
        matched_references = {
            item.exit_order_reference for item in completed_trades
        }
        open_references = {item.order_reference for item in broker.open_orders}
        open_symbols = {item.symbol for item in broker.positions}
        filled_orders = [
            item
            for item in broker.recent_orders
            if item.status.lower() == "filled"
            and item.filled_quantity >= item.quantity
        ]
        diagnostics: list[AlpacaUnmatchedExitDiagnostic] = []
        exits = sorted(
            (
                item
                for item in filled_orders
                if item.side.lower() == "sell"
                and item.order_reference not in matched_references
            ),
            key=lambda item: item.filled_at or item.submitted_at,
            reverse=True,
        )
        for exit_order in exits:
            exit_time = exit_order.filled_at or exit_order.submitted_at
            same_symbol_buys = [
                item
                for item in filled_orders
                if item.symbol == exit_order.symbol
                and item.side.lower() == "buy"
                and (item.filled_at or item.submitted_at) <= exit_time
            ]
            same_quantity_buys = [
                item
                for item in same_symbol_buys
                if item.filled_quantity == exit_order.filled_quantity
                and item.filled_average_price is not None
                and item.filled_average_price > 0
            ]
            if exit_order.order_reference in open_references:
                reason = "ORDER_STILL_OPEN"
                detail = "The filled sell remains in the broker open-order set."
            elif exit_order.symbol in open_symbols:
                reason = "SYMBOL_STILL_OPEN"
                detail = "The broker still reports an open position for this symbol."
            elif exit_order.filled_average_price is None or exit_order.filled_average_price <= 0:
                reason = "EXIT_FILL_PRICE_MISSING"
                detail = "The exit has no positive broker-confirmed average fill price."
            elif not same_symbol_buys:
                reason = "ENTRY_FILL_NOT_FOUND"
                detail = "No earlier filled buy is available in the broker history window."
            elif not same_quantity_buys:
                reason = "QUANTITY_MISMATCH"
                detail = "Earlier filled buys do not match the completed sell quantity."
            else:
                candidate = max(
                    same_quantity_buys,
                    key=lambda item: item.filled_at or item.submitted_at,
                )
                intervening_exit = any(
                    item.symbol == exit_order.symbol
                    and item.side.lower() == "sell"
                    and item.order_reference != exit_order.order_reference
                    and (candidate.filled_at or candidate.submitted_at)
                    < (item.filled_at or item.submitted_at)
                    < exit_time
                    for item in filled_orders
                )
                reason = "INTERVENING_EXIT" if intervening_exit else "ENTRY_FILL_NOT_FOUND"
                detail = (
                    "Another filled sell interrupts the candidate entry-to-exit pair."
                    if intervening_exit
                    else "No unambiguous entry-to-exit pair could be established."
                )
            diagnostics.append(
                AlpacaUnmatchedExitDiagnostic(
                    symbol=exit_order.symbol,
                    exit_order_reference=exit_order.order_reference,
                    exit_filled_at=exit_time,
                    reason_code=reason,
                    detail=detail,
                )
            )
        return diagnostics

    @staticmethod
    def _analytics_quality_alerts(
        *,
        trades: list[AlpacaCompletedTradeRecord],
        attributions: list[AlpacaCompletedTradeAttribution],
        quality: list[AlpacaCompletedTradeQuality],
        unmatched: list[AlpacaUnmatchedExitDiagnostic],
    ) -> list[AlpacaPositionAlert]:
        trade_by_exit = {item.exit_order_reference: item for item in trades}
        attribution_by_exit = {
            item.exit_order_reference: item for item in attributions
        }
        issue_copy = {
            "ENTRY_OR_EXIT_FEES_MISSING": (
                "Explicit entry or exit fees are missing; net metrics remain unavailable."
            ),
            "HISTORICAL_REVIEW_MISSING": (
                "No persisted TradingAgents review exists at or before the broker exit."
            ),
            "NINE_ROLE_COVERAGE_INCOMPLETE": (
                "The historical review does not contain all nine role outputs."
            ),
        }
        alerts: list[AlpacaPositionAlert] = []
        for item in quality:
            if not item.qualification_issues:
                continue
            trade = trade_by_exit[item.exit_order_reference]
            attribution = attribution_by_exit.get(item.exit_order_reference)
            alerts.append(
                AlpacaPositionAlert(
                    alert_id=f"alert:{trade.trade_id}:analytics-quality",
                    symbol=item.symbol,
                    severity="WARNING",
                    category="ANALYTICS",
                    title=f"{item.symbol} analytics coverage gap",
                    detail=" ".join(
                        issue_copy[issue] for issue in item.qualification_issues
                    ),
                    recommended_action="REVIEW_ANALYTICS",
                    source_review_id=(
                        attribution.review_id if attribution is not None else None
                    ),
                    detected_at=trade.exit_filled_at,
                    human_confirmation_required=False,
                )
            )
        for item in unmatched:
            alerts.append(
                AlpacaPositionAlert(
                    alert_id=(
                        "alert:analytics-unmatched:"
                        + hashlib.sha256(
                            item.exit_order_reference.encode("utf-8")
                        ).hexdigest()[:24]
                    ),
                    symbol=item.symbol,
                    severity="CRITICAL",
                    category="ANALYTICS",
                    title=f"{item.symbol} broker exit is unmatched",
                    detail=item.detail,
                    recommended_action="REVIEW_ANALYTICS",
                    detected_at=item.exit_filled_at,
                    human_confirmation_required=False,
                )
            )
        return alerts

    @staticmethod
    def _calibration_milestone_alerts(
        *,
        governance: AlpacaCalibrationGovernance,
        promotion_packet: AlpacaCalibrationPromotionPacket | None,
        trades: list[AlpacaCompletedTradeRecord],
        quality: list[AlpacaCompletedTradeQuality],
    ) -> list[AlpacaPositionAlert]:
        qualified_references = {
            item.exit_order_reference for item in quality if item.scorecard_qualified
        }
        qualified_trades = sorted(
            (
                item
                for item in trades
                if item.exit_order_reference in qualified_references
            ),
            key=lambda item: (item.exit_filled_at, item.exit_order_reference),
        )
        alerts: list[AlpacaPositionAlert] = []
        if governance.shadow_ready and len(qualified_trades) >= 10:
            threshold_trade = qualified_trades[9]
            alerts.append(
                AlpacaPositionAlert(
                    alert_id="alert:calibration:shadow-gate-v1",
                    symbol=threshold_trade.symbol,
                    severity="INFO",
                    category="ANALYTICS",
                    title="Shadow calibration gate reached",
                    detail=(
                        "Ten qualified exits are available. A bounded shadow "
                        "candidate may now be inspected; production weights remain "
                        "frozen and no broker authority is granted."
                    ),
                    recommended_action="REVIEW_ANALYTICS",
                    detected_at=threshold_trade.exit_filled_at,
                    human_confirmation_required=False,
                )
            )
        if promotion_packet is not None and len(qualified_trades) >= 30:
            threshold_trade = qualified_trades[29]
            alerts.append(
                AlpacaPositionAlert(
                    alert_id="alert:calibration:promotion-packet-v1",
                    symbol=threshold_trade.symbol,
                    severity="WARNING",
                    category="ANALYTICS",
                    title="Calibration promotion packet ready",
                    detail=(
                        "The 30-exit, SPY-regime, and affected-agent gates passed. "
                        "A hashed read-only packet is available for human review; "
                        "promotion still requires a separate typed confirmation."
                    ),
                    recommended_action="REVIEW_ANALYTICS",
                    detected_at=threshold_trade.exit_filled_at,
                    human_confirmation_required=True,
                )
            )
        return alerts

    @staticmethod
    def _calibration_post_promotion_monitor(
        *,
        trades: list[AlpacaCompletedTradeRecord],
        benchmarks: list[AlpacaCompletedTradeBenchmark],
        attributions: list[AlpacaCompletedTradeAttribution],
        quality: list[AlpacaCompletedTradeQuality],
        deployment: AlpacaCalibrationDeployment,
    ) -> AlpacaCalibrationPostPromotionMonitor:
        if (
            deployment.state != "PAPER_CANDIDATE_ACTIVE"
            or deployment.active_packet_id is None
        ):
            return AlpacaCalibrationPostPromotionMonitor(
                active_version=deployment.active_version,
                active_packet_id=deployment.active_packet_id,
            )
        trade_by_exit = {item.exit_order_reference: item for item in trades}
        benchmark_by_exit = {
            item.exit_order_reference: item for item in benchmarks
        }
        attribution_by_exit = {
            item.exit_order_reference: item for item in attributions
        }
        qualified_references = {
            item.exit_order_reference
            for item in quality
            if item.scorecard_qualified
        }
        eligible_references = sorted(
            (
                reference
                for reference in qualified_references
                if reference in trade_by_exit
                and reference in benchmark_by_exit
                and reference in attribution_by_exit
                and attribution_by_exit[reference].agent_weight_version
                == deployment.active_version
                and attribution_by_exit[reference].calibration_packet_id
                == deployment.active_packet_id
            ),
            key=lambda reference: (
                trade_by_exit[reference].exit_filled_at,
                reference,
            ),
        )[:10]
        baseline_weight_by_role = {
            item.role: item.baseline_weight
            for item in deployment.effective_candidates
        }
        candidate_signed = 0
        candidate_total = 0
        baseline_signed = 0
        baseline_total = 0
        for reference in eligible_references:
            trade = trade_by_exit[reference]
            for role in attribution_by_exit[reference].role_attributions:
                if role.argument_effect not in {"SUPPORTS", "CHALLENGES"}:
                    continue
                aligned = (
                    role.argument_effect == "SUPPORTS"
                    and trade.gross_realized_pnl > 0
                ) or (
                    role.argument_effect == "CHALLENGES"
                    and trade.gross_realized_pnl < 0
                )
                direction = 1 if aligned else -1
                baseline_weight = baseline_weight_by_role.get(
                    role.role, role.review_weight
                )
                candidate_signed += direction * role.review_weight
                candidate_total += role.review_weight
                baseline_signed += direction * baseline_weight
                baseline_total += baseline_weight
        candidate_score = (
            (Decimal(candidate_signed) / Decimal(candidate_total)).quantize(
                Decimal("0.0001")
            )
            if candidate_total
            else None
        )
        baseline_score = (
            (Decimal(baseline_signed) / Decimal(baseline_total)).quantize(
                Decimal("0.0001")
            )
            if baseline_total
            else None
        )
        alignment_delta = (
            (candidate_score - baseline_score).quantize(Decimal("0.0001"))
            if candidate_score is not None and baseline_score is not None
            else None
        )
        regime_performance: list[AlpacaPostPromotionRegimePerformance] = []
        for regime in (
            "BROAD_MARKET_UP",
            "BROAD_MARKET_FLAT",
            "BROAD_MARKET_DOWN",
        ):
            references = [
                reference
                for reference in eligible_references
                if benchmark_by_exit[reference].holding_regime == regime
            ]
            if not references:
                continue
            count = Decimal(len(references))
            regime_performance.append(
                AlpacaPostPromotionRegimePerformance(
                    holding_regime=regime,
                    exit_count=len(references),
                    gross_realized_pnl=sum(
                        (trade_by_exit[item].gross_realized_pnl for item in references),
                        Decimal("0"),
                    ),
                    average_gross_return_fraction=(
                        sum(
                            (
                                trade_by_exit[item].gross_return_fraction
                                for item in references
                            ),
                            Decimal("0"),
                        )
                        / count
                    ),
                    average_excess_return_fraction=(
                        sum(
                            (
                                benchmark_by_exit[item].excess_return_fraction
                                for item in references
                            ),
                            Decimal("0"),
                        )
                        / count
                    ),
                )
            )
        exit_count = len(eligible_references)
        review_ready = exit_count >= 10 and len(regime_performance) >= 2
        recommendation = "KEEP_OBSERVING"
        if review_ready:
            recommendation = (
                "RETAIN"
                if alignment_delta is not None and alignment_delta >= 0
                else "ROLLBACK"
            )
        return AlpacaCalibrationPostPromotionMonitor(
            state="REVIEW_READY" if review_ready else "OBSERVING",
            active_version=deployment.active_version,
            active_packet_id=deployment.active_packet_id,
            qualified_exit_count=exit_count,
            remaining_exit_count=max(0, 10 - exit_count),
            observed_spy_regime_count=len(regime_performance),
            candidate_alignment_score=candidate_score,
            baseline_alignment_score=baseline_score,
            alignment_delta=alignment_delta,
            regime_performance=regime_performance,
            recommendation=recommendation,
            human_decision_required=review_ready,
        )

    @staticmethod
    def _calibration_post_promotion_alerts(
        *,
        monitor: AlpacaCalibrationPostPromotionMonitor,
        trades: list[AlpacaCompletedTradeRecord],
    ) -> list[AlpacaPositionAlert]:
        if monitor.state != "REVIEW_READY" or not trades:
            return []
        latest = max(trades, key=lambda item: item.exit_filled_at)
        return [
            AlpacaPositionAlert(
                alert_id="alert:calibration:post-promotion-review-v1",
                symbol=latest.symbol,
                severity=(
                    "WARNING" if monitor.recommendation == "ROLLBACK" else "INFO"
                ),
                category="ANALYTICS",
                title="Post-promotion paper review ready",
                detail=(
                    "Ten candidate-weight exits across at least two SPY regimes "
                    f"are complete. The advisory result is {monitor.recommendation}; "
                    "a human must retain or roll back the paper candidate."
                ),
                recommended_action="REVIEW_ANALYTICS",
                detected_at=latest.exit_filled_at,
                human_confirmation_required=True,
            )
        ]

    @staticmethod
    def _matched_completed_trades(
        broker: AlpacaPaperSnapshot,
    ) -> list[AlpacaCompletedTradeRecord]:
        open_references = {item.order_reference for item in broker.open_orders}
        open_symbols = {item.symbol for item in broker.positions}
        filled_orders = [
            item
            for item in broker.recent_orders
            if item.status.lower() == "filled"
            and item.filled_quantity >= item.quantity
        ]
        exits = sorted(
            (
                item
                for item in filled_orders
                if item.side.lower() == "sell"
                and item.order_reference not in open_references
                and item.symbol not in open_symbols
                and item.filled_average_price is not None
                and item.filled_average_price > 0
            ),
            key=lambda item: item.filled_at or item.submitted_at,
        )
        records: list[AlpacaCompletedTradeRecord] = []
        for exit_order in exits:
            exit_time = exit_order.filled_at or exit_order.submitted_at
            candidates = sorted(
                (
                    item
                    for item in filled_orders
                    if item.symbol == exit_order.symbol
                    and item.side.lower() == "buy"
                    and item.filled_quantity == exit_order.filled_quantity
                    and item.filled_average_price is not None
                    and item.filled_average_price > 0
                    and (item.filled_at or item.submitted_at) <= exit_time
                ),
                key=lambda item: item.filled_at or item.submitted_at,
                reverse=True,
            )
            entry_order = next(
                (
                    candidate
                    for candidate in candidates
                    if not any(
                        other.symbol == exit_order.symbol
                        and other.side.lower() == "sell"
                        and other.order_reference != exit_order.order_reference
                        and (candidate.filled_at or candidate.submitted_at)
                        < (other.filled_at or other.submitted_at)
                        < exit_time
                        for other in filled_orders
                    )
                ),
                None,
            )
            if entry_order is None:
                continue
            entry_time = entry_order.filled_at or entry_order.submitted_at
            quantity = exit_order.filled_quantity
            entry_price = entry_order.filled_average_price
            exit_price = exit_order.filled_average_price
            fees_included = (
                entry_order.fees is not None and exit_order.fees is not None
            )
            total_fees = (
                entry_order.fees + exit_order.fees if fees_included else None
            )
            gross_realized_pnl = (exit_price - entry_price) * quantity
            net_realized_pnl = (
                gross_realized_pnl - total_fees if fees_included else None
            )
            material = (
                f"{broker.account_reference}:{entry_order.order_reference}:"
                f"{exit_order.order_reference}"
            )
            records.append(
                AlpacaCompletedTradeRecord(
                    trade_id=f"broker-trade:{hashlib.sha256(material.encode()).hexdigest()[:24]}",
                    symbol=exit_order.symbol,
                    quantity=quantity,
                    entry_order_reference=entry_order.order_reference,
                    exit_order_reference=exit_order.order_reference,
                    entry_price=entry_price,
                    exit_price=exit_price,
                    entry_filled_at=entry_time,
                    exit_filled_at=exit_time,
                    gross_realized_pnl=gross_realized_pnl,
                    gross_return_fraction=(exit_price - entry_price) / entry_price,
                    entry_fees=entry_order.fees if fees_included else None,
                    exit_fees=exit_order.fees if fees_included else None,
                    total_fees=total_fees,
                    net_realized_pnl=net_realized_pnl,
                    net_return_fraction=(
                        net_realized_pnl / (entry_price * quantity)
                        if fees_included
                        else None
                    ),
                    holding_seconds=max(
                        0, int((exit_time - entry_time).total_seconds())
                    ),
                    fees_included=fees_included,
                    fee_source=(
                        "broker_supplied_order_fields" if fees_included else None
                    ),
                )
            )
        return records

    def _record_completed_trades(self, broker: AlpacaPaperSnapshot) -> None:
        state = self.state()
        known = {item.exit_order_reference for item in state.completed_trades}
        additions = [
            item
            for item in self._matched_completed_trades(broker)
            if item.exit_order_reference not in known
        ]
        if not additions:
            return
        enriched: list[AlpacaCompletedTradeRecord] = []
        for item in additions:
            matching_bindings = [
                binding
                for binding in state.bindings
                if binding.account_reference == broker.account_reference
                and binding.order_reference == item.entry_order_reference
                and binding.symbol == item.symbol
            ]
            binding = (
                max(matching_bindings, key=lambda candidate: candidate.created_at)
                if matching_bindings
                else None
            )
            enriched.append(
                item
                if binding is None
                else item.model_copy(
                    update={
                        "scenario_id": binding.scenario_id,
                        "trade_plan_id": binding.trade_plan_id,
                    }
                )
            )
        self._write(
            state.model_copy(
                update={
                    "revision": state.revision + 1,
                    "completed_trades": [*state.completed_trades, *enriched],
                }
            )
        )

    def _record_completed_trade_benchmarks(self) -> None:
        if self.benchmark_provider is None:
            return
        state = self.state()
        known = {
            item.exit_order_reference for item in state.completed_trade_benchmarks
        }
        additions = [
            comparison
            for trade in state.completed_trades
            if trade.exit_order_reference not in known
            for comparison in [self.benchmark_provider.compare(trade)]
            if comparison is not None
        ]
        if not additions:
            return
        self._write(
            state.model_copy(
                update={
                    "revision": state.revision + 1,
                    "completed_trade_benchmarks": [
                        *state.completed_trade_benchmarks,
                        *additions,
                    ],
                }
            )
        )

    def _lifecycle_acceptance(
        self,
        *,
        broker: AlpacaPaperSnapshot,
        state: AlpacaPositionIntelligenceState,
        reconciliation: AlpacaPaperReconciliation | None,
    ) -> AlpacaLifecycleAcceptance:
        bindings = [
            item
            for item in state.bindings
            if item.account_reference == broker.account_reference
        ]
        binding = max(bindings, key=lambda item: item.created_at) if bindings else None
        position = next(
            (
                item
                for item in broker.positions
                if binding is not None and item.symbol == binding.symbol
            ),
            None,
        )
        open_order = next(
            (
                item
                for item in broker.open_orders
                if binding is not None
                and item.order_reference == binding.order_reference
                and item.symbol == binding.symbol
            ),
            None,
        )
        review = next(
            (
                item
                for item in reversed(state.reviews)
                if binding is not None
                and item.symbol == binding.symbol
                and item.binding_id == binding.binding_id
            ),
            None,
        )
        review_matches_fill = bool(
            position is not None
            and review is not None
            and review.quantity == position.quantity
            and review.broker_snapshot_hash == broker_snapshot_hash(broker)
        )
        reconciliation_matches = bool(
            review_matches_fill
            and reconciliation is not None
            and reconciliation.status == "MATCHED"
            and reconciliation.broker_snapshot_hash == broker_snapshot_hash(broker)
        )
        if binding is None:
            status = "WAITING_FOR_QUALIFIED_ORDER"
        elif position is None and open_order is not None:
            status = "WAITING_FOR_FILL"
        elif position is None:
            status = "CLOSED_WITHOUT_FILL"
        elif review is None or not review_matches_fill:
            status = "WAITING_FOR_FIRST_REVIEW"
        elif review.primary_alert == "PLAN_LINK_REQUIRED":
            status = "BLOCKED"
        elif not reconciliation_matches:
            status = "WAITING_FOR_RECONCILIATION"
        else:
            status = "COMPLETE"

        blocked_fill = binding is not None and position is None and open_order is None
        checkpoints = [
            AlpacaLifecycleCheckpoint(
                checkpoint="PLAN_LINEAGE",
                status="COMPLETE" if binding else "PENDING",
                observed_at=binding.created_at if binding else None,
                evidence_reference=binding.binding_id if binding else None,
                detail=(
                    "Exact approved-plan lineage is bound to the masked paper order."
                    if binding
                    else "Waiting for a human-approved, risk-cleared paper order."
                ),
            ),
            AlpacaLifecycleCheckpoint(
                checkpoint="PAPER_ORDER",
                status="COMPLETE" if binding else "PENDING",
                observed_at=binding.created_at if binding else None,
                evidence_reference=binding.order_reference if binding else None,
                detail=(
                    "Aegis recorded the exact masked paper-order instruction."
                    if binding
                    else "No qualified paper order has been submitted."
                ),
            ),
            AlpacaLifecycleCheckpoint(
                checkpoint="BROKER_FILL",
                status="COMPLETE" if position else "BLOCKED" if blocked_fill else "PENDING",
                observed_at=broker.synced_at if position else None,
                evidence_reference=(
                    f"broker-position:{position.symbol}:{position.quantity}"
                    if position
                    else None
                ),
                detail=(
                    f"Alpaca confirms {position.quantity} {position.symbol} shares."
                    if position
                    else "The paper order closed without a broker position."
                    if blocked_fill
                    else "Waiting for Alpaca to confirm a fill."
                ),
            ),
            AlpacaLifecycleCheckpoint(
                checkpoint="FIRST_TRADINGAGENTS_REVIEW",
                status="COMPLETE" if review_matches_fill else "PENDING",
                observed_at=review.reviewed_at if review_matches_fill and review else None,
                evidence_reference=review.review_id if review_matches_fill and review else None,
                detail=(
                    "The first broker-matched nine-role TradingAgents review is recorded."
                    if review_matches_fill
                    else "The first position review starts after a confirmed fill."
                ),
            ),
            AlpacaLifecycleCheckpoint(
                checkpoint="BROKER_RECONCILIATION",
                status="COMPLETE" if reconciliation_matches else "PENDING",
                observed_at=(
                    reconciliation.checked_at if reconciliation_matches and reconciliation else None
                ),
                evidence_reference=(
                    reconciliation.broker_snapshot_hash
                    if reconciliation_matches and reconciliation
                    else None
                ),
                detail=(
                    "The reviewed position matches the accepted Alpaca Paper mirror."
                    if reconciliation_matches
                    else "Final acceptance waits for the reviewed broker state to reconcile."
                ),
            ),
        ]
        material = {
            "schema_version": "alpaca-paper-lifecycle-acceptance-1.0.0",
            "acceptance_id": (
                f"lifecycle-acceptance:{binding.binding_id}"
                if binding
                else f"lifecycle-acceptance:pending:{broker.account_reference[-4:]}"
            ),
            "account_reference": broker.account_reference,
            "symbol": binding.symbol if binding else None,
            "binding_id": binding.binding_id if binding else None,
            "status": status,
            "generated_at": broker.synced_at.isoformat().replace("+00:00", "Z"),
            "broker_snapshot_hash": broker_snapshot_hash(broker),
            "checkpoints": [item.model_dump(mode="json") for item in checkpoints],
            "paper_only": True,
            "human_submission_required": True,
            "automatic_order_creation_authorized": False,
            "automatic_broker_submission_authorized": False,
            "live_capital_authorized": False,
        }
        return AlpacaLifecycleAcceptance(
            **material,
            acceptance_hash=hashlib.sha256(_canonical_bytes(material)).hexdigest(),
        )

    def _record_lifecycle_transition(
        self, acceptance: AlpacaLifecycleAcceptance
    ) -> None:
        state = self.state()
        latest = (
            next(
                (
                    item
                    for item in reversed(state.lifecycle_acceptance_records)
                    if item.acceptance_id == acceptance.acceptance_id
                ),
                None,
            )
        )
        if latest is not None and latest.status == acceptance.status:
            return
        self._write(
            state.model_copy(
                update={
                    "revision": state.revision + 1,
                    "lifecycle_acceptance_records": [
                        *state.lifecycle_acceptance_records,
                        acceptance,
                    ],
                }
            )
        )

    @staticmethod
    def _alerts(subjects: list[AlpacaPositionReviewSubject]) -> list[AlpacaPositionAlert]:
        alerts: list[AlpacaPositionAlert] = []
        for subject in subjects:
            review = subject.latest_review
            if review is None:
                continue
            base = {
                "symbol": subject.symbol,
                "source_review_id": review.review_id,
                "detected_at": review.reviewed_at,
            }
            if review.primary_alert in {"STOP_BREACH", "TARGET_REACHED"}:
                level = "protective stop" if review.primary_alert == "STOP_BREACH" else "planned target"
                alerts.append(
                    AlpacaPositionAlert(
                        alert_id=f"alert:{review.review_id}:risk",
                        severity="CRITICAL",
                        category="RISK",
                        title=f"{subject.symbol} reached its {level}",
                        detail=(
                            f"Broker mark {subject.current_price}; stop {review.stop_price}; "
                            f"target {review.target_price}. Review is required before any paper action."
                        ),
                        recommended_action="REVIEW_POSITION",
                        human_confirmation_required=True,
                        **base,
                    )
                )
            elif review.primary_alert == "PLAN_LINK_REQUIRED":
                alerts.append(
                    AlpacaPositionAlert(
                        alert_id=f"alert:{review.review_id}:plan",
                        severity="CRITICAL",
                        category="PLAN",
                        title=f"{subject.symbol} has no verified Aegis plan",
                        detail="Risk and thesis monitoring remain blocked until exact plan lineage is restored.",
                        recommended_action="LINK_PLAN",
                        human_confirmation_required=True,
                        **base,
                    )
                )
            evidence = review.evidence_bundle
            evidence_items = {
                item.evidence_type: item for item in evidence.items
            } if evidence else {}
            missing = [
                label.title()
                for label in ("NEWS", "FUNDAMENTALS")
                if evidence_items.get(label) is None
                or evidence_items[label].availability == "UNAVAILABLE"
            ]
            if missing:
                alerts.append(
                    AlpacaPositionAlert(
                        alert_id=f"alert:{review.review_id}:evidence",
                        severity="WARNING",
                        category="EVIDENCE",
                        title=f"{subject.symbol} evidence is incomplete",
                        detail=f"Unavailable: {', '.join(missing)}. No missing conclusion was inferred.",
                        recommended_action="RESTORE_EVIDENCE",
                        human_confirmation_required=False,
                        **base,
                    )
                )
            elif evidence_items:
                alerts.append(
                    AlpacaPositionAlert(
                        alert_id=f"alert:{review.review_id}:news",
                        severity="INFO",
                        category="NEWS",
                        title=f"{subject.symbol} news and fundamentals refreshed",
                        detail="Current evidence was cited in the latest TradingAgents review; no broker action was authorized.",
                        recommended_action="NO_ACTION",
                        human_confirmation_required=False,
                        **base,
                    )
                )
            if not any(item.symbol == subject.symbol for item in alerts):
                alerts.append(
                    AlpacaPositionAlert(
                        alert_id=f"alert:{review.review_id}:position",
                        severity="INFO",
                        category="POSITION",
                        title=f"{subject.symbol} review is current",
                        detail=f"Broker mark {subject.current_price} remains inside the linked plan.",
                        recommended_action="NO_ACTION",
                        human_confirmation_required=False,
                        **base,
                    )
                )
        order = {"CRITICAL": 0, "WARNING": 1, "INFO": 2}
        return sorted(alerts, key=lambda item: (order[item.severity], item.symbol, item.category))

    def _append_review(self, *, broker, position, binding, review_session) -> None:
        state = self.state()
        current_hash = broker_snapshot_hash(broker)
        prior = [item for item in state.reviews if item.symbol == position.symbol]
        if binding is None:
            primary, monitoring, action = "PLAN_LINK_REQUIRED", "BLOCKED", "BLOCKED"
        elif position.current_price <= binding.stop_price:
            primary, monitoring, action = "STOP_BREACH", "EXIT_REVIEW", "EXIT_REVIEW_REQUIRED"
        elif position.current_price >= binding.target_price:
            primary, monitoring, action = "TARGET_REACHED", "EXIT_REVIEW", "EXIT_REVIEW_REQUIRED"
        else:
            primary, monitoring, action = "PRICE_INSIDE_PLAN", "WATCH", "NO_EXIT"
        reviewed_at = self.now() if self.now else broker.synced_at
        latest_prior = prior[-1] if prior else None
        if self.evidence_provider is None:
            evidence = None
        elif (
            latest_prior is not None
            and latest_prior.review_session == review_session
            and latest_prior.evidence_bundle is not None
        ):
            evidence = self.evidence_provider.refresh_market(
                position=position,
                as_of_time=broker.synced_at,
                previous=latest_prior.evidence_bundle,
            )
        else:
            evidence = self.evidence_provider.fetch(
                position=position, as_of_time=broker.synced_at
            )
        evidence_available = [
            item.availability
            for item in (evidence.items if evidence else [])
            if item.evidence_type in {"NEWS", "FUNDAMENTALS"}
        ]
        if binding is None:
            research_state = "PLAN_LINK_REQUIRED"
        elif evidence_available and all(item == "AVAILABLE" for item in evidence_available):
            research_state = "EVIDENCE_CONNECTED"
        elif any(item == "AVAILABLE" for item in evidence_available):
            research_state = "EVIDENCE_PARTIAL"
        else:
            research_state = "BROKER_ONLY"
        role_reviews = self.runner.review(
            position=position,
            binding=binding,
            primary_alert=primary,
            evidence=evidence,
        )
        deployment = self._calibration_deployment(
            state.calibration_decision_records
        )
        effective_weights = {
            item.role: item.candidate_weight
            for item in deployment.effective_candidates
        }
        if effective_weights:
            role_reviews = [
                item.model_copy(
                    update={"review_weight": effective_weights.get(item.role, item.review_weight)}
                )
                for item in role_reviews
            ]
        comparison = self._compare_reviews(
            previous=latest_prior,
            evidence=evidence,
            role_reviews=role_reviews,
            primary_alert=primary,
            deterministic_action=action,
        )
        review = AlpacaPositionDailyReview(
            review_id=f"broker-review:{position.symbol}:{review_session:%Y%m%d}:{current_hash[:12]}",
            account_reference=broker.account_reference,
            broker_snapshot_hash=current_hash,
            binding_id=binding.binding_id if binding else None,
            symbol=position.symbol,
            review_session=review_session,
            reviewed_at=reviewed_at,
            sessions_reviewed=len({item.review_session for item in prior}) + 1,
            quantity=position.quantity,
            average_entry_price=position.average_entry_price,
            current_price=position.current_price,
            market_value=position.market_value,
            unrealized_pnl=position.unrealized_pnl,
            stop_price=binding.stop_price if binding else None,
            target_price=binding.target_price if binding else None,
            research_state=research_state,
            evidence_bundle=evidence,
            monitoring_state=monitoring,
            primary_alert=primary,
            deterministic_action=action,
            next_review_due=_next_weekday(review_session),
            role_reviews=role_reviews,
            comparison=comparison,
            agent_weight_version=deployment.active_version,
            calibration_packet_id=deployment.active_packet_id,
        )
        self._write(
            state.model_copy(
                update={"revision": state.revision + 1, "reviews": [*state.reviews, review]}
            )
        )

    @staticmethod
    def _compare_reviews(
        *,
        previous: AlpacaPositionDailyReview | None,
        evidence: AlpacaPositionEvidenceBundle | None,
        role_reviews: list[AlpacaPositionRoleReview],
        primary_alert: str,
        deterministic_action: str,
    ) -> AlpacaPositionReviewComparison | None:
        if previous is None:
            return None

        previous_evidence = {
            item.evidence_type: item
            for item in (
                previous.evidence_bundle.items if previous.evidence_bundle else []
            )
        }
        current_evidence = {
            item.evidence_type: item for item in (evidence.items if evidence else [])
        }
        evidence_changes: list[AlpacaPositionEvidenceChange] = []
        for evidence_type in ("MARKET", "NEWS", "FUNDAMENTALS"):
            prior_item = previous_evidence.get(evidence_type)
            current_item = current_evidence.get(evidence_type)
            prior_availability = prior_item.availability if prior_item else None
            current_availability = (
                current_item.availability if current_item else "UNAVAILABLE"
            )
            summary_changed = (prior_item.summary if prior_item else None) != (
                current_item.summary if current_item else None
            )
            if prior_item is None and current_item is None:
                change_state = "UNCHANGED"
            elif prior_item is None:
                change_state = "NEW"
            elif prior_item.availability != current_availability:
                change_state = (
                    "BECAME_AVAILABLE"
                    if current_availability == "AVAILABLE"
                    else "BECAME_UNAVAILABLE"
                )
            elif summary_changed or prior_item.content_hash != current_item.content_hash:
                change_state = "CHANGED"
            else:
                change_state = "UNCHANGED"
            evidence_changes.append(
                AlpacaPositionEvidenceChange(
                    evidence_type=evidence_type,
                    change_state=change_state,
                    previous_availability=prior_availability,
                    current_availability=current_availability,
                    summary_changed=summary_changed,
                )
            )

        previous_roles = {item.role: item for item in previous.role_reviews}
        role_changes: list[AlpacaPositionRoleChange] = []
        for current in role_reviews:
            prior = previous_roles.get(current.role)
            role_changes.append(
                AlpacaPositionRoleChange(
                    role=current.role,
                    previous_stance=prior.stance if prior else None,
                    current_stance=current.stance,
                    previous_argument_effect=(prior.argument_effect if prior else None),
                    current_argument_effect=current.argument_effect,
                    weight_delta=current.review_weight - (prior.review_weight if prior else 0),
                    conclusion_changed=(
                        prior is None or prior.conclusion != current.conclusion
                    ),
                )
            )

        changed_evidence = sum(
            item.change_state != "UNCHANGED" for item in evidence_changes
        )
        changed_roles = sum(
            item.conclusion_changed
            or item.previous_stance != item.current_stance
            or item.previous_argument_effect != item.current_argument_effect
            or item.weight_delta != 0
            for item in role_changes
        )
        action_changed = previous.deterministic_action != deterministic_action
        alert_changed = previous.primary_alert != primary_alert
        action_copy = (
            f"rule action changed to {deterministic_action.replace('_', ' ').title()}"
            if action_changed
            else f"rule action remains {deterministic_action.replace('_', ' ').title()}"
        )
        summary = (
            f"{changed_evidence} evidence sources changed; "
            f"{changed_roles} role views moved; {action_copy}."
        )
        return AlpacaPositionReviewComparison(
            previous_review_id=previous.review_id,
            previous_reviewed_at=previous.reviewed_at,
            evidence_changes=evidence_changes,
            role_changes=role_changes,
            deterministic_action_changed=action_changed,
            primary_alert_changed=alert_changed,
            summary=summary,
        )

    def _record_binding(self, *, account_reference, order_reference, quantity, plan, created_at, lineage):
        state = self.state()
        existing = next(
            (
                item
                for item in state.bindings
                if item.account_reference == account_reference
                and item.order_reference == order_reference
            ),
            None,
        )
        if existing is not None:
            return existing
        material = f"{account_reference}:{order_reference}:{plan.plan_content_hash}"
        binding = AlpacaPositionPlanBinding(
            binding_id=f"broker-plan:{hashlib.sha256(material.encode()).hexdigest()[:24]}",
            account_reference=account_reference,
            order_reference=order_reference,
            symbol=plan.symbol,
            quantity=quantity,
            scenario_id=plan.scenario_id,
            trade_plan_id=plan.trade_plan_id,
            plan_content_hash=plan.plan_content_hash,
            stop_price=plan.stop_price,
            target_price=plan.target_price,
            maximum_holding_sessions=plan.maximum_holding_sessions,
            created_at=created_at,
            lineage=lineage,
        )
        self._write(
            state.model_copy(
                update={"revision": state.revision + 1, "bindings": [*state.bindings, binding]}
            )
        )
        return binding

    @staticmethod
    def _exact_order_plan(order: AlpacaPaperOpenOrder, plans):
        candidates = [
            plan
            for plan in plans
            if plan.symbol == order.symbol
            and order.side.lower() == "buy"
            and order.quantity <= plan.maximum_quantity
            and (
                order.order_type != "limit"
                or (
                    order.limit_price is not None
                    and plan.entry_zone_low <= order.limit_price <= plan.entry_zone_high
                )
            )
        ]
        return candidates[0] if len(candidates) == 1 else None

    @staticmethod
    def _binding_for(state, account_reference, symbol):
        matches = [
            item
            for item in state.bindings
            if item.account_reference == account_reference and item.symbol == symbol
        ]
        return max(matches, key=lambda item: item.created_at) if matches else None

    @staticmethod
    def _latest_review(state, symbol):
        matches = [item for item in state.reviews if item.symbol == symbol]
        return matches[-1] if matches else None

    @staticmethod
    def _history_item(review: AlpacaPositionDailyReview) -> AlpacaPositionReviewHistoryItem:
        comparison = review.comparison
        moved_roles = (
            sum(
                item.conclusion_changed
                or item.previous_stance != item.current_stance
                or item.previous_argument_effect != item.current_argument_effect
                or item.weight_delta != 0
                for item in comparison.role_changes
            )
            if comparison
            else 0
        )
        changed_evidence = (
            sum(item.change_state != "UNCHANGED" for item in comparison.evidence_changes)
            if comparison
            else 0
        )
        return AlpacaPositionReviewHistoryItem(
            review_id=review.review_id,
            review_session=review.review_session,
            reviewed_at=review.reviewed_at,
            current_price=review.current_price,
            research_state=review.research_state,
            primary_alert=review.primary_alert,
            deterministic_action=review.deterministic_action,
            support_weight=sum(
                item.review_weight
                for item in review.role_reviews
                if item.argument_effect == "SUPPORTS"
            ),
            challenge_weight=sum(
                item.review_weight
                for item in review.role_reviews
                if item.argument_effect == "CHALLENGES"
            ),
            constraint_weight=sum(
                item.review_weight
                for item in review.role_reviews
                if item.argument_effect == "CONSTRAINS"
            ),
            changed_evidence_count=changed_evidence,
            moved_role_count=moved_roles,
            comparison_summary=comparison.summary if comparison else None,
        )

    def _write(self, value: AlpacaPositionIntelligenceState) -> None:
        with self._lock:
            self.root.mkdir(parents=True, exist_ok=True)
            descriptor, temporary_name = tempfile.mkstemp(prefix=".tmp-", dir=self.root)
            try:
                os.fchmod(descriptor, 0o600)
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(_canonical_bytes(value.model_dump(mode="json")))
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary_name, self.path)
            finally:
                if os.path.exists(temporary_name):
                    os.unlink(temporary_name)
