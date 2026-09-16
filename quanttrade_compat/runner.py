"""One-shot Protocol 1.2 stdin/stdout runner for the isolated mock sidecar."""

from __future__ import annotations

import copy
import os
import sys
import time
from datetime import datetime, timezone

from .audit import AuditCapture
from .canonical import hash_json, model_projection, self_hash
from .contract import parse_correlatable_request, validate_structure
from .deployment import DeploymentMetadata, load_deployment_metadata
from .errors import ContractError, TransportError
from .validation import validate_deployment, validate_response

# This must happen before importing the two modules that load TradingAgents.
# Normal CLI/library imports remain unchanged because only this entry point sets it.
_previous_dotenv_opt_out = os.environ.get("TRADINGAGENTS_DISABLE_DOTENV")
os.environ["TRADINGAGENTS_DISABLE_DOTENV"] = "1"

from .advisory_graph import run_mock_graph  # noqa: E402
from .policies import (  # noqa: E402
    EVIDENCE_POLICY,
    PROMPT_BUNDLE,
    REDACTION_POLICY,
    validate_supported_policy_identity,
)

if _previous_dotenv_opt_out is None:
    os.environ.pop("TRADINGAGENTS_DISABLE_DOTENV", None)
else:
    os.environ["TRADINGAGENTS_DISABLE_DOTENV"] = _previous_dotenv_opt_out

_ZERO_SHA256 = "sha256:" + "0" * 64
_ZERO_COMMIT = "0" * 40


def _timestamp() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _engine_provenance(request: dict, deployment: DeploymentMetadata | None) -> dict:
    if deployment is not None:
        build = deployment.build_manifest
        return {
            key: copy.deepcopy(value) for key, value in build.items() if key != "manifest_version"
        } | {"build_manifest_sha256": hash_json(build)}
    return {
        "engine_name": "tradingagents",
        "repository": "https://github.com/asassn/QuantTrade-TradingAgents",
        "commit": _ZERO_COMMIT,
        "package_version": "unavailable",
        "runtime_sha256": _ZERO_SHA256,
        "build_manifest_sha256": _ZERO_SHA256,
    }


def _model_provenance(request: dict) -> dict:
    engine = request.get("engine_policy")
    if isinstance(engine, dict):
        required = {
            "provider",
            "requested_model",
            "resolved_model",
            "model_topology",
            "model_role_bindings",
        }
        try:
            validate_structure(request, "request")
            structurally_valid = True
        except ContractError:
            structurally_valid = False
        if structurally_valid and required <= set(engine):
            try:
                configuration_sha256 = hash_json(model_projection(engine))
            except ContractError:
                configuration_sha256 = _ZERO_SHA256
            return {
                "provider": engine["provider"],
                "requested_model": engine["requested_model"],
                "resolved_model": engine["resolved_model"],
                "provider_fingerprint": None,
                "configuration_sha256": configuration_sha256,
                "model_topology": engine["model_topology"],
                "model_role_bindings": copy.deepcopy(engine["model_role_bindings"]),
            }
    return {
        "provider": "unavailable",
        "requested_model": "unavailable",
        "resolved_model": None,
        "provider_fingerprint": None,
        "configuration_sha256": _ZERO_SHA256,
        "model_topology": "single",
        "model_role_bindings": {
            "quick": "authoritative_model",
            "deep": "authoritative_model",
        },
    }


def _base_response(
    request: dict,
    *,
    deployment: DeploymentMetadata | None,
    audit: AuditCapture | None,
    started_at: str,
    completed_at: str,
    duration_ms: int,
) -> dict:
    analysis_policy = request.get("analysis_policy", {})

    def digest_or_zero(name):
        value = analysis_policy.get(name)
        return (
            value
            if isinstance(value, str) and value.startswith("sha256:") and len(value) == 71
            else _ZERO_SHA256
        )

    artifacts = list(audit.artifacts) if audit else []
    prompt_records = list(audit.prompt_records) if audit else []
    tool_calls = list(audit.tool_calls) if audit else []
    return {
        "protocol_version": "1.2",
        "request_id": request["request_id"],
        "logical_run_id": request["logical_run_id"],
        "attempt": copy.deepcopy(request["attempt"]),
        "evidence_bundle_id": request["evidence_bundle"]["bundle_id"],
        "request_sha256": request["integrity"]["request_sha256"],
        "status": "REVIEW",
        "advisory": {
            "rating": "REVIEW",
            "final_narrative": "No advisory was accepted.",
            "risk_commentary": (
                "LLM risk analysis is commentary only; QuantTrade deterministic risk remains authoritative."
            ),
            "reports": {},
            "evidence_refs": [],
            "warnings": [],
            "trade_authorization": False,
            "execution_permitted": False,
        },
        "provenance": {
            "engine": _engine_provenance(request, deployment),
            "model": _model_provenance(request),
            "analysis_policy_sha256": digest_or_zero("policy_sha256"),
            "evidence_policy_sha256": digest_or_zero("evidence_policy_sha256"),
            "prompt_bundle_sha256": digest_or_zero("prompt_bundle_sha256"),
            "prompt_records": prompt_records,
            "tool_calls": tool_calls,
            "external_data_call_count": 0,
        },
        "runtime": {
            "started_at": started_at,
            "completed_at": completed_at,
            "duration_ms": duration_ms,
            "token_usage": {
                "input_tokens": None,
                "output_tokens": None,
                "total_tokens": None,
            },
        },
        "audit": {
            "format_version": "1.1",
            "redaction_policy_version": REDACTION_POLICY["policy_version"],
            "redaction_policy_sha256": hash_json(REDACTION_POLICY),
            "artifacts": artifacts,
        },
        "error": None,
        "integrity": {"response_sha256": _ZERO_SHA256},
    }


def _finalize(response: dict) -> dict:
    response["integrity"]["response_sha256"] = self_hash(response, "response")
    validate_structure(response, "response")
    return response


def _failure_response(
    request: dict,
    error: ContractError,
    *,
    deployment: DeploymentMetadata | None,
    audit: AuditCapture | None,
    started_at: str,
    completed_at: str,
    duration_ms: int,
) -> dict:
    status = (
        error.status
        if error.status
        in {
            "REVIEW",
            "FAILED",
            "TIMED_OUT",
            "INCOMPATIBLE",
            "PROTOCOL_VIOLATION",
            "POLICY_VIOLATION",
        }
        else "FAILED"
    )
    response = _base_response(
        request,
        deployment=deployment,
        audit=audit,
        started_at=started_at,
        completed_at=completed_at,
        duration_ms=duration_ms,
    )
    response["status"] = status
    response["advisory"]["warnings"] = [str(error)]
    response["error"] = {
        "code": status,
        "message": str(error),
        "retryable": status in {"FAILED", "TIMED_OUT"},
    }
    return _finalize(response)


def _completed_response(
    request: dict,
    result,
    deployment: DeploymentMetadata,
    *,
    started_at: str,
    completed_at: str,
    duration_ms: int,
) -> dict:
    response = _base_response(
        request,
        deployment=deployment,
        audit=result.audit,
        started_at=started_at,
        completed_at=completed_at,
        duration_ms=duration_ms,
    )
    state = result.final_state
    report_map = {
        "market_report": state.get("market_report", ""),
        "sentiment_report": state.get("sentiment_report", ""),
        "news_report": state.get("news_report", ""),
        "fundamentals_report": state.get("fundamentals_report", ""),
        "investment_debate": state.get("investment_debate_state", {}).get("history", ""),
        "research_plan": state.get("investment_plan", ""),
        "trader_proposal": state.get("trader_investment_plan", ""),
        "risk_debate": state.get("risk_debate_state", {}).get("history", ""),
        "portfolio_decision": state.get("final_trade_decision", ""),
    }
    evidence_refs = []
    for record in result.audit.tool_calls:
        for evidence_ref in record["evidence_refs"]:
            if evidence_ref not in evidence_refs:
                evidence_refs.append(evidence_ref)
    warnings = []
    if "sentiment" in request["analysis_policy"]["selected_analysts"]:
        warnings.append("SOCIAL_EVIDENCE_OMITTED")
    response["status"] = "COMPLETED"
    response["advisory"] = {
        "rating": result.rating,
        "final_narrative": state["final_trade_decision"],
        "risk_commentary": (
            "TradingAgents risk debate is commentary only; QuantTrade deterministic risk remains authoritative."
        ),
        "reports": {key: value for key, value in report_map.items() if value},
        "evidence_refs": evidence_refs,
        "warnings": warnings,
        "trade_authorization": False,
        "execution_permitted": False,
    }
    return _finalize(response)


def execute_correlated(
    request: dict,
    deployment: DeploymentMetadata,
    *,
    started_at: str | None = None,
) -> dict:
    started_at = started_at or _timestamp()
    started = time.monotonic()
    audit = None
    try:
        validate_structure(request, "request")
        validate_supported_policy_identity(request)
        validate_deployment(
            request["engine_policy"],
            deployment.build_manifest,
            deployment.runtime_manifest,
        )
        audit = AuditCapture(
            request_sha256=request["integrity"]["request_sha256"],
            logical_run_id=request["logical_run_id"],
            max_context_bytes=request["analysis_policy"]["max_context_bytes"],
        )
        result = run_mock_graph(
            request,
            evidence_policy=EVIDENCE_POLICY,
            prompt_bundle=PROMPT_BUNDLE,
            audit=audit,
            metadata_artifacts=(
                ("engine_manifest", deployment.build_manifest),
                ("runtime_manifest", deployment.runtime_manifest),
            ),
        )
        completed_at = _timestamp()
        duration_ms = max(0, int((time.monotonic() - started) * 1000))
        response = _completed_response(
            request,
            result,
            deployment,
            started_at=started_at,
            completed_at=completed_at,
            duration_ms=duration_ms,
        )
        validate_response(
            response,
            request,
            build_manifest=deployment.build_manifest,
            runtime_manifest=deployment.runtime_manifest,
            evidence_policy=EVIDENCE_POLICY,
            prompt_bundle=PROMPT_BUNDLE,
            redaction_policy=REDACTION_POLICY,
        )
        return response
    except ContractError as error:
        return _failure_response(
            request,
            error,
            deployment=deployment,
            audit=audit,
            started_at=started_at,
            completed_at=_timestamp(),
            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
        )
    except Exception:
        return _failure_response(
            request,
            ContractError("Sidecar execution failed", "FAILED"),
            deployment=deployment,
            audit=audit,
            started_at=started_at,
            completed_at=_timestamp(),
            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
        )


def run_once(content: bytes, deployment: DeploymentMetadata) -> bytes:
    request = parse_correlatable_request(content)
    try:
        response = execute_correlated(request, deployment)
    except ContractError as error:
        # Correlation was already schema-valid, so even an early envelope error
        # can return a safe protocol document.
        now = _timestamp()
        response = _failure_response(
            request,
            error,
            deployment=deployment,
            audit=None,
            started_at=now,
            completed_at=now,
            duration_ms=0,
        )
    from .canonical import canonical_bytes

    return canonical_bytes(response)


def main() -> int:
    content = sys.stdin.buffer.read()
    try:
        request = parse_correlatable_request(content)
    except TransportError:
        sys.stderr.write("Uncorrelatable protocol input\n")
        return 2

    deployment = None
    try:
        deployment = load_deployment_metadata(
            os.environ["QUANTTRADE_ENGINE_BUILD_MANIFEST_PATH"],
            os.environ["QUANTTRADE_RUNTIME_MANIFEST_PATH"],
        )
        response = execute_correlated(request, deployment)
    except (KeyError, ContractError) as error:
        now = _timestamp()
        contract_error = (
            error
            if isinstance(error, ContractError)
            else ContractError("Deployment metadata unavailable", "INCOMPATIBLE")
        )
        response = _failure_response(
            request,
            contract_error,
            deployment=deployment,
            audit=None,
            started_at=now,
            completed_at=now,
            duration_ms=0,
        )
    from .canonical import canonical_bytes

    sys.stdout.buffer.write(canonical_bytes(response))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
