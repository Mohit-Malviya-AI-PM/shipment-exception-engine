"""Tamper-evident audit trail.

Every action, by a person or by the agent, is appended with the actor, the before and after values,
and a UTC timestamp. Each entry carries the SHA-256 of the previous entry, so editing, deleting or
reordering any entry breaks verification from that point on. Agent actions and human actions go into
the same chain, which is the property a 21 CFR Part 11 style review needs (verify the exact regulatory
requirements before claiming compliance).
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Optional

GENESIS = "0" * 64


def _digest(prev_hash: str, body: dict) -> str:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256((prev_hash + canonical).encode()).hexdigest()


class AuditLog:
    def __init__(self) -> None:
        self.entries: list[dict] = []

    def append(self, actor: str, action: str, shipment_id: Optional[str], before=None, after=None,
               reason: str = "", now: Optional[datetime] = None) -> dict:
        body = {
            "seq": len(self.entries),
            "ts": (now or datetime.now(timezone.utc)).isoformat(),
            "actor": actor,
            "action": action,
            "shipment_id": shipment_id,
            "before": before,
            "after": after,
            "reason": reason,
        }
        prev = self.entries[-1]["hash"] if self.entries else GENESIS
        entry = {**body, "prev_hash": prev, "hash": _digest(prev, body)}
        self.entries.append(entry)
        return entry

    def verify(self) -> tuple[bool, Optional[int]]:
        """Returns (ok, first_bad_seq)."""
        prev = GENESIS
        for i, e in enumerate(self.entries):
            body = {k: e[k] for k in ("seq", "ts", "actor", "action", "shipment_id", "before", "after", "reason")}
            if e["seq"] != i or e["prev_hash"] != prev or e["hash"] != _digest(prev, body):
                return False, i
            prev = e["hash"]
        return True, None

    @property
    def head(self) -> str:
        """Anchor this externally (e.g. in a separate store) to detect truncation of the tail."""
        return self.entries[-1]["hash"] if self.entries else GENESIS
