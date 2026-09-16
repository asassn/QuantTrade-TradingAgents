"""Read only bundled resources; no network or QuantTrade checkout dependency."""

from importlib.resources import files

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource
from referencing.exceptions import NoSuchResource

from .canonical import parse_json, sha256_bytes, validate_domain
from .errors import ContractError, TransportError, require

SOURCE_COMMIT = "924b1f1fd160f27257552e2d546f4db5ca14a834"
SOURCE_REPOSITORY = "https://github.com/asassn/QuantTrade"
ARTIFACT_NAMES = frozenset(
    {
        "request.schema.json",
        "response.schema.json",
        "canonicalization-vectors.json",
        "semantic-vectors.json",
    }
)


def _resource_root():
    return files("quanttrade_compat").joinpath("contracts").joinpath("v1_2")


def verify_snapshot(root=None):
    """Verify fixed source identity, exact artifact set and raw-byte SHA-256."""
    root = _resource_root() if root is None else root
    try:
        manifest = parse_json(root.joinpath("manifest.json").read_bytes())
        require(
            set(manifest)
            == {
                "manifest_version",
                "source_repository",
                "source_branch",
                "source_commit",
                "protocol_version",
                "artifacts",
            },
            "Invalid manifest fields",
            "INCOMPATIBLE",
        )
        require(
            manifest["manifest_version"] == "1.0"
            and manifest["protocol_version"] == "1.2"
            and manifest["source_commit"] == SOURCE_COMMIT
            and manifest["source_repository"] == SOURCE_REPOSITORY
            and manifest["source_branch"] == "codex/tradingagents-stage1-protocol",
            "Incorrect pinned source",
            "INCOMPATIBLE",
        )
        require(
            set(manifest["artifacts"]) == ARTIFACT_NAMES, "Incorrect artifact set", "INCOMPATIBLE"
        )
        for name, entry in manifest["artifacts"].items():
            require(
                set(entry) == {"source_path", "sha256"}
                and entry["source_path"] == "schemas/advisory/v1.2/" + name,
                "Invalid artifact entry",
                "INCOMPATIBLE",
            )
            content = root.joinpath(name).read_bytes()
            require(
                sha256_bytes(content) == entry["sha256"],
                "Pinned artifact digest mismatch",
                "INCOMPATIBLE",
            )
        return manifest
    except (OSError, KeyError, TypeError, ContractError):
        raise ContractError("Contract snapshot verification failed", "INCOMPATIBLE") from None


def load_artifact(name):
    require(name in ARTIFACT_NAMES, "Unknown pinned artifact", "INCOMPATIBLE")
    verify_snapshot()
    return parse_json(_resource_root().joinpath(name).read_bytes())


def _deny_retrieval(uri):
    # Even a future malicious $ref cannot trigger default remote retrieval.
    raise NoSuchResource(ref=uri)


def _validator(schema):
    Draft202012Validator.check_schema(schema)
    registry = Registry(retrieve=_deny_retrieval).with_resource(
        schema["$id"],
        Resource.from_contents(schema),
    )
    return Draft202012Validator(schema, registry=registry, format_checker=FormatChecker())


def validate_structure(document, kind):
    require(kind in {"request", "response"}, "Unknown envelope kind")
    validate_domain(document)
    if isinstance(document, dict) and document.get("protocol_version") != "1.2":
        raise ContractError("Unsupported protocol version", "INCOMPATIBLE")
    if kind == "request" and isinstance(document, dict):
        engine = document.get("engine_policy")
        if isinstance(engine, dict):
            require(
                engine.get("model_topology") == "single"
                and engine.get("model_role_bindings")
                == {
                    "quick": "authoritative_model",
                    "deep": "authoritative_model",
                },
                "Unsupported model topology",
                "INCOMPATIBLE",
            )
    validator = _validator(load_artifact(kind + ".schema.json"))
    require(validator.is_valid(document), "Envelope schema violation")


def validate_definition(document, name):
    schema = load_artifact("response.schema.json")
    require(name in schema["$defs"], "Unknown artifact definition")
    validate_domain(document)
    schema = {**schema, "$ref": "#/$defs/" + name}
    # Definition validators must not inherit envelope properties/allOf.
    schema = {key: schema[key] for key in ("$id", "$schema", "$defs", "$ref")}
    require(_validator(schema).is_valid(document), "Artifact/policy schema violation")


def parse_correlatable_request(content):
    """Framing/correlation check only; not a stdin/stdout runner."""
    try:
        document = parse_json(content)
        schema = load_artifact("request.schema.json")
        require(isinstance(document, dict), "Missing correlation")
        for name in ("request_id", "logical_run_id", "attempt", "integrity"):
            field_schema = {key: schema[key] for key in ("$id", "$schema", "$defs")}
            field_schema.update(schema["properties"][name])
            require(_validator(field_schema).is_valid(document[name]), "Invalid correlation")
        field_schema = {key: schema[key] for key in ("$id", "$schema", "$defs")}
        field_schema["$ref"] = "#/$defs/sha256"
        require(
            _validator(field_schema).is_valid(document["evidence_bundle"]["bundle_id"]),
            "Invalid bundle correlation",
        )
        return document
    except (ContractError, KeyError, TypeError):
        raise TransportError("Uncorrelatable protocol input") from None
