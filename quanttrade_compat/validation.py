"""Protocol semantic validation only: no tools, agents, providers, or runners."""

import re

from .canonical import (
    artifact_id,
    canonical_bytes,
    hash_json,
    logical_run_projection,
    model_projection,
    parse_json,
    self_hash,
    sha256_bytes,
)
from .contract import validate_definition, validate_structure
from .errors import ContractError, require

FORBIDDEN_FIELDS = frozenset(
    {
        "hidden_chain_of_thought",
        "hidden_reasoning",
        "encrypted_reasoning",
        "provider_internal_deliberation",
        "credentials",
        "authentication_headers",
        "environment_dumps",
    }
)
PAYLOAD_DEFINITIONS = {
    "engine_manifest": "engineBuildManifest",
    "runtime_manifest": "runtimeManifest",
    "prompt_template": "promptTemplateDefinition",
    "rendered_prompt": "renderedPrompt",
    "tool_input": "toolInput",
    "tool_output": "toolOutput",
    "model_response": "modelResponse",
}
PROMPT_REFS = {
    "template_artifact_id": "prompt_template",
    "rendered_prompt_artifact_id": "rendered_prompt",
    "visible_response_artifact_id": "model_response",
}


def validate_time_order(observed_at, effective_at, evidence_cutoff):
    for timestamp in (observed_at, evidence_cutoff):
        validate_definition(timestamp, "utcTimestamp")
    # Normalized UTC values without the final Z sort chronologically, including
    # arbitrarily precise fractions. datetime would silently truncate >6 digits.
    require(observed_at[:-1] <= evidence_cutoff[:-1], "Evidence observed after cutoff")
    if effective_at is not None:
        validate_definition(effective_at, "utcTimestamp")
        require(effective_at[:-1] <= observed_at[:-1], "Evidence effective after observation")


def validate_runtime_order(distributions):
    names = [re.sub(r"[-_.]+", "-", entry["name"]).lower() for entry in distributions]
    require(
        names == [entry["name"] for entry in distributions]
        and len(set(names)) == len(names)
        and distributions
        == sorted(distributions, key=lambda entry: (entry["name"], entry["version"])),
        "Noncanonical runtime distributions",
        "INCOMPATIBLE",
    )


def validate_deployment(expected, actual_build, actual_runtime):
    try:
        validate_definition(actual_build, "engineBuildManifest")
        validate_definition(actual_runtime, "runtimeManifest")
    except ContractError:
        raise ContractError("Missing or malformed deployment metadata", "INCOMPATIBLE") from None
    validate_runtime_order(actual_runtime["distributions"])
    require(
        all(
            actual_build[key] == expected[key]
            for key in (
                "engine_name",
                "repository",
                "commit",
                "package_version",
                "runtime_sha256",
            )
        )
        and hash_json(actual_build) == expected["build_manifest_sha256"]
        and hash_json(actual_runtime) == expected["runtime_sha256"],
        "Deployment provenance mismatch",
        "INCOMPATIBLE",
    )


def validate_policy_digest(artifact, expected_sha256, definition=None):
    if definition is not None:
        validate_definition(artifact, definition)
    require(hash_json(artifact) == expected_sha256, "Policy digest mismatch", "INCOMPATIBLE")


def validate_logical_identity(request, expected_sha256=None):
    expected = request["logical_run_id"] if expected_sha256 is None else expected_sha256
    require(hash_json(logical_run_projection(request)) == expected, "Logical-run identity mismatch")


def validate_single_model(authoritative, quick, deep):
    require(
        authoritative == quick == deep
        and authoritative["model_topology"] == "single"
        and authoritative["model_role_bindings"]
        == {
            "quick": "authoritative_model",
            "deep": "authoritative_model",
        },
        "Multiple model configurations",
        "INCOMPATIBLE",
    )


def validate_artifact_integrity(artifact):
    require(
        len(artifact["content"].encode("utf-8")) == artifact["byte_length"]
        and sha256_bytes(artifact["content"].encode("utf-8")) == artifact["content_sha256"],
        "Artifact byte length/digest mismatch",
    )


def validate_artifact_sequence(sequences):
    require(sequences == list(range(len(sequences))), "Noncontiguous artifact sequence")


def validate_artifact_identity(protocol_version, request_sha256, artifact):
    require(
        artifact.get("artifact_id") == artifact_id(protocol_version, request_sha256, artifact),
        "Artifact identity mismatch",
    )


def validate_artifact_identities(protocol_version, request_sha256, artifacts):
    for artifact in artifacts:
        validate_artifact_identity(protocol_version, request_sha256, artifact)
    validate_artifact_uniqueness([artifact.get("artifact_id") for artifact in artifacts])


def validate_artifact_uniqueness(artifact_ids):
    require(len(set(artifact_ids)) == len(artifact_ids), "Duplicate artifact identity")


def validate_artifact_references(artifacts, references):
    for reference in references:
        matches = [
            artifact
            for artifact in artifacts
            if artifact.get("artifact_id") == reference["artifact_id"]
        ]
        require(
            len(matches) == 1
            and matches[0]["kind"] == reference["kind"]
            and matches[0]["interaction_id"] == reference["interaction_id"]
            and matches[0]["node_name"] == reference["node_name"],
            "Missing or ambiguous audit artifact reference",
            "REVIEW",
        )


def rendered_prompt_byte_length(rendered_prompt):
    """Measure the complete RenderedPromptV1, excluding its audit wrapper."""
    validate_definition(rendered_prompt, "renderedPrompt")
    return len(canonical_bytes(rendered_prompt))


def validate_context_measure(rendered_prompt, expected_byte_length):
    require(
        rendered_prompt_byte_length(rendered_prompt) == expected_byte_length,
        "Rendered prompt byte-length mismatch",
    )


def validate_context_limit(rendered_prompts, max_context_bytes, status=None):
    """Apply Protocol 1.2's independent per-model-interaction byte limit."""
    require(
        isinstance(max_context_bytes, int)
        and not isinstance(max_context_bytes, bool)
        and max_context_bytes > 0,
        "Invalid context limit",
    )
    overflow = any(
        rendered_prompt_byte_length(rendered_prompt) > max_context_bytes
        for rendered_prompt in rendered_prompts
    )
    if overflow and status == "COMPLETED":
        raise ContractError("Completed response exceeds context limit")
    require(not overflow, "CONTEXT_LIMIT_EXCEEDED", "REVIEW")


def validate_artifact_limits(sizes):
    """Validate (UTF-8 byte length, occurrence count) pairs without allocating content."""
    sizes = list(sizes)
    require(
        all(0 <= size <= 262144 and count >= 0 for size, count in sizes)
        and sum(count for size, count in sizes) <= 256
        and sum(size * count for size, count in sizes) <= 8388608,
        "AUDIT_LIMIT_EXCEEDED",
        "REVIEW",
    )


def validate_audit_coverage(
    executed_interactions,
    recorded_interactions,
    executed_tool_calls,
    recorded_tool_calls,
    artifact_count,
):
    require(
        executed_interactions == recorded_interactions
        and executed_tool_calls == recorded_tool_calls
        and artifact_count > 0,
        "Incomplete audit coverage",
        "REVIEW",
    )


def validate_sanitized_status(redaction_statuses, status):
    require(
        "sanitized" not in redaction_statuses or status == "POLICY_VIOLATION",
        "Sanitized capture cannot complete",
        "POLICY_VIOLATION",
    )


def validate_capture_fields(captured_fields, forbidden_fields=FORBIDDEN_FIELDS):
    forbidden = FORBIDDEN_FIELDS | frozenset(forbidden_fields)
    require(not set(captured_fields) & forbidden, "Forbidden capture field", "POLICY_VIOLATION")


def _validate_capture(value):
    """Reject forbidden named envelopes; never inspect provider SDK internals."""
    if isinstance(value, dict):
        validate_capture_fields(value.keys())
        for item in value.values():
            _validate_capture(item)
    elif isinstance(value, list):
        for item in value:
            _validate_capture(item)


def validate_payload_schema(payload, definition):
    _validate_capture(payload)
    validate_definition(payload, definition)


def validate_social_mode(
    retrieval_attempted, analyst_kinds, social_omission_present, limitation_disclosed
):
    require(
        not retrieval_attempted
        and set(analyst_kinds) <= {"news", "catalyst", "omission"}
        and social_omission_present
        and limitation_disclosed,
        "Social evidence policy violation",
        "POLICY_VIOLATION",
    )


def validate_instrument_identity(authoritative, actual):
    require(authoritative == actual, "Instrument identity remapped", "POLICY_VIOLATION")


def validate_completion_state(externally_terminated):
    """A document from an externally terminated attempt cannot be accepted.

    This is a pure validation gate. It launches/kills no process and emits nothing.
    QuantTrade, not this package, owns the hard timer and synthesized audit record.
    """
    require(not externally_terminated, "Parent deadline terminated attempt", "TIMED_OUT")


def validate_template_separation(template_sha256, rendered_sha256):
    require(template_sha256 != rendered_sha256, "Template/rendered artifact conflation")


def validate_request(request, *, evidence_policy, prompt_bundle):
    """Validate a request with explicit pinned policy definitions, never fixture defaults."""
    validate_structure(request, "request")
    bundle = request["evidence_bundle"]
    policy = request["analysis_policy"]
    require(
        self_hash(request, "request") == request["integrity"]["request_sha256"],
        "Request digest mismatch",
    )
    require(self_hash(bundle, "bundle") == bundle["bundle_id"], "Bundle digest mismatch")
    require(
        self_hash(policy, "analysis_policy") == policy["policy_sha256"],
        "Analysis policy digest mismatch",
    )
    validate_policy_digest(
        evidence_policy, policy["evidence_policy_sha256"], "evidencePolicyDefinition"
    )
    validate_policy_digest(prompt_bundle, policy["prompt_bundle_sha256"], "promptBundleDefinition")
    require(
        evidence_policy["policy_version"] == policy["evidence_policy_version"]
        and prompt_bundle["bundle_version"] == policy["prompt_bundle_version"],
        "Policy version mismatch",
        "INCOMPATIBLE",
    )
    require(
        all(
            set(kinds) <= set(evidence_policy["allowed_kinds"])
            for kinds in evidence_policy["analyst_kind_bindings"].values()
        ),
        "Evidence policy binding exceeds allowed kinds",
        "INCOMPATIBLE",
    )
    validate_logical_identity(request)
    ids = [item["evidence_id"] for item in bundle["items"]]
    require(len(set(ids)) == len(ids), "Duplicate evidence identity")
    for item in bundle["items"]:
        validate_time_order(item["observed_at"], item["effective_at"], bundle["evidence_cutoff"])
        require(
            item["kind"] in evidence_policy["allowed_kinds"],
            "Evidence kind outside policy",
            "POLICY_VIOLATION",
        )
    require(
        len(bundle["items"]) <= policy["max_evidence_items"],
        "Evidence item count exceeds request policy",
        "REVIEW",
    )
    if "sentiment" in policy["selected_analysts"]:
        omission = any(
            item["kind"] == "omission"
            and item["facts"].get("evidence_domain", {}).get("value") == "social"
            for item in bundle["items"]
        )
        validate_social_mode(
            False, evidence_policy["analyst_kind_bindings"]["sentiment"], omission, True
        )


def _audit_references(provenance):
    refs = []
    for record in provenance["prompt_records"]:
        refs.extend(
            {
                "artifact_id": record[key],
                "kind": kind,
                "interaction_id": record["interaction_id"],
                "node_name": record["node_name"],
            }
            for key, kind in PROMPT_REFS.items()
        )
    prompt_nodes = {
        record["interaction_id"]: record["node_name"] for record in provenance["prompt_records"]
    }
    for record in provenance["tool_calls"]:
        context = {
            "interaction_id": record["interaction_id"],
            "node_name": prompt_nodes.get(record["interaction_id"]),
        }
        refs.extend(
            [
                {
                    "artifact_id": record["input_artifact_id"],
                    "kind": "tool_input",
                    **context,
                },
                {
                    "artifact_id": record["output_artifact_id"],
                    "kind": "tool_output",
                    **context,
                },
            ]
        )
    return refs


def validate_response(
    response,
    request,
    *,
    build_manifest,
    runtime_manifest,
    evidence_policy,
    prompt_bundle,
    redaction_policy,
):
    """Validate structural, integrity, provenance and audit relationships.

    Build/runtime inputs must come from trusted deployment context supplied by a
    future caller, not values invented from the request. No deployment is executed.
    """
    validate_request(request, evidence_policy=evidence_policy, prompt_bundle=prompt_bundle)
    validate_structure(response, "response")
    require(
        self_hash(response, "response") == response["integrity"]["response_sha256"],
        "Response digest mismatch",
    )
    for field in ("request_id", "logical_run_id", "attempt"):
        require(response[field] == request[field], "Response correlation mismatch")
    require(
        response["evidence_bundle_id"] == request["evidence_bundle"]["bundle_id"]
        and response["request_sha256"] == request["integrity"]["request_sha256"],
        "Response evidence/request mismatch",
    )
    engine = request["engine_policy"]
    provenance = response["provenance"]
    validate_deployment(engine, build_manifest, runtime_manifest)
    require(
        provenance["engine"]
        == {key: value for key, value in build_manifest.items() if key != "manifest_version"}
        | {"build_manifest_sha256": hash_json(build_manifest)},
        "Response engine provenance mismatch",
        "INCOMPATIBLE",
    )
    model = provenance["model"]
    require(
        all(
            model[key] == engine[key]
            for key in (
                "provider",
                "requested_model",
                "resolved_model",
                "model_topology",
                "model_role_bindings",
            )
        )
        and model["configuration_sha256"] == hash_json(model_projection(engine)),
        "Response model provenance mismatch",
        "INCOMPATIBLE",
    )
    for field in ("analysis_policy_sha256", "evidence_policy_sha256", "prompt_bundle_sha256"):
        expected = request["analysis_policy"][
            "policy_sha256" if field == "analysis_policy_sha256" else field
        ]
        require(
            provenance[field] == expected, "Response policy provenance mismatch", "INCOMPATIBLE"
        )
    audit = response["audit"]
    validate_policy_digest(
        redaction_policy, audit["redaction_policy_sha256"], "redactionPolicyDefinition"
    )
    require(
        audit["redaction_policy_version"] == redaction_policy["policy_version"],
        "Redaction policy version mismatch",
        "INCOMPATIBLE",
    )
    artifacts = audit["artifacts"]
    validate_artifact_limits(
        (len(artifact["content"].encode("utf-8")), 1) for artifact in artifacts
    )
    validate_artifact_sequence([artifact["sequence"] for artifact in artifacts])
    validate_artifact_identities(
        response["protocol_version"], response["request_sha256"], artifacts
    )
    validate_sanitized_status(
        [artifact["redaction_status"] for artifact in artifacts], response["status"]
    )
    for artifact in artifacts:
        validate_artifact_integrity(artifact)
        if artifact["media_type"] == "application/json":
            payload = parse_json(artifact["content"])
            require(
                canonical_bytes(payload).decode("utf-8") == artifact["content"],
                "Artifact content is not canonical JSON",
            )
            validate_payload_schema(payload, PAYLOAD_DEFINITIONS[artifact["kind"]])
            if "node_name" in payload:
                require(payload["node_name"] == artifact["node_name"], "Artifact node mismatch")
    if response["status"] == "COMPLETED":
        validate_artifact_references(artifacts, _audit_references(provenance))
        interactions = [record["interaction_id"] for record in provenance["prompt_records"]]
        require(len(set(interactions)) == len(interactions), "Duplicate model interaction")
        require(
            all(record["interaction_id"] in interactions for record in provenance["tool_calls"]),
            "Tool interaction lacks a model record",
            "REVIEW",
        )
        by_id = {artifact["artifact_id"]: artifact for artifact in artifacts}
        require(
            any(
                artifact["kind"] == "engine_manifest"
                and artifact["content_sha256"] == hash_json(build_manifest)
                for artifact in artifacts
            )
            and any(
                artifact["kind"] == "runtime_manifest"
                and artifact["content_sha256"] == hash_json(runtime_manifest)
                for artifact in artifacts
            ),
            "Completed response missing typed manifest artifacts",
            "REVIEW",
        )
        rendered_prompts = []
        for record in provenance["prompt_records"]:
            template_artifact = by_id[record["template_artifact_id"]]
            rendered_artifact = by_id[record["rendered_prompt_artifact_id"]]
            template = parse_json(template_artifact["content"])
            rendered = parse_json(rendered_artifact["content"])
            rendered_prompts.append(rendered)
            validate_template_separation(
                template_artifact["content_sha256"], rendered_artifact["content_sha256"]
            )
            require(
                template["node_name"] == rendered["node_name"] == record["node_name"],
                "Prompt record node mismatch",
            )
            require(
                any(
                    entry
                    == {
                        "template_id": template["template_id"],
                        "template_version": template["template_version"],
                        "node_name": template["node_name"],
                        "template_artifact_sha256": template_artifact["content_sha256"],
                    }
                    for entry in prompt_bundle["templates"]
                ),
                "Unpinned prompt template",
                "INCOMPATIBLE",
            )
        validate_context_limit(
            rendered_prompts,
            request["analysis_policy"]["max_context_bytes"],
            response["status"],
        )
        for record in provenance["tool_calls"]:
            tool_input = parse_json(by_id[record["input_artifact_id"]]["content"])
            require(tool_input["tool_name"] == record["tool_name"], "Tool audit name mismatch")
            output = by_id[record["output_artifact_id"]]
            if output["media_type"] == "application/json":
                tool_output = parse_json(output["content"])
                require(
                    tool_output["evidence_refs"] == record["evidence_refs"],
                    "Tool audit evidence mismatch",
                    "REVIEW",
                )
        require(bool(interactions), "Completed response missing model audit", "REVIEW")
    else:
        # Failure audits may be incomplete, but every reference actually present
        # must resolve; stable engine digests are not occurrence references.
        validate_artifact_references(artifacts, _audit_references(provenance))
    evidence_ids = {item["evidence_id"] for item in request["evidence_bundle"]["items"]}
    all_refs = list(response["advisory"]["evidence_refs"])
    for record in provenance["tool_calls"]:
        all_refs.extend(record["evidence_refs"])
    require(set(all_refs) <= evidence_ids, "Unknown evidence reference", "REVIEW")
    runtime = response["runtime"]
    validate_time_order(runtime["started_at"], None, runtime["completed_at"])


def validate_fixture_set(fixtures):
    validate_response(
        fixtures["response"],
        fixtures["request"],
        build_manifest=fixtures["engine_build_manifest"],
        runtime_manifest=fixtures["runtime_manifest"],
        evidence_policy=fixtures["evidence_policy"],
        prompt_bundle=fixtures["prompt_bundle"],
        redaction_policy=fixtures["redaction_policy"],
    )
    require(
        hash_json(model_projection(fixtures["request"]["engine_policy"]))
        == hash_json(fixtures["authoritative_model_configuration"]),
        "Fixture authoritative model configuration mismatch",
    )
