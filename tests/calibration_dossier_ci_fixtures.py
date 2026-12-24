"""Deterministic calibration dossier fixtures for the CI release gate."""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from tradingagents.platform.alpaca_position_intelligence import (
    AlpacaAgentWeightCandidate,
    AlpacaCalibrationDecisionDossier,
    AlpacaCalibrationDeployment,
    AlpacaCalibrationDryRunDriver,
    AlpacaCalibrationDryRunEntry,
    AlpacaCalibrationPromotionDryRun,
    AlpacaCalibrationPromotionPacket,
)

FIXTURE_TIME = datetime(2027, 2, 1, 15, 30, tzinfo=timezone.utc)


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


def known_good_dossier() -> AlpacaCalibrationDecisionDossier:
    candidate = AlpacaAgentWeightCandidate(
        role="FUNDAMENTALS_ANALYST",
        baseline_weight=72,
        candidate_weight=77,
        weight_delta=5,
        directional_observations=30,
        protected_role=False,
        state="PROPOSED",
    )
    packet_material = {
        "schema_version": "alpaca-calibration-promotion-packet-1.0.0",
        "packet_id": "packet:ci-fixture:030",
        "generated_at": FIXTURE_TIME,
        "baseline_version": "agent-weights-baseline-v1",
        "shadow_version": "shadow-candidate-v1:ci-fixture",
        "candidate_version": "agent-weights-candidate-030",
        "qualified_exit_count": 30,
        "spy_regimes": ["BROAD_MARKET_DOWN", "BROAD_MARKET_UP"],
        "source_exit_references": [
            f"broker-exit:CI:{index:02d}" for index in range(1, 31)
        ],
        "proposed_candidates": [candidate],
        "maximum_weight_delta": 5,
        "per_agent_directional_minimum": 10,
        "human_approval_required": True,
        "typed_confirmation_required": True,
        "rollback_baseline_version": "agent-weights-baseline-v1",
        "automatic_promotion_authorized": False,
        "deterministic_controls_reweighted": False,
        "broker_mutation": False,
        "live_capital_authorized": False,
    }
    packet_draft = AlpacaCalibrationPromotionPacket.model_construct(
        **packet_material, packet_hash="0" * 64
    )
    packet_hash = hashlib.sha256(
        _canonical_bytes(
            packet_draft.model_dump(mode="json", exclude={"packet_hash"})
        )
    ).hexdigest()
    packet = AlpacaCalibrationPromotionPacket.model_validate(
        {**packet_material, "packet_hash": packet_hash}
    )

    entries = []
    for index in range(1, 31):
        driver = AlpacaCalibrationDryRunDriver(
            role="FUNDAMENTALS_ANALYST",
            argument_effect="SUPPORTS",
            baseline_weight=72,
            candidate_weight=77,
            weight_delta=5,
            signed_influence_delta=5,
        )
        entries.append(
            AlpacaCalibrationDryRunEntry(
                symbol="CI",
                exit_order_reference=f"broker-exit:CI:{index:02d}",
                review_id=f"review:ci:{index:02d}",
                reviewed_at=FIXTURE_TIME - timedelta(days=31 - index),
                deterministic_action="EXIT_REVIEW_REQUIRED",
                baseline_support_weight=70,
                baseline_challenge_weight=72,
                candidate_support_weight=75,
                candidate_challenge_weight=72,
                baseline_advisory="CHALLENGE_LEADS",
                candidate_advisory="SUPPORT_LEADS",
                advisory_changed=True,
                baseline_disagreement_score=Decimal("0.0140845070"),
                candidate_disagreement_score=Decimal("0.0204081633"),
                disagreement_delta=Decimal("0.0063236563"),
                agent_drivers=[driver],
                historical_record_mutated=False,
            )
        )
    dry_run_material = {
        "schema_version": "alpaca-calibration-promotion-dry-run-1.0.0",
        "packet_id": packet.packet_id,
        "packet_hash": packet.packet_hash,
        "generated_at": FIXTURE_TIME,
        "baseline_version": packet.baseline_version,
        "candidate_version": packet.candidate_version,
        "qualified_exit_count": 30,
        "changed_advisory_count": 30,
        "unchanged_advisory_count": 0,
        "disagreement_increased_count": 30,
        "disagreement_decreased_count": 0,
        "disagreement_unchanged_count": 0,
        "entries": entries,
        "methodology": (
            "REWEIGHT_RECORDED_DIRECTIONAL_ARGUMENTS_WITHOUT_HINDSIGHT"
        ),
        "historical_decisions_rewritten": False,
        "deterministic_controls_reweighted": False,
        "broker_mutation": False,
        "live_capital_authorized": False,
    }
    dry_run_draft = AlpacaCalibrationPromotionDryRun.model_construct(
        **dry_run_material, replay_hash="0" * 64
    )
    replay_hash = hashlib.sha256(
        _canonical_bytes(
            dry_run_draft.model_dump(mode="json", exclude={"replay_hash"})
        )
    ).hexdigest()
    dry_run = AlpacaCalibrationPromotionDryRun.model_validate(
        {**dry_run_material, "replay_hash": replay_hash}
    )
    deployment = AlpacaCalibrationDeployment(
        decision_chain_hash=hashlib.sha256(_canonical_bytes([])).hexdigest()
    )
    return AlpacaCalibrationDecisionDossier.from_components(
        packet=packet,
        dry_run=dry_run,
        deployment=deployment,
    )


def fixture_payloads() -> tuple[dict[str, object], dict[str, object]]:
    good = known_good_dossier().model_dump(mode="json")
    tampered = json.loads(json.dumps(good))
    tampered["promotion_packet"]["candidate_version"] = (
        "agent-weights-candidate-tampered"
    )
    return good, tampered


def write_fixture_pair(output_dir: Path) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    good, tampered = fixture_payloads()
    good_path = output_dir / "known-good-dossier.json"
    tampered_path = output_dir / "tampered-dossier.json"
    good_path.write_text(
        json.dumps(good, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    tampered_path.write_text(
        json.dumps(tampered, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return good_path, tampered_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    write_fixture_pair(args.output_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
