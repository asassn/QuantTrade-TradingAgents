# QuantTrade compatibility: Stage 2A

This additive package contains the exact Protocol 1.2 snapshot from QuantTrade
`924b1f1fd160f27257552e2d546f4db5ca14a834`, plus structural, canonicalization,
hashing, and semantic validation. `contracts/v1_2/manifest.json` pins the source
identity and raw-byte SHA-256 of every contract artifact, including its newline.

Install the optional `tradingagents[quanttrade]` extra to obtain `jsonschema`
4.23.0 and `rfc8785` 0.1.4. These dependencies are not added to default runtime
requirements. RFC 8785 and JSON Schema are delegated to those libraries.

Import `quanttrade_compat` directly. Do not nest this package under
`tradingagents`: upstream's initializer intentionally loads dotenv and initializes
warning filters. Compatibility imports must not trigger that initializer or any
graph/provider lifecycle. The package reads bundled resources through
`importlib.resources`; it does not read another repository, fetch a remote
schema, install QuantTrade, or use a submodule. JSON Schema reference retrieval
is explicitly disabled, independently of later process-level network guards.

## Validation interfaces

- `verify_snapshot()` validates source identity, artifact set and raw digests.
- `load_artifact(name)` checks the manifest before returning a fresh JSON value.
- `parse_json()` rejects invalid UTF-8, duplicate members, floating-point or
  non-finite numbers, unsafe integers, negative zero integers, and lone surrogates.
- `canonical_bytes()` delegates serialization to RFC 8785 after domain checks.
- `self_hash()`, `model_projection()`, `logical_run_projection()`, `interaction_id()`,
  and `artifact_id()` implement only the contract's explicit exclusions/projections.
- `validate_structure(document, kind)` checks exact Protocol 1.2 JSON Schema,
  including normalized timestamp/decimal forms and fixed negative-authority flags.
- `validate_request()` and `validate_response()` add semantic integrity,
  correlation, evidence cutoff, policy, model, deployment and audit checks.

The full validators require explicit evidence/prompt/redaction policy definitions
and trusted build/runtime manifests as caller context. Golden fixture policies
are test data, **not** production policy defaults. The request's expected engine
values never substitute for independently supplied deployment metadata.

Validation raises `ContractError` carrying a fail-safe status and fixed
`rating = "REVIEW"`. Diagnostics never echo rejected values. This package does
not construct an advisory, authorize a trade, synthesize a protocol response,
start/kill a subprocess, or emit stdout. The framing/correlation helper raises
`TransportError`; a future runner implements the specified exit/stdout behavior.

Audit checks enforce canonical JSON, content bytes/digests, size/count bounds,
unique occurrence IDs, contiguous sequences, typed/contextual references, template
pinning, forbidden named envelopes, and sanitized-status rules. Identical content
hashes are permitted for distinct occurrences. Per-interaction context limits use
the exact UTF-8 RFC 8785 `RenderedPromptV1` byte count. Executed-vs-recorded
coverage and authoritative identity helpers require independently supplied
observations; a document cannot prove its own execution completeness or identity.
Actual secret sanitization, provider capture, and process/network/filesystem
isolation are future slices, not protections claimed by this contract package.

The pinned semantic vectors use compact rule-specific inputs as well as complete
fixtures. Tests call reusable validation functions for each rule, assert exact
expected pass/fail/status outcomes, and allocate no megabyte-sized overflow data.

## Validation

From the fork root, with the optional libraries and existing dev tools available:

```sh
python -m pytest -q compat_tests
python -m ruff check quanttrade_compat compat_tests
```

Compatibility tests are separate from upstream `tests/conftest.py`, whose
autouse fixtures import the normal TradingAgents runtime. Upstream tests remain
unchanged and can be run with the project's existing dependency environment.

## Scope and limits

Stage 2A changes no upstream Python module or CLI entry point. It includes no
graph execution, analyst factory, frozen-data tool, mock/real LLM, market-data
provider, memory/checkpoint/report lifecycle, stdin/stdout runner, broker, or
execution capability. Default TradingAgents behavior remains separate.

The Protocol 1.2 artifact scheme separates occurrence identity from content
integrity. References resolve by deterministic `artifact_id` and must match kind,
interaction, and node context; `content_sha256` covers only exact transferred bytes
and may repeat. `max_context_bytes` is enforced independently for every canonical
`RenderedPromptV1`; wrapper metadata and cumulative interaction bytes are excluded.
This package validates the boundary but invokes no model or execution lifecycle.

## Stage 2B frozen evidence and isolation

`FrozenEvidencePlane` accepts only a fully validated Protocol 1.2 request plus
the pinned evidence-policy and prompt-bundle definitions. It preserves the exact
QuantTrade candidate identity and stores the bundle/items as immutable canonical
bytes. Analyst-specific tools take an empty arguments object: they cannot accept
a ticker, remap an instrument, widen a date range, or request fresher data. Tool
results contain only authorized frozen evidence and retain bundle ID, cutoff,
source lineage, omission records, and evidence references.

`QUANTTRADE_MODE_POLICY` fixes external data, identity lookup, memory, checkpoints,
report writes, broker access, and execution to false. `quanttrade_isolation()` is
a reversible defense-in-depth boundary for the future single-threaded one-shot
runner. After imports and setup, it blocks outbound socket/DNS operations,
subprocess escape paths, and filesystem mutation while permitting reads needed by
loaded code and package resources. Deployment-level sandboxing remains required;
this Python boundary is not represented as an OS security sandbox.

Stage 2C adds only two opt-in seams to upstream code. `GraphSetup` accepts partial
analyst-factory overrides for already-known analyst keys; omitted overrides use
the original factories unchanged and unknown graph keys fail at construction.
Setting `TRADINGAGENTS_DISABLE_DOTENV=1` before importing `tradingagents` skips
both dotenv searches. The variable is opt-in: when absent or false, existing CLI
and library dotenv behavior remains unchanged. The future one-shot runner, not
this package initializer, owns setting the flag before graph imports.

Stage 2D adds `quanttrade_compat.advisory_graph.run_mock_graph`. It compiles the
existing upstream debate, research-manager, trader, risk-debate, and portfolio-
manager nodes directly, deliberately bypassing `TradingAgentsGraph` and its
provider, identity lookup, memory, checkpoint, and report-writing lifecycle.
Analyst factories read only `FrozenEvidencePlane`; one deterministic mock model
serves both quick/deep roles and records protocol-shaped visible prompt, tool,
and response artifacts. The module performs no real LLM or provider call and is
not imported by the dependency-light `quanttrade_compat` package initializer.

Stage 2E installs the `quanttrade-advisory` one-shot entry point. It reads one
Protocol 1.2 request from stdin and writes exactly one canonical response to
stdout; uncorrelatable framing exits nonzero with empty stdout. Diagnostics use
stderr only. The runner sets the dedicated dotenv opt-out before importing any
TradingAgents module and requires read-only deployment metadata paths in
`QUANTTRADE_ENGINE_BUILD_MANIFEST_PATH` and
`QUANTTRADE_RUNTIME_MANIFEST_PATH`. Those manifests are deployment inputs, not
source-tree files, so the build manifest can attest the source commit without a
self-referential commit.

The mock runner supports evidence policy `qt-frozen-evidence-v1` at
`sha256:8217fcc702856f2ac525f04c3999ee2c26952b77f198bae6a3f43c11f954d8a1`,
prompt bundle `qt-ta-mock-graph-v1` at
`sha256:1007064e60e34053136f39d357e2b04df193bb6333113835fdaa538aafecb3d4`,
and redaction policy `qt-audit-redaction-v1` at
`sha256:f09271b924a3707a1aaefc5d5ffdc4d083a6495f2e39614296539badf79a7946`.
Unsupported or mismatched policy/build/runtime identities fail closed to
`INCOMPATIBLE`/`REVIEW`; context overflow fails to `REVIEW`. All responses keep
trade authorization and execution permission false.

Stage 2F hardening covers the maximum protocol round settings, audit-count
overflow, forbidden capability imports, environment/credential non-transfer,
the installed one-shot entry point, the unchanged normal CLI entry point, all
Protocol 1.2 vectors, and the complete upstream test suite. Audit overflow never
truncates into a purported completion: it returns `REVIEW` with
`AUDIT_LIMIT_EXCEEDED` and preserves the non-authorizing boundary.
