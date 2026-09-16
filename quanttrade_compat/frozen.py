"""Authoritative QuantTrade context and immutable frozen-evidence tools."""

from dataclasses import asdict, dataclass
from types import MappingProxyType

from .canonical import canonical_bytes, parse_json
from .errors import require
from .validation import validate_request


@dataclass(frozen=True)
class InstrumentContext:
    candidate_id: str
    instrument_id: str
    symbol: str
    name: str
    exchange: str
    asset_class: str
    session_date: str
    queue_position: int
    discovery_run_id: str
    hydration_run_id: str
    market_refresh_run_id: str
    readiness_run_id: str
    exact_queue_run_id: str
    scanner_run_id: str
    scanner_evaluation_id: str

    @classmethod
    def from_candidate(cls, candidate):
        return cls(**candidate)

    def as_protocol_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class QuantTradeModePolicy:
    external_data_access: bool = False
    identity_lookup: bool = False
    memory: bool = False
    checkpoints: bool = False
    report_writes: bool = False
    broker_access: bool = False
    execution: bool = False

    def validate(self):
        require(
            not any(asdict(self).values()),
            "QuantTrade mode capability escalation",
            "POLICY_VIOLATION",
        )


QUANTTRADE_MODE_POLICY = QuantTradeModePolicy()


class FrozenEvidenceStore:
    """Validated immutable bytes with copy-out access to frozen evidence."""

    def __init__(self, request, *, evidence_policy, prompt_bundle):
        validate_request(
            request,
            evidence_policy=evidence_policy,
            prompt_bundle=prompt_bundle,
        )
        QUANTTRADE_MODE_POLICY.validate()
        require(
            evidence_policy["external_data_access"] is False,
            "External evidence access is not permitted",
            "POLICY_VIOLATION",
        )

        self._instrument = InstrumentContext.from_candidate(request["candidate"])
        self._bundle_bytes = canonical_bytes(request["evidence_bundle"])
        self._request_sha256 = request["integrity"]["request_sha256"]
        self._logical_run_id = request["logical_run_id"]
        self._selected_analysts = frozenset(request["analysis_policy"]["selected_analysts"])
        self._bindings = MappingProxyType(
            {
                analyst: tuple(kinds)
                for analyst, kinds in evidence_policy["analyst_kind_bindings"].items()
            }
        )
        self._item_bytes = tuple(
            canonical_bytes(item) for item in request["evidence_bundle"]["items"]
        )

    @property
    def instrument(self):
        return self._instrument

    @property
    def request_sha256(self):
        return self._request_sha256

    @property
    def logical_run_id(self):
        return self._logical_run_id

    def bundle(self):
        return parse_json(self._bundle_bytes)

    def evidence_for(self, analyst):
        require(
            analyst in self._selected_analysts and analyst in self._bindings,
            "Analyst is not authorized by the request",
            "POLICY_VIOLATION",
        )
        allowed = frozenset(self._bindings[analyst])
        return tuple(
            item
            for item in (parse_json(content) for content in self._item_bytes)
            if item["kind"] in allowed
        )

    def tool_output(self, analyst):
        items = self.evidence_for(analyst)
        bundle = self.bundle()
        evidence_refs = [item["evidence_id"] for item in items]
        visible_context = {
            "instrument": self.instrument.as_protocol_dict(),
            "evidence_bundle_id": bundle["bundle_id"],
            "evidence_cutoff": bundle["evidence_cutoff"],
            "currency": bundle["currency"],
            "items": list(items),
        }
        return {
            "evidence_refs": evidence_refs,
            "text": canonical_bytes(visible_context).decode("utf-8"),
        }


@dataclass(frozen=True)
class FrozenEvidenceTool:
    name: str
    description: str
    analyst: str
    store: FrozenEvidenceStore

    @property
    def parameters(self):
        return {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        }

    def invoke(self, arguments):
        require(
            isinstance(arguments, dict) and not arguments,
            "Frozen evidence tools accept no identity or retrieval arguments",
            "POLICY_VIOLATION",
        )
        return canonical_bytes(self.store.tool_output(self.analyst)).decode("utf-8")


class FrozenEvidencePlane:
    """The complete Stage 2B data plane; it has no provider or runtime imports."""

    _TOOL_SPECS = {
        "market": (
            "get_frozen_market_evidence",
            "Return only QuantTrade-frozen market, bar, scanner, and omission evidence.",
        ),
        "sentiment": (
            "get_frozen_sentiment_evidence",
            "Return only QuantTrade-frozen news, catalyst, and omission evidence; no social retrieval.",
        ),
        "news": (
            "get_frozen_news_evidence",
            "Return only QuantTrade-frozen news, catalyst, regime, and omission evidence.",
        ),
        "fundamentals": (
            "get_frozen_fundamentals_evidence",
            "Return only QuantTrade-frozen fundamental, share-supply, and omission evidence.",
        ),
    }

    @classmethod
    def tool_definition(cls, analyst):
        require(analyst in cls._TOOL_SPECS, "Unknown frozen analyst", "INCOMPATIBLE")
        name, description = cls._TOOL_SPECS[analyst]
        return {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        }

    def __init__(self, request, *, evidence_policy, prompt_bundle):
        self._store = FrozenEvidenceStore(
            request,
            evidence_policy=evidence_policy,
            prompt_bundle=prompt_bundle,
        )
        tools = {}
        for analyst in request["analysis_policy"]["selected_analysts"]:
            name, description = self._TOOL_SPECS[analyst]
            tools[name] = FrozenEvidenceTool(name, description, analyst, self._store)
        self._tools = MappingProxyType(tools)

    @property
    def instrument(self):
        return self._store.instrument

    @property
    def request_sha256(self):
        return self._store.request_sha256

    @property
    def logical_run_id(self):
        return self._store.logical_run_id

    @property
    def policy(self):
        return QUANTTRADE_MODE_POLICY

    @property
    def tools(self):
        return tuple(self._tools.values())

    def tool(self, name):
        require(
            name in self._tools,
            "Unknown or unauthorized frozen evidence tool",
            "POLICY_VIOLATION",
        )
        return self._tools[name]
