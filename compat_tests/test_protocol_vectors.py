"""Golden-vector conformance without importing upstream test fixtures/runtime."""

import copy

import pytest

from quanttrade_compat import (
    ContractError,
    canonical_bytes,
    load_artifact,
    sha256_bytes,
    validation as v,
)
from quanttrade_compat.canonical import artifact_id, exclude_pointers, hash_json, interaction_id
from quanttrade_compat.contract import parse_correlatable_request, validate_structure
from quanttrade_compat.errors import TransportError

CANONICAL = load_artifact("canonicalization-vectors.json")["vectors"]
SEMANTIC = load_artifact("semantic-vectors.json")


def mutate(document, mutation):
    parts = [part.replace("~1", "/").replace("~0", "~") for part in mutation["path"][1:].split("/")]
    parent = document
    for key in parts[:-1]:
        parent = parent[int(key)] if isinstance(parent, list) else parent[key]
    key = int(parts[-1]) if isinstance(parent, list) else parts[-1]
    if mutation.get("delete"):
        del parent[key]
    else:
        parent[key] = mutation["value"]


@pytest.mark.parametrize("vector", CANONICAL, ids=lambda vector: vector["name"])
def test_canonicalization_vector(vector):
    if vector["mode"] == "utf8_content":
        content = vector["content"].encode("utf-8")
        assert content.hex() == vector["expected_utf8_hex"]
    else:
        content = canonical_bytes(
            exclude_pointers(vector["document"], vector["excluded_json_pointers"])
        )
        assert content.decode("utf-8") == vector["expected_canonical_utf8"]
    assert len(content) == vector["expected_byte_length"]
    assert sha256_bytes(content) == vector["expected_sha256"]


def check_semantic(vector):
    rule = vector["rule"]
    inputs = vector["input"]
    fixtures = copy.deepcopy(SEMANTIC["fixtures"])
    if rule == "schema":
        document = fixtures[inputs["fixture"]]
        for mutation in inputs["mutations"]:
            mutate(document, mutation)
        validate_structure(document, inputs["schema"])
    elif rule == "transport":
        if "fixture" in inputs:
            content = canonical_bytes(fixtures[inputs["fixture"]])
        elif "bytes_hex" in inputs:
            content = bytes.fromhex(inputs["bytes_hex"])
        else:
            content = inputs["utf8_text"]
        parse_correlatable_request(content)
    elif rule == "timestamp_order":
        v.validate_time_order(**inputs)
    elif rule == "fixture_digests":
        if "mutation" in inputs:
            mutation = inputs["mutation"]
            mutate(fixtures[mutation["fixture"]], mutation)
        v.validate_fixture_set(fixtures)
    elif rule == "artifact_integrity":
        artifact = copy.deepcopy(inputs["artifact"])
        if "replace_content" in inputs:
            artifact["content"] = inputs["replace_content"]
        v.validate_artifact_integrity(artifact)
    elif rule == "deployment_match":
        v.validate_deployment(inputs["expected"], inputs["actual_build"], inputs["actual_runtime"])
    elif rule == "policy_match":
        v.validate_policy_digest(inputs["artifact"], inputs["expected_sha256"])
    elif rule == "logical_projection":
        document = fixtures[inputs["fixture"]]
        for mutation in inputs["mutations"]:
            mutate(document, mutation)
        v.validate_logical_identity(document, inputs["expected_sha256"])
    elif rule == "single_model":
        v.validate_single_model(**inputs)
    elif rule == "artifact_sequence":
        v.validate_artifact_sequence(inputs["sequences"])
    elif rule == "artifact_uniqueness":
        v.validate_artifact_uniqueness(inputs["artifact_ids"])
    elif rule == "artifact_identity":
        v.validate_artifact_identity(
            inputs["protocol_version"], inputs["request_sha256"], inputs["artifact"]
        )
    elif rule == "artifact_identity_set":
        v.validate_artifact_identities(
            inputs["protocol_version"], inputs["request_sha256"], inputs["artifacts"]
        )
    elif rule == "artifact_references":
        v.validate_artifact_references(inputs["artifacts"], inputs["references"])
    elif rule == "context_limit":
        v.validate_context_limit(
            inputs["rendered_prompts"],
            inputs["max_context_bytes"],
            inputs.get("status"),
        )
    elif rule == "context_measure":
        v.validate_context_measure(inputs["rendered_prompt"], inputs["expected_byte_length"])
    elif rule == "artifact_limits":
        sizes = [
            (len(item["repeat"].encode("utf-8")) * item["count"], item.get("copies", 1))
            for item in inputs["contents"]
        ]
        v.validate_artifact_limits(sizes)
    elif rule == "audit_coverage":
        v.validate_audit_coverage(**inputs)
    elif rule == "sanitized_status":
        v.validate_sanitized_status(**inputs)
    elif rule == "forbidden_capture":
        v.validate_capture_fields(inputs["captured_fields"], inputs["forbidden_fields"])
    elif rule == "social_mode":
        v.validate_social_mode(**inputs)
    elif rule == "instrument_identity":
        v.validate_instrument_identity(**inputs)
    elif rule == "parent_timeout":
        v.validate_completion_state(inputs["externally_terminated"])
    elif rule == "template_separation":
        v.validate_template_separation(inputs["template_sha256"], inputs["rendered_sha256"])
    elif rule == "runtime_order":
        v.validate_runtime_order(inputs["distributions"])
    elif rule == "artifact_payload_schema":
        v.validate_payload_schema(inputs["payload"], inputs["definition"])
    elif rule == "repeated_response":
        fixtures["response"] = fixtures["response_repeated_content"]
        v.validate_fixture_set(fixtures)
    else:
        pytest.fail("Unimplemented semantic-vector rule: " + rule)


@pytest.mark.parametrize("vector", SEMANTIC["vectors"], ids=lambda vector: vector["name"])
def test_semantic_vector(vector, capsys):
    expected = vector["expected"]
    if expected["valid"]:
        check_semantic(vector)
    else:
        with pytest.raises(ContractError) as caught:
            check_semantic(vector)
        assert caught.value.status == expected["status"]
        assert caught.value.rating == expected["rating"] == "REVIEW"
        if vector["rule"] == "transport":
            assert isinstance(caught.value, TransportError)
            assert expected["sidecar_exit"] == "nonzero"
            assert expected["sidecar_stdout"] == "empty"
            assert expected["owner"] == "QuantTrade"
        if vector["rule"] == "parent_timeout":
            assert expected["owner"] == "QuantTrade"
            assert expected["discard_stdout"] is True
        if "warning" in expected:
            assert str(caught.value) == expected["warning"]
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""


def test_complete_fixtures_and_artifact_interaction_digest():
    fixtures = copy.deepcopy(SEMANTIC["fixtures"])
    v.validate_fixture_set(fixtures)
    for artifact in fixtures["response"]["audit"]["artifacts"]:
        assert artifact["interaction_id"] == interaction_id(
            fixtures["request"]["logical_run_id"],
            artifact["node_name"],
            0,
        )
        assert artifact["artifact_id"] == artifact_id(
            fixtures["response"]["protocol_version"],
            fixtures["response"]["request_sha256"],
            artifact,
        )
    assert (
        hash_json(fixtures["engine_build_manifest"])
        == (fixtures["request"]["engine_policy"]["build_manifest_sha256"])
    )
