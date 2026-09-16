"""Versioned policy definitions supported by the Protocol 1.2 mock sidecar."""

from __future__ import annotations

from tradingagents.agents.schemas import PortfolioDecision, ResearchPlan, TraderProposal

from .audit import prompt_template_definition, schema_reference
from .canonical import hash_json
from .errors import require
from .frozen import FrozenEvidencePlane

EVIDENCE_POLICY = {
    "policy_version": "qt-frozen-evidence-v1",
    "allowed_kinds": [
        "market_snapshot",
        "bar",
        "scanner_metric",
        "fundamental",
        "share_supply",
        "news",
        "catalyst",
        "regime",
        "omission",
    ],
    "analyst_kind_bindings": {
        "market": ["market_snapshot", "bar", "scanner_metric", "omission"],
        "sentiment": ["news", "catalyst", "omission"],
        "news": ["news", "catalyst", "regime", "omission"],
        "fundamentals": ["fundamental", "share_supply", "omission"],
    },
    "social_evidence_mode": "omitted",
    "external_data_access": False,
    "omission_behavior": "preserve",
}

REDACTION_POLICY = {
    "policy_version": "qt-audit-redaction-v1",
    "capture_boundary": "provider_visible_allowlist",
    "forbidden_fields": [
        "hidden_chain_of_thought",
        "hidden_reasoning",
        "encrypted_reasoning",
        "provider_internal_deliberation",
        "credentials",
        "authentication_headers",
        "environment_dumps",
    ],
    "secret_action": "POLICY_VIOLATION",
    "sanitized_digest_scope": "transferred_utf8_bytes",
}


def _template(node_name, roles, *, analyst=None, schema=None):
    tools = [FrozenEvidencePlane.tool_definition(analyst)] if analyst else []
    schemas = [schema_reference(schema)] if schema else []
    return prompt_template_definition(
        node_name,
        roles,
        bound_tools=tools,
        structured_response_schemas=schemas,
    )


PROMPT_TEMPLATES = (
    _template("market_analyst", ["system", "user"], analyst="market"),
    _template("sentiment_analyst", ["system", "user"], analyst="sentiment"),
    _template("news_analyst", ["system", "user"], analyst="news"),
    _template("fundamentals_analyst", ["system", "user"], analyst="fundamentals"),
    _template("bull_researcher", ["user"]),
    _template("bear_researcher", ["user"]),
    _template("research_manager", ["user"], schema=ResearchPlan),
    _template("trader", ["system", "user"], schema=TraderProposal),
    _template("aggressive_risk_analyst", ["user"]),
    _template("conservative_risk_analyst", ["user"]),
    _template("neutral_risk_analyst", ["user"]),
    _template("portfolio_manager", ["user"], schema=PortfolioDecision),
)

PROMPT_BUNDLE = {
    "bundle_version": "qt-ta-mock-graph-v1",
    "templates": [
        {
            "template_id": template["template_id"],
            "template_version": template["template_version"],
            "node_name": template["node_name"],
            "template_artifact_sha256": hash_json(template),
        }
        for template in PROMPT_TEMPLATES
    ],
}


def validate_supported_policy_identity(request):
    policy = request["analysis_policy"]
    require(
        policy["evidence_policy_version"] == EVIDENCE_POLICY["policy_version"]
        and policy["evidence_policy_sha256"] == hash_json(EVIDENCE_POLICY)
        and policy["prompt_bundle_version"] == PROMPT_BUNDLE["bundle_version"]
        and policy["prompt_bundle_sha256"] == hash_json(PROMPT_BUNDLE),
        "Unsupported pinned policy identity",
        "INCOMPATIBLE",
    )
