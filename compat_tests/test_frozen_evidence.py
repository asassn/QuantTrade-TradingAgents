"""Frozen evidence plane and authoritative identity tests."""

import copy
import json

import pytest

from quanttrade_compat import ContractError, load_artifact
from quanttrade_compat.canonical import canonical_bytes, parse_json
from quanttrade_compat.frozen import QUANTTRADE_MODE_POLICY, FrozenEvidencePlane


@pytest.fixture
def fixtures():
    return copy.deepcopy(load_artifact("semantic-vectors.json")["fixtures"])


@pytest.fixture
def plane(fixtures):
    return FrozenEvidencePlane(
        fixtures["request"],
        evidence_policy=fixtures["evidence_policy"],
        prompt_bundle=fixtures["prompt_bundle"],
    )


def test_authoritative_instrument_context_is_preserved(plane, fixtures):
    assert plane.instrument.as_protocol_dict() == fixtures["request"]["candidate"]
    assert plane.instrument.symbol == "QCLS"
    assert plane.instrument.instrument_id == "instrument-qcls"


def test_frozen_tools_accept_no_ticker_or_retrieval_arguments(plane):
    tool = plane.tool("get_frozen_sentiment_evidence")
    for arguments in (
        {"ticker": "OTHER"},
        {"symbol": "OTHER"},
        {"query": "latest"},
        {"start_date": "2026-09-01"},
    ):
        with pytest.raises(ContractError) as caught:
            tool.invoke(arguments)
        assert caught.value.status == "POLICY_VIOLATION"
        assert caught.value.rating == "REVIEW"


def test_selected_tool_returns_only_frozen_bound_evidence(plane, fixtures):
    encoded = plane.tool("get_frozen_sentiment_evidence").invoke({})
    assert encoded == canonical_bytes(parse_json(encoded)).decode("utf-8")
    result = json.loads(encoded)
    assert result["evidence_refs"] == ["ev-news-1", "ev-social-omission"]
    visible = json.loads(result["text"])
    assert visible["instrument"] == fixtures["request"]["candidate"]
    assert visible["evidence_bundle_id"] == fixtures["request"]["evidence_bundle"]["bundle_id"]
    assert visible["evidence_cutoff"] == "2026-09-15T14:30:00Z"
    assert [item["kind"] for item in visible["items"]] == ["news", "omission"]


def test_sentiment_tool_preserves_social_omission_without_social_retrieval(plane):
    result = parse_json(plane.tool("get_frozen_sentiment_evidence").invoke({}))
    visible = parse_json(result["text"])
    assert {item["kind"] for item in visible["items"]} <= {
        "news",
        "catalyst",
        "omission",
    }
    omission = next(item for item in visible["items"] if item["kind"] == "omission")
    assert omission["facts"]["evidence_domain"]["value"] == "social"
    assert omission["omitted_reason"]


def test_store_is_immutable_and_returns_fresh_documents(plane, fixtures):
    request = fixtures["request"]
    original_symbol = plane.instrument.symbol
    original_text = plane.tool("get_frozen_sentiment_evidence").invoke({})
    request["candidate"]["symbol"] = "MUTATED"
    request["evidence_bundle"]["items"][0]["text"] = "mutated"
    first = parse_json(original_text)
    first["evidence_refs"].clear()
    assert plane.instrument.symbol == original_symbol == "QCLS"
    assert plane.tool("get_frozen_sentiment_evidence").invoke({}) == original_text


def test_unselected_or_unknown_analyst_tool_fails_closed(plane):
    for name in ("get_frozen_news_evidence", "get_stock_data", "unknown"):
        with pytest.raises(ContractError) as caught:
            plane.tool(name)
        assert caught.value.status == "POLICY_VIOLATION"


def test_quanttrade_mode_capabilities_are_all_negative(plane):
    assert plane.policy is QUANTTRADE_MODE_POLICY
    assert not any(vars(plane.policy).values())
    plane.policy.validate()


def test_plane_has_no_tradingagents_or_provider_dependency():
    import quanttrade_compat.frozen as frozen

    source_names = set(frozen.__dict__)
    assert not any(name.startswith("tradingagents") for name in source_names)
    assert "requests" not in source_names
    assert "socket" not in source_names
