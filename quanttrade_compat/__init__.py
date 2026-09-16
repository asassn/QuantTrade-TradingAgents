"""Additive Protocol 1.2 validation; never imports the TradingAgents runtime.

Install the optional ``quanttrade`` extra before importing this package.
No graph, provider, dotenv, execution, or process-runner initialization occurs.
"""

from .canonical import artifact_id, canonical_bytes, hash_json, parse_json, sha256_bytes
from .contract import ContractError, load_artifact, validate_structure, verify_snapshot
from .validation import validate_request, validate_response

__all__ = [
    "ContractError",
    "artifact_id",
    "canonical_bytes",
    "hash_json",
    "load_artifact",
    "parse_json",
    "sha256_bytes",
    "validate_request",
    "validate_response",
    "validate_structure",
    "verify_snapshot",
]
