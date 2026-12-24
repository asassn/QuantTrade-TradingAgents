from __future__ import annotations

import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from tests.calibration_dossier_ci_fixtures import write_fixture_pair
from tradingagents.platform.alpaca_position_intelligence import (
    AlpacaCalibrationDossierVerificationCheck,
    AlpacaCalibrationDossierVerificationReport,
)
from tradingagents.platform.calibration_dossier_attestation import (
    CalibrationDossierCIAttestation,
    build_attestation,
)
from tradingagents.platform.verify_calibration_dossier import (
    EXIT_INPUT_ERROR,
    EXIT_INVALID,
    EXIT_VALID,
    main,
)


class CalibrationDossierCliTests(unittest.TestCase):
    @staticmethod
    def _write(directory: str, content: str) -> Path:
        path = Path(directory) / "dossier.json"
        path.write_text(content, encoding="utf-8")
        return path

    def test_valid_dossier_returns_zero_and_human_boundary(self) -> None:
        report = AlpacaCalibrationDossierVerificationReport(
            valid=True,
            dossier_state="PAPER_CANDIDATE_ACTIVATED",
            dossier_hash="a" * 64,
            checks=[
                AlpacaCalibrationDossierVerificationCheck(
                    code="DOSSIER_INTEGRITY",
                    passed=True,
                    detail="All protected integrity checks passed.",
                )
            ],
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = self._write(temporary, "{}")
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch(
                "tradingagents.platform.verify_calibration_dossier."
                "verify_calibration_decision_dossier",
                return_value=report,
            ):
                result = main([str(path)], stdout=stdout, stderr=stderr)
        self.assertEqual(result, EXIT_VALID)
        self.assertEqual(stderr.getvalue(), "")
        self.assertIn("Calibration dossier: VALID", stdout.getvalue())
        self.assertIn("[PASS] DOSSIER_INTEGRITY", stdout.getvalue())
        self.assertIn("no upload, import, or persistence", stdout.getvalue())
        self.assertIn("no calibration, broker, order", stdout.getvalue())

    def test_invalid_dossier_returns_one_and_json_report(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = self._write(temporary, "{}")
            stdout, stderr = io.StringIO(), io.StringIO()
            result = main(
                [str(path), "--json"], stdout=stdout, stderr=stderr
            )
        payload = json.loads(stdout.getvalue())
        self.assertEqual(result, EXIT_INVALID)
        self.assertEqual(stderr.getvalue(), "")
        self.assertFalse(payload["valid"])
        self.assertEqual(
            payload["report_scope"],
            "LOCAL_CALIBRATION_DOSSIER_VERIFICATION",
        )
        self.assertFalse(payload["uploaded"])
        self.assertFalse(payload["imported"])
        self.assertFalse(payload["persisted"])
        self.assertFalse(payload["authority_granted"])

    def test_malformed_json_returns_two_without_verification(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = self._write(temporary, "{not-json")
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch(
                "tradingagents.platform.verify_calibration_dossier."
                "verify_calibration_decision_dossier"
            ) as verifier:
                result = main([str(path)], stdout=stdout, stderr=stderr)
        self.assertEqual(result, EXIT_INPUT_ERROR)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("file_is_not_valid_json", stderr.getvalue())
        self.assertIn("No file was uploaded", stderr.getvalue())
        verifier.assert_not_called()

    def test_missing_file_returns_machine_readable_input_error(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        result = main(
            ["/definitely/missing/aegis-dossier.json", "--json"],
            stdout=stdout,
            stderr=stderr,
        )
        payload = json.loads(stdout.getvalue())
        self.assertEqual(result, EXIT_INPUT_ERROR)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(payload["input_error"], "file_not_readable")
        self.assertFalse(payload["authority_granted"])

    def test_ci_fixture_pair_enforces_valid_and_tampered_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            good_path, tampered_path = write_fixture_pair(Path(temporary))
            good_output, bad_output = io.StringIO(), io.StringIO()
            good_result = main(
                [str(good_path), "--json"],
                stdout=good_output,
                stderr=io.StringIO(),
            )
            bad_result = main(
                [str(tampered_path), "--json"],
                stdout=bad_output,
                stderr=io.StringIO(),
            )
        self.assertEqual(good_result, EXIT_VALID)
        self.assertEqual(bad_result, EXIT_INVALID)
        self.assertTrue(json.loads(good_output.getvalue())["valid"])
        self.assertFalse(json.loads(bad_output.getvalue())["valid"])

    @staticmethod
    def _write_ci_reports(directory: Path) -> None:
        good_path = directory / "known-good-dossier.json"
        tampered_path = directory / "tampered-dossier.json"
        with (directory / "known-good-report.json").open(
            "w", encoding="utf-8"
        ) as good_report:
            result = main(
                [str(good_path), "--json"],
                stdout=good_report,
                stderr=io.StringIO(),
            )
            if result != EXIT_VALID:
                raise AssertionError("known-good fixture did not validate")
        with (directory / "tampered-report.json").open(
            "w", encoding="utf-8"
        ) as tampered_report:
            result = main(
                [str(tampered_path), "--json"],
                stdout=tampered_report,
                stderr=io.StringIO(),
            )
            if result != EXIT_INVALID:
                raise AssertionError("tampered fixture was not rejected")

    def test_ci_attestation_binds_identity_evidence_and_hash(self) -> None:
        generated_at = datetime(2027, 2, 1, 16, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            write_fixture_pair(directory)
            self._write_ci_reports(directory)
            attestation = build_attestation(
                directory,
                commit_sha="a" * 40,
                workflow_run_id="123456",
                repository="aegis/TradingAgents",
                git_ref="refs/heads/main",
                generated_at=generated_at,
            )
        self.assertEqual(attestation.gate_result, "PASS")
        self.assertEqual(attestation.known_good_expected_exit, 0)
        self.assertEqual(attestation.tampered_expected_exit, 1)
        self.assertEqual(len(attestation.evidence), 4)
        self.assertEqual(len(attestation.attestation_hash), 64)
        self.assertFalse(attestation.calibration_authority_granted)
        self.assertFalse(attestation.broker_mutation)
        self.assertFalse(attestation.order_action_authorized)
        self.assertFalse(attestation.live_capital_authorized)
        tampered = attestation.model_dump(mode="json")
        tampered["workflow_run_id"] = "999999"
        with self.assertRaises(ValueError):
            CalibrationDossierCIAttestation.model_validate(tampered)

    def test_ci_attestation_rejects_false_negative_report(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            write_fixture_pair(directory)
            self._write_ci_reports(directory)
            report_path = directory / "tampered-report.json"
            report = json.loads(report_path.read_text(encoding="utf-8"))
            report["valid"] = True
            report_path.write_text(json.dumps(report), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "semantics invalid"):
                build_attestation(
                    directory,
                    commit_sha="a" * 40,
                    workflow_run_id="123456",
                    repository="aegis/TradingAgents",
                    git_ref="refs/heads/main",
                    generated_at=datetime(
                        2027, 2, 1, 16, 0, tzinfo=timezone.utc
                    ),
                )


if __name__ == "__main__":
    unittest.main()
