"""Restart-safe reconciliation for the read-only Alpaca paper account mirror.

The broker snapshot is the source of truth.  Aegis stores only the already
masked, credential-free response projection so it can detect drift between the
last accepted broker view and the latest read.  Syncing mutates only this local
mirror; it never mutates the broker account.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator

from tradingagents.platform.alpaca_paper_read_only import AlpacaPaperSnapshot
from tradingagents.platform.contracts import ContractModel


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


def broker_snapshot_hash(snapshot: AlpacaPaperSnapshot) -> str:
    payload = snapshot.model_dump(mode="json")
    payload.pop("synced_at", None)
    return hashlib.sha256(_canonical_bytes(payload)).hexdigest()


class AlpacaPaperMirror(ContractModel):
    schema_version: Literal["alpaca-paper-mirror-1.0.0"] = "alpaca-paper-mirror-1.0.0"
    revision: int = Field(ge=1)
    broker_snapshot_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    snapshot: AlpacaPaperSnapshot
    accepted_at: datetime
    source_of_truth: Literal["alpaca_paper"] = "alpaca_paper"
    credentials_persisted: Literal[False] = False
    broker_mutation: Literal[False] = False

    @field_validator("accepted_at")
    @classmethod
    def accepted_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("accepted_at must include a timezone")
        return value


class ReconciliationDifference(ContractModel):
    category: Literal[
        "ACCOUNT",
        "BALANCES",
        "POSITIONS",
        "OPEN_ORDERS",
    ]
    summary: str


class AlpacaPaperReconciliation(ContractModel):
    schema_version: Literal["alpaca-paper-reconciliation-1.0.0"] = (
        "alpaca-paper-reconciliation-1.0.0"
    )
    status: Literal["UNINITIALIZED", "MATCHED", "DRIFT"]
    broker_snapshot_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    mirror_snapshot_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    mirror_revision: int = Field(default=0, ge=0)
    differences: list[ReconciliationDifference]
    broker: AlpacaPaperSnapshot
    checked_at: datetime
    source_of_truth: Literal["alpaca_paper"] = "alpaca_paper"
    local_rehearsal_separate: Literal[True] = True
    broker_mutation: Literal[False] = False
    order_submission_authorized: Literal[False] = False
    live_capital_authorized: Literal[False] = False

    @field_validator("checked_at")
    @classmethod
    def checked_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("checked_at must include a timezone")
        return value


class AlpacaPaperMirrorStore:
    def __init__(
        self,
        root: Path | str,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.root = Path(root).resolve()
        self.path = self.root / "mirror.json"
        self.now = now or (lambda: datetime.now(timezone.utc))

    def mirror(self) -> AlpacaPaperMirror | None:
        if not self.path.exists():
            return None
        return AlpacaPaperMirror.model_validate_json(self.path.read_text())

    def inspect(self, broker: AlpacaPaperSnapshot) -> AlpacaPaperReconciliation:
        mirror = self.mirror()
        current_hash = broker_snapshot_hash(broker)
        if mirror is None:
            return AlpacaPaperReconciliation(
                status="UNINITIALIZED",
                broker_snapshot_hash=current_hash,
                differences=[],
                broker=broker,
                checked_at=self.now(),
            )
        differences = self._differences(mirror.snapshot, broker)
        return AlpacaPaperReconciliation(
            status="MATCHED" if not differences else "DRIFT",
            broker_snapshot_hash=current_hash,
            mirror_snapshot_hash=mirror.broker_snapshot_hash,
            mirror_revision=mirror.revision,
            differences=differences,
            broker=broker,
            checked_at=self.now(),
        )

    def sync(self, broker: AlpacaPaperSnapshot) -> AlpacaPaperReconciliation:
        current = self.mirror()
        mirror = AlpacaPaperMirror(
            revision=(current.revision if current else 0) + 1,
            broker_snapshot_hash=broker_snapshot_hash(broker),
            snapshot=broker,
            accepted_at=self.now(),
        )
        self._write(mirror)
        return AlpacaPaperReconciliation(
            status="MATCHED",
            broker_snapshot_hash=mirror.broker_snapshot_hash,
            mirror_snapshot_hash=mirror.broker_snapshot_hash,
            mirror_revision=mirror.revision,
            differences=[],
            broker=broker,
            checked_at=self.now(),
        )

    @staticmethod
    def _differences(
        accepted: AlpacaPaperSnapshot,
        broker: AlpacaPaperSnapshot,
    ) -> list[ReconciliationDifference]:
        differences: list[ReconciliationDifference] = []
        account_fields = (
            "account_reference",
            "account_status",
            "currency",
            "trading_blocked",
            "account_blocked",
        )
        if any(getattr(accepted, name) != getattr(broker, name) for name in account_fields):
            differences.append(
                ReconciliationDifference(
                    category="ACCOUNT",
                    summary="Paper account identity, status, or restriction state changed.",
                )
            )
        balance_fields = ("equity", "last_equity", "cash", "buying_power")
        if any(getattr(accepted, name) != getattr(broker, name) for name in balance_fields):
            differences.append(
                ReconciliationDifference(
                    category="BALANCES",
                    summary="Paper account balances changed since the accepted snapshot.",
                )
            )
        accepted_positions = sorted(
            (item.model_dump(mode="json") for item in accepted.positions),
            key=lambda item: item["symbol"],
        )
        broker_positions = sorted(
            (item.model_dump(mode="json") for item in broker.positions),
            key=lambda item: item["symbol"],
        )
        if accepted_positions != broker_positions:
            differences.append(
                ReconciliationDifference(
                    category="POSITIONS",
                    summary="Paper positions changed since the accepted snapshot.",
                )
            )
        accepted_orders = sorted(
            (item.model_dump(mode="json") for item in accepted.open_orders),
            key=lambda item: (item["symbol"], item["order_reference"]),
        )
        broker_orders = sorted(
            (item.model_dump(mode="json") for item in broker.open_orders),
            key=lambda item: (item["symbol"], item["order_reference"]),
        )
        if accepted_orders != broker_orders:
            differences.append(
                ReconciliationDifference(
                    category="OPEN_ORDERS",
                    summary="Open paper orders changed since the accepted snapshot.",
                )
            )
        return differences

    def _write(self, value: AlpacaPaperMirror) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(prefix=".tmp-", dir=self.root)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(_canonical_bytes(value.model_dump(mode="json")))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_name, self.path)
        finally:
            if os.path.exists(temporary_name):
                os.unlink(temporary_name)
