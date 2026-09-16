"""Deterministic, credential-free model used only by QuantTrade compatibility tests."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage

from tradingagents.agents.schemas import (
    PortfolioDecision,
    PortfolioRating,
    ResearchPlan,
    TraderAction,
    TraderProposal,
)

from .audit import AuditCapture
from .canonical import canonical_bytes, hash_json
from .errors import ContractError


def _message_role(message: BaseMessage) -> str:
    return {
        "human": "user",
        "ai": "assistant",
        "system": "system",
        "tool": "tool",
    }.get(message.type, message.type)


def normalize_messages(prompt: Any) -> list[dict]:
    if isinstance(prompt, str):
        return [{"role": "user", "content": prompt}]
    if not isinstance(prompt, (list, tuple)) or not prompt:
        raise ContractError("Unsupported mock-model prompt", "PROTOCOL_VIOLATION")
    result = []
    for message in prompt:
        if isinstance(message, BaseMessage):
            role, content = _message_role(message), message.content
        elif isinstance(message, dict):
            role, content = message.get("role"), message.get("content")
        elif isinstance(message, (list, tuple)) and len(message) == 2:
            role, content = message
            role = "user" if role == "human" else role
        else:
            raise ContractError("Unsupported mock-model message", "PROTOCOL_VIOLATION")
        if role not in {"system", "developer", "user", "assistant", "tool"}:
            raise ContractError("Unsupported mock-model role", "PROTOCOL_VIOLATION")
        if not isinstance(content, str):
            raise ContractError("Non-text mock-model content", "PROTOCOL_VIOLATION")
        result.append({"role": role, "content": content})
    return result


def _node_from_messages(messages: list[dict]) -> str:
    text = "\n".join(message["content"] for message in messages)
    markers = (
        ("Bull Analyst", "bull_researcher"),
        ("Bear Analyst", "bear_researcher"),
        ("Aggressive Risk Analyst", "aggressive_risk_analyst"),
        ("Conservative Risk Analyst", "conservative_risk_analyst"),
        ("Neutral Risk Analyst", "neutral_risk_analyst"),
    )
    for marker, node_name in markers:
        if marker in text:
            return node_name
    raise ContractError("Unrecognized mock-model node", "PROTOCOL_VIOLATION")


def _schema_reference(schema: type) -> dict:
    schema_document = schema.model_json_schema()
    return {
        "schema_id": f"{schema.__module__}.{schema.__name__}",
        "schema_sha256": hash_json(schema_document),
    }


@dataclass
class _StructuredMock:
    parent: DeterministicMockLLM
    schema: type

    def invoke(self, prompt: Any):
        node_name = self.parent.structured_node(self.schema)
        messages = normalize_messages(prompt)
        pending = self.parent.audit.begin(
            node_name=node_name,
            messages=messages,
            structured_response_schemas=[_schema_reference(self.schema)],
        )
        result = self.parent.structured_result(self.schema)
        visible = canonical_bytes(result.model_dump(mode="json")).decode("utf-8")
        self.parent.audit.finish(pending, response_content=visible)
        return result


class DeterministicMockLLM:
    """Implements only the invocation surface used by the existing graph nodes."""

    def __init__(self, audit: AuditCapture):
        self.audit = audit

    def with_structured_output(self, schema: type):
        self.structured_node(schema)  # fail at graph construction for unknown schemas
        return _StructuredMock(self, schema)

    def bind_tools(self, _tools):
        raise ContractError("Mock graph analysts use frozen factories", "POLICY_VIOLATION")

    def invoke(self, prompt: Any):
        messages = normalize_messages(prompt)
        node_name = _node_from_messages(messages)
        pending = self.audit.begin(node_name=node_name, messages=messages)
        content = {
            "bull_researcher": "Frozen evidence supports a cautious upside case, with omissions disclosed.",
            "bear_researcher": "Frozen evidence also leaves material uncertainty, so conviction is limited.",
            "aggressive_risk_analyst": "Upside exists, but no unbounded risk or execution authority is justified.",
            "conservative_risk_analyst": "Preserve capital while frozen evidence remains incomplete or balanced.",
            "neutral_risk_analyst": "The balanced frozen record supports maintaining current exposure.",
        }[node_name]
        self.audit.finish(pending, response_content=content)
        return AIMessage(content=content)

    def invoke_frozen_analyst(
        self,
        *,
        node_name: str,
        messages: list[dict],
        tool,
        tool_output: dict,
    ) -> AIMessage:
        tool_definition = {
            "name": tool.name,
            "description": tool.description,
            "parameters": tool.parameters,
        }
        pending = self.audit.begin(
            node_name=node_name,
            messages=messages,
            bound_tools=[tool_definition],
        )
        content = (
            f"{node_name} used only {tool.name}; frozen evidence refs: "
            + ", ".join(tool_output["evidence_refs"])
            + ". "
            + tool_output["text"]
        )
        self.audit.finish(
            pending,
            response_content=content,
            tool_name=tool.name,
            tool_input={},
            tool_output=tool_output,
        )
        return AIMessage(content=content)

    @staticmethod
    def structured_node(schema: type) -> str:
        nodes = {
            ResearchPlan: "research_manager",
            TraderProposal: "trader",
            PortfolioDecision: "portfolio_manager",
        }
        try:
            return nodes[schema]
        except KeyError:
            raise ContractError(
                "Unsupported mock structured schema", "PROTOCOL_VIOLATION"
            ) from None

    @staticmethod
    def structured_result(schema: type):
        if schema is ResearchPlan:
            return ResearchPlan(
                recommendation=PortfolioRating.HOLD,
                rationale="The frozen bull and bear cases are balanced and disclose evidence gaps.",
                strategic_actions="Maintain current exposure; deterministic QuantTrade risk remains authoritative.",
            )
        if schema is TraderProposal:
            return TraderProposal(
                action=TraderAction.HOLD,
                reasoning="Frozen evidence does not justify a directional transaction.",
                position_sizing="No change",
            )
        if schema is PortfolioDecision:
            return PortfolioDecision(
                rating=PortfolioRating.HOLD,
                executive_summary="Maintain exposure; this advisory creates no trade authority.",
                investment_thesis="The frozen evidence and debates remain balanced.",
                time_horizon="Until the next QuantTrade evidence snapshot",
            )
        raise ContractError("Unsupported mock structured schema", "PROTOCOL_VIOLATION")
