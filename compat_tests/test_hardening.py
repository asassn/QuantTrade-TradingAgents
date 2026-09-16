"""Stage 2F trust-boundary and packaging hardening checks."""

import ast
import copy
import subprocess
import sys
from pathlib import Path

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
from quanttrade_compat.policies import EVIDENCE_POLICY, PROMPT_BUNDLE
from quanttrade_compat.runner import execute_correlated

ROOT = Path(__file__).resolve().parents[1]


def _request_and_deployment():
    request = copy.deepcopy(load_artifact("semantic-vectors.json")["fixtures"]["request"])
    runtime = current_runtime_manifest()
    build = {
        "manifest_version": "1.0",
        "engine_name": "tradingagents",
        "repository": "https://github.com/asassn/QuantTrade-TradingAgents",
        "commit": "3" * 40,
        "package_version": "0.4.0",
        "runtime_sha256": hash_json(runtime),
    }
    request["engine_policy"].update(
        commit=build["commit"],
        runtime_sha256=build["runtime_sha256"],
        build_manifest_sha256=hash_json(build),
    )
    policy = request["analysis_policy"]
    policy.update(
        evidence_policy_version=EVIDENCE_POLICY["policy_version"],
        evidence_policy_sha256=hash_json(EVIDENCE_POLICY),
        prompt_bundle_version=PROMPT_BUNDLE["bundle_version"],
        prompt_bundle_sha256=hash_json(PROMPT_BUNDLE),
    )
    _rehash(request)
    return request, DeploymentMetadata(build, runtime)


def _rehash(request):
    policy = request["analysis_policy"]
    policy["policy_sha256"] = self_hash(policy, "analysis_policy")
    request["logical_run_id"] = hash_json(logical_run_projection(request))
    request["integrity"]["request_sha256"] = self_hash(request, "request")


def test_maximum_round_policy_fails_safely_at_audit_bound():
    request, deployment = _request_and_deployment()
    request["analysis_policy"]["max_debate_rounds"] = 20
    request["analysis_policy"]["max_risk_rounds"] = 20
    _rehash(request)

    response = execute_correlated(request, deployment)

    assert response["status"] == "REVIEW"
    assert response["advisory"]["rating"] == "REVIEW"
    assert response["advisory"]["warnings"] == ["AUDIT_LIMIT_EXCEEDED"]
    assert len(response["audit"]["artifacts"]) <= 256
    assert response["advisory"]["trade_authorization"] is False
    assert response["advisory"]["execution_permitted"] is False


def test_compat_runtime_has_no_forbidden_capability_imports():
    runtime_files = [
        "advisory_graph.py",
        "audit.py",
        "deployment.py",
        "frozen.py",
        "mock_llm.py",
        "policies.py",
        "runner.py",
    ]
    imported = set()
    for name in runtime_files:
        tree = ast.parse((ROOT / "quanttrade_compat" / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
    forbidden = {
        "tradingagents.graph.trading_graph",
        "tradingagents.agents.utils.memory",
        "tradingagents.graph.checkpointer",
        "tradingagents.reporting",
        "tradingagents.llm_clients",
        "yfinance",
        "requests",
        "fredapi",
        "alpaca",
        "ib_insync",
    }
    assert imported.isdisjoint(forbidden)


def test_quanttrade_runtime_exposes_no_broker_or_execution_api():
    import quanttrade_compat.advisory_graph as advisory_graph
    import quanttrade_compat.runner as runner

    public_names = set(advisory_graph.__dict__) | set(runner.__dict__)
    assert not {
        "broker",
        "submit_order",
        "place_order",
        "execute_trade",
        "create_order",
        "account",
    }.intersection(public_names)


def test_runner_never_leaks_environment_or_credentials(monkeypatch):
    request, deployment = _request_and_deployment()
    secret = "highly-sensitive-test-value"
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    monkeypatch.setenv("BROKER_ACCOUNT_TOKEN", secret)

    response = execute_correlated(request, deployment)
    encoded = canonical_bytes(response)

    assert response["status"] == "COMPLETED"
    assert secret.encode() not in encoded
    assert b"OPENAI_API_KEY" not in encoded
    assert b"BROKER_ACCOUNT_TOKEN" not in encoded


def test_normal_tradingagents_cli_entry_point_is_preserved():
    project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'tradingagents = "cli.main:app"' in project
    assert 'quanttrade-advisory = "quanttrade_compat.runner:main"' in project


def test_installed_one_shot_entry_point_matches_module_runner(tmp_path):
    executable = Path(sys.executable).parent / "quanttrade-advisory"
    if not executable.exists():
        pytest.skip("editable entry point not installed in this environment")
    malformed = subprocess.run(
        [str(executable)],
        input=b"not-json",
        capture_output=True,
        check=False,
        cwd=tmp_path,
    )
    assert malformed.returncode != 0
    assert malformed.stdout == b""
    assert malformed.stderr.endswith(b"Uncorrelatable protocol input\n")


def test_protocol_snapshot_and_policy_hashes_are_stable():
    assert load_artifact("request.schema.json")["$id"] == "urn:quanttrade:advisory:v1.2:request"
    assert hash_json(EVIDENCE_POLICY) == (
        "sha256:8217fcc702856f2ac525f04c3999ee2c26952b77f198bae6a3f43c11f954d8a1"
    )
    assert hash_json(PROMPT_BUNDLE) == (
        "sha256:1007064e60e34053136f39d357e2b04df193bb6333113835fdaa538aafecb3d4"
    )
    assert parse_json(canonical_bytes(PROMPT_BUNDLE)) == PROMPT_BUNDLE
