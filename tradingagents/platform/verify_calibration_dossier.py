"""Offline verifier for an exported Aegis calibration decision dossier.

The command reads one local JSON file, validates it entirely in memory, and
performs no network request, import, persistence, calibration action, broker
mutation, order action, or live-capital authorization.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from tradingagents.platform.alpaca_position_intelligence import (
    AlpacaCalibrationDossierVerificationReport,
    verify_calibration_decision_dossier,
)

EXIT_VALID = 0
EXIT_INVALID = 1
EXIT_INPUT_ERROR = 2
MAX_DOSSIER_BYTES = 15_000_000


def _input_error_payload(message: str) -> dict[str, object]:
    return {
        "schema_version": "alpaca-calibration-dossier-verification-1.0.0",
        "valid": False,
        "dossier_state": None,
        "dossier_hash": None,
        "checks": [
            {"code": "INPUT_ERROR", "passed": False, "detail": message}
        ],
        "input_error": message,
        "report_scope": "LOCAL_CALIBRATION_DOSSIER_VERIFICATION",
        "uploaded": False,
        "imported": False,
        "persisted": False,
        "authority_granted": False,
    }


def _render_human(
    report: AlpacaCalibrationDossierVerificationReport,
) -> str:
    status = "VALID" if report.valid else "INVALID"
    lines = [f"Calibration dossier: {status}"]
    if report.dossier_state:
        lines.append(f"State: {report.dossier_state}")
    if report.dossier_hash:
        lines.append(f"Dossier SHA-256: {report.dossier_hash}")
    lines.append("Checks:")
    for check in report.checks:
        marker = "PASS" if check.passed else "FAIL"
        lines.append(f"  [{marker}] {check.code}: {check.detail}")
    lines.extend(
        [
            "Boundary: local file only; no upload, import, or persistence.",
            "Authority: no calibration, broker, order, or live-capital authority.",
        ]
    )
    return "\n".join(lines)


def _emit_input_error(
    message: str,
    *,
    json_output: bool,
    stdout: TextIO,
    stderr: TextIO,
) -> int:
    if json_output:
        print(
            json.dumps(
                _input_error_payload(message),
                sort_keys=True,
                separators=(",", ":"),
            ),
            file=stdout,
        )
    else:
        print(f"Calibration dossier input error: {message}", file=stderr)
        print(
            "No file was uploaded, imported, persisted, or granted authority.",
            file=stderr,
        )
    return EXIT_INPUT_ERROR


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    output = stdout or sys.stdout
    errors = stderr or sys.stderr
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dossier", type=Path, help="Exported decision dossier JSON")
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit a compact machine-readable verification report",
    )
    args = parser.parse_args(argv)
    path: Path = args.dossier

    try:
        size = path.stat().st_size
    except OSError:
        return _emit_input_error(
            "file_not_readable",
            json_output=args.json_output,
            stdout=output,
            stderr=errors,
        )
    if size > MAX_DOSSIER_BYTES:
        return _emit_input_error(
            "file_exceeds_15_mb_limit",
            json_output=args.json_output,
            stdout=output,
            stderr=errors,
        )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except UnicodeDecodeError:
        return _emit_input_error(
            "file_is_not_utf8",
            json_output=args.json_output,
            stdout=output,
            stderr=errors,
        )
    except json.JSONDecodeError:
        return _emit_input_error(
            "file_is_not_valid_json",
            json_output=args.json_output,
            stdout=output,
            stderr=errors,
        )
    except OSError:
        return _emit_input_error(
            "file_not_readable",
            json_output=args.json_output,
            stdout=output,
            stderr=errors,
        )

    report = verify_calibration_decision_dossier(payload)
    if args.json_output:
        print(
            json.dumps(
                report.model_dump(mode="json"),
                sort_keys=True,
                separators=(",", ":"),
            ),
            file=output,
        )
    else:
        print(_render_human(report), file=output)
    return EXIT_VALID if report.valid else EXIT_INVALID


if __name__ == "__main__":
    raise SystemExit(main())
