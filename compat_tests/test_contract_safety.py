"""Snapshot, package isolation and invalid-document regression tests."""

import copy
import json
import subprocess
import sys
from importlib.resources import files
from pathlib import Path

import pytest

from quanttrade_compat import (
    ContractError,
    canonical_bytes,
    load_artifact,
    parse_json,
    verify_snapshot,
)
from quanttrade_compat.canonical import self_hash
from quanttrade_compat.contract import ARTIFACT_NAMES, validate_structure
from quanttrade_compat.validation import (
    validate_deployment,
    validate_fixture_set,
    validate_time_order,
)


@pytest.mark.parametrize(
    "content",
    [
        b"\xff",
        b"\xef\xbb\xbf{}",
        '{"a":1,"a":2}',
        "{} {}",
        "NaN",
        "Infinity",
        "1.0",
        "1e0",
        "-0",
        "9007199254740992",
        '"\\ud800"',
        '"\\udfff"',
    ],
)
def test_invalid_json_domain_fails_closed(content):
    with pytest.raises(ContractError) as caught:
        parse_json(content)
    assert caught.value.rating == "REVIEW"


@pytest.mark.parametrize("value", [1.1, float("nan"), 9007199254740992, {1: "bad"}, "\ud800"])
def test_invalid_python_domain_fails_closed(value):
    with pytest.raises(ContractError):
        canonical_bytes(value)


@pytest.mark.parametrize("tamper", ["artifact", "commit", "repository", "version", "extra", "path"])
def test_manifest_tampering_fails_closed(tmp_path, tamper):
    root = files("quanttrade_compat").joinpath("contracts").joinpath("v1_2")
    for name in ARTIFACT_NAMES | {"manifest.json"}:
        (tmp_path / name).write_bytes(root.joinpath(name).read_bytes())
    manifest = json.loads((tmp_path / "manifest.json").read_bytes())
    if tamper == "artifact":
        with (tmp_path / "request.schema.json").open("ab") as stream:
            stream.write(b" ")
    elif tamper == "commit":
        manifest["source_commit"] = "0" * 40
    elif tamper == "repository":
        manifest["source_repository"] = "https://example.invalid/other"
    elif tamper == "version":
        manifest["protocol_version"] = "1.0"
    elif tamper == "extra":
        manifest["artifacts"]["unapproved.json"] = {}
    else:
        manifest["artifacts"]["request.schema.json"]["source_path"] = "../elsewhere"
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ContractError) as caught:
        verify_snapshot(tmp_path)
    assert caught.value.status == "INCOMPATIBLE"


def test_resource_loads_are_independent_and_path_traversal_is_rejected():
    schema = load_artifact("request.schema.json")
    schema["protocol_version"] = "tampered"
    assert "protocol_version" not in load_artifact("request.schema.json")
    with pytest.raises(ContractError):
        load_artifact("../../request.schema.json")


@pytest.mark.parametrize(
    "mutation",
    [
        ("request", "request_id", "changed"),
        ("response", "request_id", "changed"),
        ("response", "evidence_bundle_id", "sha256:" + "f" * 64),
    ],
)
def test_mutated_fixture_rejected_even_with_recomputed_envelope_hash(mutation):
    fixtures = copy.deepcopy(load_artifact("semantic-vectors.json")["fixtures"])
    kind, field, value = mutation
    document = fixtures[kind]
    document[field] = value
    document["integrity"][kind + "_sha256"] = self_hash(document, kind)
    with pytest.raises(ContractError) as caught:
        validate_fixture_set(fixtures)
    assert caught.value.rating == "REVIEW"


@pytest.mark.parametrize("kind", ["request", "response"])
def test_unknown_envelope_member_rejected(kind):
    document = load_artifact("semantic-vectors.json")["fixtures"][kind]
    document["execution_override"] = True
    with pytest.raises(ContractError):
        validate_structure(document, kind)


def test_compatibility_import_does_not_import_runtime_or_mutate_environment():
    root = Path(__file__).resolve().parents[1]
    code = (
        "import os,sys; sys.path.insert(0,sys.argv[1]); before=dict(os.environ); "
        "import quanttrade_compat; "
        "assert before==dict(os.environ); "
        "assert not any(n=='tradingagents' or n.startswith('tradingagents.') "
        "or n=='dotenv' or n.startswith('langgraph') or n.startswith('langchain') "
        "for n in sys.modules); quanttrade_compat.verify_snapshot()"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", code, str(root)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""


def test_normal_default_config_is_unchanged_by_compatibility_import():
    root = Path(__file__).resolve().parents[1]
    code = (
        "import sys,copy; sys.path.insert(0,sys.argv[1]); "
        "from tradingagents.default_config import DEFAULT_CONFIG; "
        "before=copy.deepcopy(DEFAULT_CONFIG); import quanttrade_compat; "
        "assert before==DEFAULT_CONFIG; "
        "assert DEFAULT_CONFIG['data_vendors']['core_stock_apis']=='yfinance'"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", code, str(root)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def test_submicrosecond_evidence_after_cutoff_is_rejected():
    with pytest.raises(ContractError):
        validate_time_order("2026-09-15T14:30:00.0000002Z", None, "2026-09-15T14:30:00.0000001Z")
    validate_time_order("2026-09-15T14:30:00Z", None, "2026-09-15T14:30:00.1Z")


def test_missing_trusted_build_metadata_is_incompatible():
    fixtures = load_artifact("semantic-vectors.json")["fixtures"]
    with pytest.raises(ContractError) as caught:
        validate_deployment(
            fixtures["request"]["engine_policy"], None, fixtures["runtime_manifest"]
        )
    assert caught.value.status == "INCOMPATIBLE"


@pytest.mark.parametrize(
    "mutation",
    [
        ("node_name", "different_node"),
        ("tool_name", "different_tool"),
        ("evidence_refs", ["ev-news-1"]),
    ],
)
def test_audit_record_mismatch_rejected_with_valid_response_hash(mutation):
    fixtures = load_artifact("semantic-vectors.json")["fixtures"]
    field, value = mutation
    record_key = "prompt_records" if field == "node_name" else "tool_calls"
    fixtures["response"]["provenance"][record_key][0][field] = value
    fixtures["response"]["integrity"]["response_sha256"] = self_hash(
        fixtures["response"], "response"
    )
    with pytest.raises(ContractError):
        validate_fixture_set(fixtures)
