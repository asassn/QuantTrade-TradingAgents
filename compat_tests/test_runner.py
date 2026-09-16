"""Stage 2E one-shot Protocol 1.2 transport and response tests."""

import copy
import os
import subprocess
import sys

import pytest

from quanttrade_compat import load_artifact
from quanttrade_compat.canonical import (
    canonical_bytes,
    hash_json,
    logical_run_projection,
    parse_json,
    self_hash,
)
from quanttrade_compat.deployment import DeploymentMetadata, current_runtime_manifest
from quanttrade_compat.policies import EVIDENCE_POLICY, PROMPT_BUNDLE, REDACTION_POLICY
from quanttrade_compat.runner import execute_correlated, run_once
from quanttrade_compat.validation import validate_response


def _rehash_request(request):
    request["analysis_policy"]["policy_sha256"] = self_hash(
        request["analysis_policy"], "analysis_policy"
    )
    request["logical_run_id"] = hash_json(logical_run_projection(request))
    request["integrity"]["request_sha256"] = self_hash(request, "request")


@pytest.fixture
def supported():
    fixtures = copy.deepcopy(load_artifact("semantic-vectors.json")["fixtures"])
    request = fixtures["request"]
    runtime_manifest = current_runtime_manifest()
    build_manifest = {
        "manifest_version": "1.0",
        "engine_name": "tradingagents",
        "repository": "https://github.com/asassn/QuantTrade-TradingAgents",
        "commit": "1" * 40,
        "package_version": "0.4.0",
        "runtime_sha256": hash_json(runtime_manifest),
    }
    request["engine_policy"].update(
        {
            "commit": build_manifest["commit"],
            "runtime_sha256": build_manifest["runtime_sha256"],
            "build_manifest_sha256": hash_json(build_manifest),
        }
    )
    request["analysis_policy"].update(
        {
            "evidence_policy_version": EVIDENCE_POLICY["policy_version"],
            "evidence_policy_sha256": hash_json(EVIDENCE_POLICY),
            "prompt_bundle_version": PROMPT_BUNDLE["bundle_version"],
            "prompt_bundle_sha256": hash_json(PROMPT_BUNDLE),
        }
    )
    _rehash_request(request)
    return request, DeploymentMetadata(build_manifest, runtime_manifest)


def _validate_completed(response, request, deployment):
    validate_response(
        response,
        request,
        build_manifest=deployment.build_manifest,
        runtime_manifest=deployment.runtime_manifest,
        evidence_policy=EVIDENCE_POLICY,
        prompt_bundle=PROMPT_BUNDLE,
        redaction_policy=REDACTION_POLICY,
    )


def _write_deployment(tmp_path, deployment):
    build_path = tmp_path / "build.json"
    runtime_path = tmp_path / "runtime.json"
    build_path.write_bytes(canonical_bytes(deployment.build_manifest))
    runtime_path.write_bytes(canonical_bytes(deployment.runtime_manifest))
    return build_path, runtime_path


def _subprocess(content, tmp_path, deployment=None, env_updates=None):
    env = os.environ.copy()
    env.pop("QUANTTRADE_ENGINE_BUILD_MANIFEST_PATH", None)
    env.pop("QUANTTRADE_RUNTIME_MANIFEST_PATH", None)
    if deployment is not None:
        build_path, runtime_path = _write_deployment(tmp_path, deployment)
        env["QUANTTRADE_ENGINE_BUILD_MANIFEST_PATH"] = str(build_path)
        env["QUANTTRADE_RUNTIME_MANIFEST_PATH"] = str(runtime_path)
    env.update(env_updates or {})
    return subprocess.run(
        [sys.executable, "-m", "quanttrade_compat.runner"],
        input=content,
        capture_output=True,
        env=env,
        check=False,
    )


def test_run_once_emits_canonical_valid_completed_response(supported):
    request, deployment = supported
    output = run_once(canonical_bytes(request), deployment)
    response = parse_json(output)

    assert output == canonical_bytes(response)
    assert response["status"] == "COMPLETED"
    assert response["advisory"]["rating"] == "Hold"
    assert response["advisory"]["trade_authorization"] is False
    assert response["advisory"]["execution_permitted"] is False
    assert response["provenance"]["external_data_call_count"] == 0
    assert response["audit"]["format_version"] == "1.1"
    assert len(response["audit"]["artifacts"]) == 31
    _validate_completed(response, request, deployment)


def test_entry_point_stdout_is_exactly_one_protocol_document(supported, tmp_path):
    request, deployment = supported
    secret = "must-not-cross-sidecar-boundary"
    completed = _subprocess(
        canonical_bytes(request),
        tmp_path,
        deployment,
        {"UNRELATED_SECRET": secret},
    )

    assert completed.returncode == 0
    response = parse_json(completed.stdout)
    assert completed.stdout == canonical_bytes(response)
    assert response["status"] == "COMPLETED"
    assert secret.encode() not in completed.stdout
    assert secret.encode() not in completed.stderr
    _validate_completed(response, request, deployment)


@pytest.mark.parametrize("content", [b"", b"{", b"{}", b"{}{}", b"\xff"])
def test_uncorrelatable_input_exits_nonzero_with_empty_stdout(content, tmp_path):
    completed = _subprocess(content, tmp_path)
    assert completed.returncode != 0
    assert completed.stdout == b""
    assert completed.stderr.endswith(b"Uncorrelatable protocol input\n")


def test_correlatable_invalid_envelope_returns_protocol_violation(supported):
    request, deployment = supported
    del request["engine_policy"]
    response = parse_json(run_once(canonical_bytes(request), deployment))
    assert response["status"] == "PROTOCOL_VIOLATION"
    assert response["advisory"]["rating"] == "REVIEW"
    assert response["error"]["retryable"] is False
    assert response["advisory"]["trade_authorization"] is False


def test_unsupported_pinned_policy_returns_incompatible(supported):
    request, deployment = supported
    request["analysis_policy"]["prompt_bundle_version"] = "unknown-bundle"
    _rehash_request(request)
    response = execute_correlated(request, deployment)
    assert response["status"] == "INCOMPATIBLE"
    assert response["advisory"]["rating"] == "REVIEW"


def test_deployment_mismatch_returns_incompatible_with_actual_provenance(supported):
    request, deployment = supported
    request["engine_policy"]["commit"] = "2" * 40
    _rehash_request(request)
    response = execute_correlated(request, deployment)
    assert response["status"] == "INCOMPATIBLE"
    assert response["provenance"]["engine"]["commit"] == "1" * 40
    assert response["advisory"]["rating"] == "REVIEW"


def test_context_overflow_returns_review_without_completed_advisory(supported):
    request, deployment = supported
    request["analysis_policy"]["max_context_bytes"] = 1
    _rehash_request(request)
    response = execute_correlated(request, deployment)
    assert response["status"] == "REVIEW"
    assert response["advisory"]["rating"] == "REVIEW"
    assert response["advisory"]["warnings"] == ["CONTEXT_LIMIT_EXCEEDED"]
    assert response["advisory"]["trade_authorization"] is False


def test_missing_deployment_metadata_returns_correlated_incompatible_response(supported, tmp_path):
    request, _deployment = supported
    completed = _subprocess(canonical_bytes(request), tmp_path)
    assert completed.returncode == 0
    response = parse_json(completed.stdout)
    assert response["status"] == "INCOMPATIBLE"
    assert response["advisory"]["rating"] == "REVIEW"
    assert response["provenance"]["engine"]["commit"] == "0" * 40
