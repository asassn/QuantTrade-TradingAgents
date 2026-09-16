"""Trusted deployment metadata loading and actual-runtime verification."""

from __future__ import annotations

import importlib.metadata
import platform
from dataclasses import dataclass
from pathlib import Path

from .canonical import hash_json, parse_json
from .contract import validate_definition
from .errors import ContractError, require
from .validation import validate_runtime_order

SHIM_VERSION = "qt-ta-protocol-1.2-mock-v1"


@dataclass(frozen=True)
class DeploymentMetadata:
    build_manifest: dict
    runtime_manifest: dict


def _distribution_inventory() -> list[dict]:
    # Protocol fixtures define the compatibility-critical runtime closure rather
    # than every incidental package visible through system-site-packages.
    return [
        {"name": name, "version": importlib.metadata.version(name)}
        for name in ("jsonschema", "rfc8785", "tradingagents")
    ]


def current_runtime_manifest() -> dict:
    """Build the canonical runtime observation used by deployment tooling and checks."""
    return {
        "manifest_version": "1.0",
        "python_implementation": platform.python_implementation(),
        "python_version": platform.python_version(),
        "platform": platform.system().lower(),
        "architecture": platform.machine().lower(),
        "shim_version": SHIM_VERSION,
        "canonicalization_implementation": {
            "name": "rfc8785",
            "version": importlib.metadata.version("rfc8785"),
        },
        "schema_implementation": {
            "name": "jsonschema",
            "version": importlib.metadata.version("jsonschema"),
        },
        "distributions": _distribution_inventory(),
    }


def validate_actual_runtime(runtime_manifest: dict) -> None:
    validate_definition(runtime_manifest, "runtimeManifest")
    validate_runtime_order(runtime_manifest["distributions"])
    require(
        runtime_manifest == current_runtime_manifest(),
        "Actual runtime does not match deployment manifest",
        "INCOMPATIBLE",
    )


def load_deployment_metadata(build_path: str, runtime_path: str) -> DeploymentMetadata:
    try:
        build_manifest = parse_json(Path(build_path).read_bytes())
        runtime_manifest = parse_json(Path(runtime_path).read_bytes())
        validate_definition(build_manifest, "engineBuildManifest")
        validate_actual_runtime(runtime_manifest)
        require(
            build_manifest["runtime_sha256"] == hash_json(runtime_manifest),
            "Deployment manifest digest mismatch",
            "INCOMPATIBLE",
        )
        return DeploymentMetadata(build_manifest, runtime_manifest)
    except (OSError, KeyError, TypeError, importlib.metadata.PackageNotFoundError):
        raise ContractError("Deployment metadata unavailable", "INCOMPATIBLE") from None
