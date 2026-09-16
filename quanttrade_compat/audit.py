"""Protocol-shaped capture of visible mock-model and frozen-tool interactions."""

from __future__ import annotations

import copy
from dataclasses import dataclass

from .canonical import (
    artifact_id,
    canonical_bytes,
    hash_json,
    interaction_id,
    sha256_bytes,
)
from .errors import ContractError
from .validation import validate_context_limit, validate_definition

_MAX_ARTIFACTS = 256
_MAX_ARTIFACT_BYTES = 262144
_MAX_TOTAL_ARTIFACT_BYTES = 8388608


def schema_reference(schema: type) -> dict:
    return {
        "schema_id": f"{schema.__module__}.{schema.__name__}",
        "schema_sha256": hash_json(schema.model_json_schema()),
    }


def prompt_template_definition(
    node_name: str,
    roles: list[str],
    *,
    bound_tools: list[dict] | None = None,
    structured_response_schemas: list[dict] | None = None,
) -> dict:
    return {
        "artifact_version": "1.0",
        "template_id": f"quanttrade-{node_name}",
        "template_version": "1.0",
        "node_name": node_name,
        "messages": [
            {"role": role, "content": f"{{{{message_{index}_content}}}}"}
            for index, role in enumerate(roles)
        ],
        "bound_tools": copy.deepcopy(bound_tools or []),
        "structured_response_schemas": copy.deepcopy(structured_response_schemas or []),
    }


@dataclass(frozen=True)
class PendingInteraction:
    interaction_id: str
    node_name: str
    rendered_prompt: dict
    template: dict


class AuditCapture:
    """Collect only model-visible content; hidden/provider reasoning is never accepted."""

    def __init__(self, *, request_sha256: str, logical_run_id: str, max_context_bytes: int):
        self.request_sha256 = request_sha256
        self.logical_run_id = logical_run_id
        self.max_context_bytes = max_context_bytes
        self._invocations: dict[str, int] = {}
        self._artifacts: list[dict] = []
        self._prompt_records: list[dict] = []
        self._tool_calls: list[dict] = []

    @property
    def artifacts(self) -> tuple[dict, ...]:
        return self.wire_artifacts()

    @property
    def prompt_records(self) -> tuple[dict, ...]:
        return tuple(copy.deepcopy(self._prompt_records))

    @property
    def tool_calls(self) -> tuple[dict, ...]:
        return tuple(copy.deepcopy(self._tool_calls))

    def begin(
        self,
        *,
        node_name: str,
        messages: list[dict],
        bound_tools: list[dict] | None = None,
        structured_response_schemas: list[dict] | None = None,
    ) -> PendingInteraction:
        """Measure the complete rendered context before the mock model is invoked."""
        bound_tools = copy.deepcopy(bound_tools or [])
        structured_response_schemas = copy.deepcopy(structured_response_schemas or [])
        rendered = {
            "artifact_version": "1.0",
            "node_name": node_name,
            "messages": copy.deepcopy(messages),
            "bound_tools": bound_tools,
            "structured_response_schemas": structured_response_schemas,
        }
        validate_definition(rendered, "renderedPrompt")
        validate_context_limit([rendered], self.max_context_bytes)

        invocation_index = self._invocations.get(node_name, 0)
        self._invocations[node_name] = invocation_index + 1
        current_interaction_id = interaction_id(
            self.logical_run_id,
            node_name,
            invocation_index,
        )
        template = prompt_template_definition(
            node_name,
            [message["role"] for message in messages],
            bound_tools=bound_tools,
            structured_response_schemas=structured_response_schemas,
        )
        validate_definition(template, "promptTemplateDefinition")
        return PendingInteraction(current_interaction_id, node_name, rendered, template)

    def finish(
        self,
        pending: PendingInteraction,
        *,
        response_content: str,
        tool_name: str | None = None,
        tool_input: dict | None = None,
        tool_output: dict | None = None,
    ) -> None:
        visible_response = {
            "role": "assistant",
            "content": response_content,
            "tool_calls": [],
        }
        validate_definition(visible_response, "modelResponse")

        template = self._append_artifact(pending, "prompt_template", pending.template)
        rendered = self._append_artifact(pending, "rendered_prompt", pending.rendered_prompt)
        input_artifact = output_artifact = None
        if tool_name is not None:
            frozen_input = {"tool_name": tool_name, "arguments": tool_input or {}}
            validate_definition(frozen_input, "toolInput")
            validate_definition(tool_output, "toolOutput")
            input_artifact = self._append_artifact(pending, "tool_input", frozen_input)
            output_artifact = self._append_artifact(pending, "tool_output", tool_output)
        response = self._append_artifact(pending, "model_response", visible_response)

        self._prompt_records.append(
            {
                "interaction_id": pending.interaction_id,
                "node_name": pending.node_name,
                "template_artifact_id": template["artifact_id"],
                "rendered_prompt_artifact_id": rendered["artifact_id"],
                "visible_response_artifact_id": response["artifact_id"],
            }
        )
        if tool_name is not None:
            self._tool_calls.append(
                {
                    "tool_name": tool_name,
                    "data_plane": "frozen_evidence",
                    "evidence_refs": list(tool_output["evidence_refs"]),
                    "interaction_id": pending.interaction_id,
                    "input_artifact_id": input_artifact["artifact_id"],
                    "output_artifact_id": output_artifact["artifact_id"],
                }
            )

    def prompt_bundle_entries(self) -> tuple[dict, ...]:
        """Return stable template descriptors that QuantTrade can pin in requests."""
        entries: dict[str, dict] = {}
        for artifact in self._artifacts:
            if artifact["kind"] != "prompt_template":
                continue
            template = artifact["_payload"]
            entries[template["node_name"]] = {
                "template_id": template["template_id"],
                "template_version": template["template_version"],
                "node_name": template["node_name"],
                "template_artifact_sha256": artifact["content_sha256"],
            }
        return tuple(copy.deepcopy(entries[name]) for name in sorted(entries))

    def _append_artifact(self, pending: PendingInteraction, kind: str, payload: dict) -> dict:
        content_bytes = canonical_bytes(payload)
        if (
            len(self._artifacts) >= _MAX_ARTIFACTS
            or len(content_bytes) > _MAX_ARTIFACT_BYTES
            or sum(artifact["byte_length"] for artifact in self._artifacts) + len(content_bytes)
            > _MAX_TOTAL_ARTIFACT_BYTES
        ):
            raise ContractError("AUDIT_LIMIT_EXCEEDED", "REVIEW")
        artifact = {
            "sequence": len(self._artifacts),
            "interaction_id": pending.interaction_id,
            "node_name": pending.node_name,
            "kind": kind,
            "media_type": "application/json",
            "encoding": "utf-8",
            "content": content_bytes.decode("utf-8"),
            "byte_length": len(content_bytes),
            "content_sha256": sha256_bytes(content_bytes),
            "redaction_status": "none",
        }
        artifact["artifact_id"] = artifact_id("1.2", self.request_sha256, artifact)
        # Kept outside the wire representation for local template-manifest construction.
        artifact["_payload"] = copy.deepcopy(payload)
        self._artifacts.append(artifact)
        return artifact

    def append_metadata(self, kind: str, payload: dict) -> None:
        """Capture trusted manifest content before graph execution."""
        definitions = {
            "engine_manifest": "engineBuildManifest",
            "runtime_manifest": "runtimeManifest",
        }
        if kind not in definitions:
            raise ValueError("unsupported metadata artifact kind")
        validate_definition(payload, definitions[kind])
        pending = PendingInteraction(
            interaction_id=interaction_id(self.logical_run_id, "sidecar", 0),
            node_name="sidecar",
            rendered_prompt={},
            template={},
        )
        self._append_artifact(pending, kind, payload)

    def wire_artifacts(self) -> tuple[dict, ...]:
        return tuple(
            {key: copy.deepcopy(value) for key, value in artifact.items() if key != "_payload"}
            for artifact in self._artifacts
        )

    def content_digest(self) -> str:
        """Stable digest useful in tests without pretending to be a response self-hash."""
        return hash_json(
            {
                "artifacts": list(self.wire_artifacts()),
                "prompt_records": list(self.prompt_records),
                "tool_calls": list(self.tool_calls),
            }
        )
