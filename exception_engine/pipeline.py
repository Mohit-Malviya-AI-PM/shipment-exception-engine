"""Wires the pieces together: ingest (See), evaluate (Predict), act (Act), with every step audited."""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from .adapters import SignatureError, parse_carrier_a, parse_carrier_b_csv, parse_sensor_lines
from .agent import ExceptionAgent
from .audit import AuditLog
from .models import ExceptionRecord, Shipment
from .rules import evaluate
from .store import EventStore


@dataclass
class IngestStats:
    new: int = 0
    duplicates: int = 0
    quarantined: list = field(default_factory=list)


class Pipeline:
    def __init__(self, store: EventStore, agent: ExceptionAgent, carrier_a_secret: bytes):
        self.store, self.agent, self.secret = store, agent, carrier_a_secret
        self.audit: AuditLog = agent.audit
        self.stats = IngestStats()

    def register(self, shipments: list[Shipment]) -> None:
        for s in shipments:
            self.store.register_shipment(s)

    def _record(self, events, quarantined, now: Optional[datetime]) -> None:
        for e in events:
            if self.store.add_event(e, now):
                self.stats.new += 1
            else:
                self.stats.duplicates += 1
        self.stats.quarantined += quarantined

    def ingest_carrier_a(self, body: bytes, signature: str, now: Optional[datetime] = None) -> None:
        res = parse_carrier_a(body, signature, self.secret)  # raises SignatureError: return 401, don't store
        self._record(res.events, res.quarantined, now)

    def ingest_carrier_a_queue(self, queue_text: str, now: Optional[datetime] = None) -> int:
        """Consume lines written by the TypeScript webhook gateway. Each body is re-verified here,
        so a tampered queue file can't inject events. Returns how many lines were rejected."""
        rejected = 0
        for line in queue_text.splitlines():
            if not line.strip():
                continue
            item = json.loads(line)
            try:
                self.ingest_carrier_a(base64.b64decode(item["body_b64"]), item["signature"], now)
            except SignatureError:
                rejected += 1
                self.stats.quarantined.append((item, "queue: signature mismatch"))
        return rejected

    def ingest_carrier_b(self, csv_text: str, now: Optional[datetime] = None) -> None:
        res = parse_carrier_b_csv(csv_text)
        self._record(res.events, res.quarantined, now)

    def ingest_sensors(self, lines: str) -> None:
        readings, quarantined = parse_sensor_lines(lines)
        for r in readings:
            if self.store.add_reading(r):
                self.stats.new += 1
            else:
                self.stats.duplicates += 1
        self.stats.quarantined += quarantined

    def run(self, now: datetime) -> list[tuple[ExceptionRecord, list[str]]]:
        out = []
        for exc in evaluate(self.store, now):
            self.audit.append("system:rules", "exception_detected", exc.shipment_id,
                              after={"kind": exc.kind, "severity": exc.severity, "evidence": exc.evidence},
                              reason=exc.detail, now=now)
            row = self.store.shipment(exc.shipment_id) if exc.shipment_id else None
            clinical = bool(row["clinical"]) if row else True  # unknown shipment: treat as high stakes
            out.append((exc, self.agent.handle(exc, clinical, now)))
        return out
