"""Protocol domain checks and RFC 8785 supplied by the established library."""

import copy
import hashlib
import json

import rfc8785

from .errors import ContractError, require

SAFE_INTEGER = 9007199254740991
MODEL_FIELDS = (
    "provider",
    "requested_model",
    "resolved_model",
    "endpoint_class",
    "temperature",
    "max_tokens",
    "provider_parameters",
    "model_topology",
    "model_role_bindings",
)
SELF_HASH_POINTERS = {
    "bundle": "/bundle_id",
    "request": "/integrity/request_sha256",
    "response": "/integrity/response_sha256",
    "analysis_policy": "/policy_sha256",
}


def validate_domain(value):
    """Reject floats, unsafe integers, invalid Unicode and non-JSON Python types."""
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, int):
        require(abs(value) <= SAFE_INTEGER, "Unsafe integer")
    elif isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeError:
            raise ContractError("Invalid Unicode") from None
    elif isinstance(value, list):
        for item in value:
            validate_domain(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            require(isinstance(key, str), "Non-string JSON member")
            validate_domain(key)
            validate_domain(item)
    else:
        raise ContractError("Non-protocol JSON value")


def _object_pairs(pairs):
    value = {}
    for key, item in pairs:
        require(key not in value, "Duplicate JSON member")
        value[key] = item
    return value


def _integer(text):
    require(text != "-0", "Negative zero integer")
    value = int(text)
    require(abs(value) <= SAFE_INTEGER, "Unsafe integer")
    return value


def _unsupported_number(_text):
    raise ContractError("Non-integer JSON number")


def parse_json(content):
    """Parse exactly one JSON value with strict UTF-8 and protocol number rules."""
    try:
        if isinstance(content, bytes):
            content = content.decode("utf-8", errors="strict")
        require(isinstance(content, str), "Expected UTF-8 JSON")
        value = json.loads(
            content,
            object_pairs_hook=_object_pairs,
            parse_int=_integer,
            parse_float=_unsupported_number,
            parse_constant=_unsupported_number,
        )
        validate_domain(value)
        return value
    except (UnicodeError, json.JSONDecodeError, RecursionError, ValueError) as error:
        if isinstance(error, ContractError):
            raise
        raise ContractError("Malformed protocol JSON") from None


def canonical_bytes(value):
    validate_domain(value)
    try:
        return rfc8785.dumps(value)
    except (ValueError, RecursionError):
        raise ContractError("Canonicalization failed") from None


def sha256_bytes(content):
    require(isinstance(content, bytes), "Hash input must be bytes")
    return "sha256:" + hashlib.sha256(content).hexdigest()


def hash_json(value):
    return sha256_bytes(canonical_bytes(value))


def exclude_pointers(value, pointers):
    """Explicit pointer removals for vectors; never infer self-hash exclusions."""
    result = copy.deepcopy(value)
    try:
        for pointer in pointers:
            require(pointer.startswith("/"), "Invalid exclusion pointer")
            parts = [part.replace("~1", "/").replace("~0", "~") for part in pointer[1:].split("/")]
            parent = result
            for key in parts[:-1]:
                parent = parent[int(key)] if isinstance(parent, list) else parent[key]
            del parent[int(parts[-1]) if isinstance(parent, list) else parts[-1]]
    except (KeyError, IndexError, TypeError, ValueError):
        raise ContractError("Missing self-hash field") from None
    return result


def self_hash(value, kind):
    require(kind in SELF_HASH_POINTERS, "Unknown self-hash scope")
    return hash_json(exclude_pointers(value, [SELF_HASH_POINTERS[kind]]))


def model_projection(engine_policy):
    try:
        return {key: copy.deepcopy(engine_policy[key]) for key in MODEL_FIELDS}
    except (KeyError, TypeError):
        raise ContractError("Incomplete model policy") from None


def logical_run_projection(request):
    try:
        policy = request["analysis_policy"]
        bundle = request["evidence_bundle"]
        return copy.deepcopy(
            {
                "protocol_version": request["protocol_version"],
                "candidate": request["candidate"],
                "evidence_bundle_id": bundle["bundle_id"],
                "evidence_cutoff": bundle["evidence_cutoff"],
                "analysis_policy_sha256": policy["policy_sha256"],
                "evidence_policy_sha256": policy["evidence_policy_sha256"],
                "prompt_bundle_sha256": policy["prompt_bundle_sha256"],
                "engine_policy": request["engine_policy"],
                "experiment": request["experiment"],
                "constraints": request["constraints"],
            }
        )
    except (KeyError, TypeError):
        raise ContractError("Incomplete logical-run projection") from None


def interaction_id(logical_run_id, node_name, invocation_index):
    require(
        isinstance(invocation_index, int)
        and not isinstance(invocation_index, bool)
        and 0 <= invocation_index <= SAFE_INTEGER,
        "Invalid invocation index",
    )
    return hash_json(
        {
            "logical_run_id": logical_run_id,
            "node_name": node_name,
            "invocation_index": invocation_index,
        }
    )


def artifact_identity_projection(protocol_version, request_sha256, artifact):
    """Return the exact Protocol 1.2 audit-occurrence identity projection."""
    try:
        return {
            "protocol_version": protocol_version,
            "request_sha256": request_sha256,
            "sequence": artifact["sequence"],
            "interaction_id": artifact["interaction_id"],
            "node_name": artifact["node_name"],
            "kind": artifact["kind"],
        }
    except (KeyError, TypeError):
        raise ContractError("Incomplete artifact identity projection") from None


def artifact_id(protocol_version, request_sha256, artifact):
    return hash_json(artifact_identity_projection(protocol_version, request_sha256, artifact))
