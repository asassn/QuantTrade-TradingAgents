"""Stage 2D: deterministic full-graph execution over frozen evidence only."""

import copy
import json

import pytest

from quanttrade_compat import ContractError, load_artifact
from quanttrade_compat.advisory_graph import run_mock_graph
from quanttrade_compat.canonical import hash_json, logical_run_projection, self_hash
from quanttrade_compat.validation import (
    FORBIDDEN_FIELDS,
    validate_artifact_identities,
    validate_artifact_integrity,
    validate_artifact_references,
)


@pytest.fixture
def fixtures():
    return copy.deepcopy(load_artifact("semantic-vectors.json")["fixtures"])


def _rehash_request(request):
    request["analysis_policy"]["policy_sha256"] = self_hash(
        request["analysis_policy"], "analysis_policy"
    )
    request["logical_run_id"] = hash_json(logical_run_projection(request))
    request["integrity"]["request_sha256"] = self_hash(request, "request")


def _run(fixtures):
    return run_mock_graph(
        fixtures["request"],
        evidence_policy=fixtures["evidence_policy"],
        prompt_bundle=fixtures["prompt_bundle"],
    )


def test_existing_graph_reaches_strict_hold_without_provider_calls(fixtures, monkeypatch):
    import requests.sessions
    import yfinance

    def forbidden(*_args, **_kwargs):
        raise AssertionError("provider access attempted")

    monkeypatch.setattr(yfinance, "Ticker", forbidden)
    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)

    result = _run(fixtures)

    assert result.rating == "Hold"
    assert result.final_state["final_trade_decision"].startswith("**Rating**: Hold")
    assert result.final_state["investment_debate_state"]["count"] == 2
    assert result.final_state["risk_debate_state"]["count"] == 3


def test_authoritative_identity_and_frozen_evidence_reach_analysts(fixtures):
    result = _run(fixtures)
    candidate = fixtures["request"]["candidate"]
    state = result.final_state

    assert state["company_of_interest"] == candidate["symbol"] == "QCLS"
    assert candidate["instrument_id"] in state["instrument_context"]
    assert candidate["name"] in state["instrument_context"]
    assert "get_frozen_sentiment_evidence" in state["sentiment_report"]
    assert "ev-news-1" in state["sentiment_report"]
    assert "ev-social-omission" in state["sentiment_report"]
    assert result.audit.tool_calls[0]["data_plane"] == "frozen_evidence"
    assert result.audit.tool_calls[0]["evidence_refs"] == [
        "ev-news-1",
        "ev-social-omission",
    ]


def test_audit_is_protocol_shaped_complete_and_contains_no_hidden_reasoning(fixtures):
    result = _run(fixtures)
    artifacts = list(result.audit.artifacts)
    prompt_records = list(result.audit.prompt_records)
    tool_calls = list(result.audit.tool_calls)

    assert len(prompt_records) == 9
    assert len(tool_calls) == 1
    assert len(artifacts) == 29
    assert [artifact["sequence"] for artifact in artifacts] == list(range(29))
    assert len({artifact["artifact_id"] for artifact in artifacts}) == len(artifacts)
    for artifact in artifacts:
        validate_artifact_integrity(artifact)
        assert not FORBIDDEN_FIELDS.intersection(artifact)
        assert not any(name in artifact["content"] for name in FORBIDDEN_FIELDS)
        if artifact["kind"] == "prompt_template":
            template = json.loads(artifact["content"])
            rendered_id = next(
                record["rendered_prompt_artifact_id"]
                for record in prompt_records
                if record["template_artifact_id"] == artifact["artifact_id"]
            )
            rendered = json.loads(
                next(item["content"] for item in artifacts if item["artifact_id"] == rendered_id)
            )
            assert [message["role"] for message in template["messages"]] == [
                message["role"] for message in rendered["messages"]
            ]
            assert [message["content"] for message in template["messages"]] == [
                f"{{{{message_{index}_content}}}}" for index in range(len(rendered["messages"]))
            ]
    validate_artifact_identities(
        "1.2",
        fixtures["request"]["integrity"]["request_sha256"],
        artifacts,
    )

    references = []
    prompt_nodes = {record["interaction_id"]: record["node_name"] for record in prompt_records}
    for record in prompt_records:
        references.extend(
            [
                {
                    "artifact_id": record["template_artifact_id"],
                    "kind": "prompt_template",
                    "interaction_id": record["interaction_id"],
                    "node_name": record["node_name"],
                },
                {
                    "artifact_id": record["rendered_prompt_artifact_id"],
                    "kind": "rendered_prompt",
                    "interaction_id": record["interaction_id"],
                    "node_name": record["node_name"],
                },
                {
                    "artifact_id": record["visible_response_artifact_id"],
                    "kind": "model_response",
                    "interaction_id": record["interaction_id"],
                    "node_name": record["node_name"],
                },
            ]
        )
    for record in tool_calls:
        references.extend(
            [
                {
                    "artifact_id": record["input_artifact_id"],
                    "kind": "tool_input",
                    "interaction_id": record["interaction_id"],
                    "node_name": prompt_nodes[record["interaction_id"]],
                },
                {
                    "artifact_id": record["output_artifact_id"],
                    "kind": "tool_output",
                    "interaction_id": record["interaction_id"],
                    "node_name": prompt_nodes[record["interaction_id"]],
                },
            ]
        )
    validate_artifact_references(artifacts, references)


def test_mock_graph_is_deterministic(fixtures):
    first = _run(fixtures)
    second = _run(fixtures)
    assert first.rating == second.rating
    assert first.final_state["final_trade_decision"] == second.final_state["final_trade_decision"]
    assert first.audit.content_digest() == second.audit.content_digest()
    assert first.audit.prompt_bundle_entries() == second.audit.prompt_bundle_entries()


def test_all_protocol_analysts_map_to_upstream_graph_without_identity_lookup(fixtures):
    request = fixtures["request"]
    request["analysis_policy"]["selected_analysts"] = [
        "market",
        "sentiment",
        "news",
        "fundamentals",
    ]
    _rehash_request(request)
    result = _run(fixtures)

    assert [record["tool_name"] for record in result.audit.tool_calls] == [
        "get_frozen_market_evidence",
        "get_frozen_sentiment_evidence",
        "get_frozen_news_evidence",
        "get_frozen_fundamentals_evidence",
    ]
    assert result.rating == "Hold"


def test_context_overflow_fails_before_any_model_result(fixtures):
    request = fixtures["request"]
    request["analysis_policy"]["max_context_bytes"] = 1
    _rehash_request(request)
    with pytest.raises(ContractError) as caught:
        _run(fixtures)
    assert caught.value.status == "REVIEW"
    assert caught.value.rating == "REVIEW"
    assert str(caught.value) == "CONTEXT_LIMIT_EXCEEDED"


def test_ambiguous_final_rating_fails_closed(fixtures, monkeypatch):
    monkeypatch.setattr(
        "quanttrade_compat.advisory_graph.SignalProcessor.process_signal",
        lambda *_args: "REVIEW",
    )
    with pytest.raises(ContractError) as caught:
        _run(fixtures)
    assert caught.value.status == "REVIEW"
    assert caught.value.rating == "REVIEW"


def test_quanttrade_graph_path_never_constructs_persistence_or_provider_lifecycle(
    fixtures, monkeypatch
):
    import tradingagents.agents.utils.agent_utils as agent_utils
    import tradingagents.graph.checkpointer as checkpointer
    import tradingagents.llm_clients as llm_clients
    import tradingagents.reporting as reporting

    def forbidden(*_args, **_kwargs):
        raise AssertionError("forbidden QuantTrade-mode lifecycle invoked")

    monkeypatch.setattr(agent_utils, "resolve_instrument_identity", forbidden)
    monkeypatch.setattr(checkpointer, "get_checkpointer", forbidden)
    monkeypatch.setattr(llm_clients, "create_llm_client", forbidden)
    monkeypatch.setattr(reporting, "write_report_tree", forbidden)
    result = _run(fixtures)
    assert result.rating == "Hold"
