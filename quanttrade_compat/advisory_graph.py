"""One deterministic pass through the existing TradingAgents decision graph."""

from __future__ import annotations

from dataclasses import dataclass

from tradingagents.dataflows.config import get_config, set_config
from tradingagents.graph.conditional_logic import ConditionalLogic
from tradingagents.graph.propagation import Propagator
from tradingagents.graph.setup import GraphSetup
from tradingagents.graph.signal_processing import SignalProcessor

from .audit import AuditCapture
from .canonical import canonical_bytes, parse_json
from .errors import ContractError
from .frozen import FrozenEvidencePlane
from .isolation import quanttrade_isolation
from .mock_llm import DeterministicMockLLM

_ANALYST_KEYS = {
    "market": "market",
    "sentiment": "social",
    "news": "news",
    "fundamentals": "fundamentals",
}
_ANALYST_NODES = {
    "market": ("market_analyst", "market_report"),
    "sentiment": ("sentiment_analyst", "sentiment_report"),
    "news": ("news_analyst", "news_report"),
    "fundamentals": ("fundamentals_analyst", "fundamentals_report"),
}


@dataclass(frozen=True)
class MockGraphResult:
    final_state: dict
    rating: str
    audit: AuditCapture


def _authoritative_context(plane: FrozenEvidencePlane) -> str:
    return (
        "Authoritative QuantTrade instrument context (do not resolve or substitute): "
        + canonical_bytes(plane.instrument.as_protocol_dict()).decode("utf-8")
    )


def _analyst_factory(analyst: str, plane: FrozenEvidencePlane, llm: DeterministicMockLLM):
    node_name, report_key = _ANALYST_NODES[analyst]
    tool = plane.tool(f"get_frozen_{analyst}_evidence")

    def factory():
        def node(state):
            encoded_output = tool.invoke({})
            tool_output = parse_json(encoded_output)
            messages = [
                {
                    "role": "system",
                    "content": (
                        "Use only the supplied frozen QuantTrade evidence. Do not retrieve data, "
                        "resolve identity, use memory, write reports, or propose execution."
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        state["instrument_context"]
                        + "\nAnalysis date: "
                        + state["trade_date"]
                        + "\nFrozen tool output: "
                        + encoded_output
                    ),
                },
            ]
            response = llm.invoke_frozen_analyst(
                node_name=node_name,
                messages=messages,
                tool=tool,
                tool_output=tool_output,
            )
            return {"messages": [response], report_key: response.content}

        return node

    return factory


def _unexpected_tool_node(_state):
    raise ContractError("Unexpected dynamic tool loop", "POLICY_VIOLATION")


def run_mock_graph(
    request: dict,
    *,
    evidence_policy: dict,
    prompt_bundle: dict,
    audit: AuditCapture | None = None,
    metadata_artifacts: tuple[tuple[str, dict], ...] = (),
) -> MockGraphResult:
    """Run existing upstream decision nodes with no providers, persistence, or credentials."""
    plane = FrozenEvidencePlane(
        request,
        evidence_policy=evidence_policy,
        prompt_bundle=prompt_bundle,
    )
    policy = request["analysis_policy"]
    selected = list(policy["selected_analysts"])
    if audit is None:
        audit = AuditCapture(
            request_sha256=plane.request_sha256,
            logical_run_id=plane.logical_run_id,
            max_context_bytes=policy["max_context_bytes"],
        )
    for kind, payload in metadata_artifacts:
        audit.append_metadata(kind, payload)
    llm = DeterministicMockLLM(audit)
    analyst_factories = {
        _ANALYST_KEYS[analyst]: _analyst_factory(analyst, plane, llm) for analyst in selected
    }
    graph_keys = [_ANALYST_KEYS[analyst] for analyst in selected]
    tool_nodes = dict.fromkeys(graph_keys, _unexpected_tool_node)
    workflow = GraphSetup(
        llm,
        llm,
        tool_nodes,
        ConditionalLogic(
            max_debate_rounds=policy["max_debate_rounds"],
            max_risk_discuss_rounds=policy["max_risk_rounds"],
        ),
        analyst_factories=analyst_factories,
    ).setup_graph(graph_keys)
    graph = workflow.compile()
    state = Propagator().create_initial_state(
        request["candidate"]["symbol"],
        request["candidate"]["session_date"],
        asset_type=(
            "crypto" if request["candidate"]["asset_class"].lower() == "crypto" else "stock"
        ),
        past_context="",
        instrument_context=_authoritative_context(plane),
    )

    previous_language = get_config().get("output_language", "English")
    set_config({"output_language": policy["output_language"]})
    recursion_limit = max(
        100,
        20 + 3 * len(selected) + 2 * policy["max_debate_rounds"] + 3 * policy["max_risk_rounds"],
    )
    try:
        with quanttrade_isolation():
            final_state = graph.invoke(state, config={"recursion_limit": recursion_limit})
    finally:
        set_config({"output_language": previous_language})

    rating = SignalProcessor().process_signal(final_state.get("final_trade_decision", ""))
    if rating not in {"Buy", "Overweight", "Hold", "Underweight", "Sell"}:
        raise ContractError("Ambiguous final portfolio rating", "REVIEW")
    return MockGraphResult(final_state=final_state, rating=rating, audit=audit)
