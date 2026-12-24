"""Create an immutable CI attestation for calibration dossier verification."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator

from tradingagents.platform.contracts import ContractModel

ATTESTATION_SCHEMA = "alpaca-calibration-dossier-ci-attestation-1.0.0"
VERIFICATION_SCHEMA = "alpaca-calibration-dossier-verification-1.0.0"
EVIDENCE_FILES = (
    ("KNOWN_GOOD_DOSSIER", "known-good-dossier.json"),
    ("TAMPERED_DOSSIER", "tampered-dossier.json"),
    ("KNOWN_GOOD_REPORT", "known-good-report.json"),
    ("TAMPERED_REPORT", "tampered-report.json"),
)


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


class CalibrationDossierAttestationEvidence(ContractModel):
    role: Literal[
        "KNOWN_GOOD_DOSSIER",
        "TAMPERED_DOSSIER",
        "KNOWN_GOOD_REPORT",
        "TAMPERED_REPORT",
    ]
    filename: str = Field(pattern=r"^[a-z0-9-]+\.json$")
    bytes: int = Field(gt=0)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class CalibrationDossierCIAttestation(ContractModel):
    schema_version: Literal[
        "alpaca-calibration-dossier-ci-attestation-1.0.0"
    ] = ATTESTATION_SCHEMA
    generated_at: datetime
    commit_sha: str = Field(pattern=r"^[a-f0-9]{40}$")
    workflow_run_id: str = Field(pattern=r"^[0-9]+$")
    repository: str = Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
    git_ref: str = Field(min_length=1, max_length=240)
    workflow_file: Literal[".github/workflows/ci.yml"] = (
        ".github/workflows/ci.yml"
    )
    verifier_schema_version: Literal[
        "alpaca-calibration-dossier-verification-1.0.0"
    ] = VERIFICATION_SCHEMA
    gate_result: Literal["PASS"] = "PASS"
    known_good_expected_exit: Literal[0] = 0
    tampered_expected_exit: Literal[1] = 1
    artifact_retention_days: Literal[30] = 30
    evidence: list[CalibrationDossierAttestationEvidence] = Field(
        min_length=4, max_length=4
    )
    report_scope: Literal["CALIBRATION_DOSSIER_CI_ATTESTATION"] = (
        "CALIBRATION_DOSSIER_CI_ATTESTATION"
    )
    uploaded_by_verifier: Literal[False] = False
    imported: Literal[False] = False
    persisted_to_aegis: Literal[False] = False
    calibration_authority_granted: Literal[False] = False
    broker_mutation: Literal[False] = False
    order_action_authorized: Literal[False] = False
    live_capital_authorized: Literal[False] = False
    attestation_hash: str = Field(pattern=r"^[a-f0-9]{64}$")

    @field_validator("generated_at")
    @classmethod
    def generated_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("attestation generated_at must include a timezone")
        return value

    @model_validator(mode="after")
    def evidence_and_hash_are_exact(self) -> CalibrationDossierCIAttestation:
        expected_roles = [role for role, _ in EVIDENCE_FILES]
        expected_files = [filename for _, filename in EVIDENCE_FILES]
        if [item.role for item in self.evidence] != expected_roles:
            raise ValueError("attestation evidence role order is invalid")
        if [item.filename for item in self.evidence] != expected_files:
            raise ValueError("attestation evidence filenames are invalid")
        material = self.model_dump(mode="json", exclude={"attestation_hash"})
        expected = hashlib.sha256(_canonical_bytes(material)).hexdigest()
        if self.attestation_hash != expected:
            raise ValueError("calibration dossier CI attestation hash is invalid")
        return self


def _load_report(path: Path, *, expected_valid: bool) -> dict[str, object]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"attestation report unreadable: {path.name}") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != VERIFICATION_SCHEMA
        or payload.get("valid") is not expected_valid
        or payload.get("uploaded") is not False
        or payload.get("imported") is not False
        or payload.get("persisted") is not False
        or payload.get("authority_granted") is not False
        or not isinstance(payload.get("checks"), list)
        or not payload["checks"]
    ):
        raise ValueError(f"attestation report semantics invalid: {path.name}")
    checks = payload["checks"]
    if expected_valid and any(item.get("passed") is not True for item in checks):
        raise ValueError("known-good report contains a failed check")
    if not expected_valid and not any(
        item.get("passed") is False for item in checks
    ):
        raise ValueError("tampered report does not contain a failed check")
    return payload


def build_attestation(
    artifact_dir: Path,
    *,
    commit_sha: str,
    workflow_run_id: str,
    repository: str,
    git_ref: str,
    generated_at: datetime,
) -> CalibrationDossierCIAttestation:
    _load_report(artifact_dir / "known-good-report.json", expected_valid=True)
    _load_report(artifact_dir / "tampered-report.json", expected_valid=False)
    evidence = []
    for role, filename in EVIDENCE_FILES:
        path = artifact_dir / filename
        try:
            content = path.read_bytes()
        except OSError as exc:
            raise ValueError(f"attestation evidence missing: {filename}") from exc
        evidence.append(
            CalibrationDossierAttestationEvidence(
                role=role,
                filename=filename,
                bytes=len(content),
                sha256=hashlib.sha256(content).hexdigest(),
            )
        )
    material = {
        "schema_version": ATTESTATION_SCHEMA,
        "generated_at": generated_at,
        "commit_sha": commit_sha,
        "workflow_run_id": workflow_run_id,
        "repository": repository,
        "git_ref": git_ref,
        "workflow_file": ".github/workflows/ci.yml",
        "verifier_schema_version": VERIFICATION_SCHEMA,
        "gate_result": "PASS",
        "known_good_expected_exit": 0,
        "tampered_expected_exit": 1,
        "artifact_retention_days": 30,
        "evidence": evidence,
        "report_scope": "CALIBRATION_DOSSIER_CI_ATTESTATION",
        "uploaded_by_verifier": False,
        "imported": False,
        "persisted_to_aegis": False,
        "calibration_authority_granted": False,
        "broker_mutation": False,
        "order_action_authorized": False,
        "live_capital_authorized": False,
    }
    draft = CalibrationDossierCIAttestation.model_construct(
        **material, attestation_hash="0" * 64
    )
    attestation_hash = hashlib.sha256(
        _canonical_bytes(
            draft.model_dump(mode="json", exclude={"attestation_hash"})
        )
    ).hexdigest()
    return CalibrationDossierCIAttestation.model_validate(
        {**material, "attestation_hash": attestation_hash}
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact-dir", type=Path, required=True)
    parser.add_argument("--commit-sha", default=os.environ.get("GITHUB_SHA"))
    parser.add_argument(
        "--workflow-run-id", default=os.environ.get("GITHUB_RUN_ID")
    )
    parser.add_argument(
        "--repository", default=os.environ.get("GITHUB_REPOSITORY")
    )
    parser.add_argument("--git-ref", default=os.environ.get("GITHUB_REF"))
    parser.add_argument("--output", type=Path)
    arguments = parser.parse_args()
    required = {
        "commit_sha": arguments.commit_sha,
        "workflow_run_id": arguments.workflow_run_id,
        "repository": arguments.repository,
        "git_ref": arguments.git_ref,
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        parser.error(f"missing CI identity: {', '.join(missing)}")
    attestation = build_attestation(
        arguments.artifact_dir,
        commit_sha=arguments.commit_sha,
        workflow_run_id=arguments.workflow_run_id,
        repository=arguments.repository,
        git_ref=arguments.git_ref,
        generated_at=datetime.now(timezone.utc),
    )
    output = arguments.output or (
        arguments.artifact_dir / "calibration-dossier-attestation.json"
    )
    output.write_text(
        json.dumps(
            attestation.model_dump(mode="json"), indent=2, sort_keys=True
        )
        + "\n",
        encoding="utf-8",
    )
    print(attestation.attestation_hash)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
