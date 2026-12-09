"""Event store on SQLite.

Design rules:
- The event log is append-only. Current state is derived from it, never stored as a mutable field.
- Idempotency: the primary key is the event's idempotency key, so a redelivered webhook or a
  re-sent file is a no-op (at-least-once delivery becomes effectively-once processing).
- Event time and ingest time are stored separately. Order is decided by event time.
- A terminal status (DELIVERED, RETURNED) is never overwritten by an older or lower-rank event.
  A later contradicting event is kept and surfaced as an anomaly, not silently applied.
- Entity resolution goes through a crosswalk: tracking numbers, device IDs and PO numbers all
  resolve to one canonical shipment ID.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Optional

from .models import RANK, TERMINAL, SensorReading, Shipment, ShipmentEvent, Status

SCHEMA = """
CREATE TABLE IF NOT EXISTS shipments (
    shipment_id TEXT PRIMARY KEY,
    temp_min_c REAL, temp_max_c REAL, max_excursion_minutes INTEGER,
    clinical INTEGER, dest_lat REAL, dest_lon REAL, description TEXT
);
CREATE TABLE IF NOT EXISTS crosswalk (
    external_id TEXT NOT NULL,
    id_type TEXT NOT NULL CHECK (id_type IN ('tracking', 'device', 'po')),
    shipment_id TEXT NOT NULL REFERENCES shipments(shipment_id),
    PRIMARY KEY (id_type, external_id)
);
CREATE TABLE IF NOT EXISTS events (
    idem_key TEXT PRIMARY KEY,
    shipment_id TEXT,              -- NULL when the tracking number is not linked yet
    source TEXT NOT NULL,
    tracking_number TEXT NOT NULL,
    status TEXT NOT NULL,
    raw_code TEXT NOT NULL,
    event_time TEXT NOT NULL,      -- UTC ISO-8601, when it happened
    ingest_time TEXT NOT NULL,     -- UTC ISO-8601, when we learned it
    location TEXT
);
CREATE INDEX IF NOT EXISTS ix_events_shipment_time ON events (shipment_id, event_time);
CREATE TABLE IF NOT EXISTS readings (
    device_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    temp_c REAL NOT NULL,
    lat REAL, lon REAL,
    PRIMARY KEY (device_id, ts)     -- dedupes sensor backfill after a reconnect
);
"""


class EventStore:
    def __init__(self, path: str = ":memory:"):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    # ---------- shipments and entity resolution ----------
    def register_shipment(self, s: Shipment) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO shipments VALUES (?,?,?,?,?,?,?,?)",
            (s.shipment_id, s.temp_min_c, s.temp_max_c, s.max_excursion_minutes,
             int(s.clinical), s.dest_lat, s.dest_lon, s.description),
        )
        for t in s.tracking_numbers:
            self.link("tracking", t, s.shipment_id)
        if s.device_id:
            self.link("device", s.device_id, s.shipment_id)
        if s.po_number:
            self.link("po", s.po_number, s.shipment_id)
        self.db.commit()

    def link(self, id_type: str, external_id: str, shipment_id: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO crosswalk VALUES (?,?,?)", (external_id, id_type, shipment_id))
        # Backfill: events that arrived before the link existed now resolve too.
        if id_type == "tracking":
            self.db.execute(
                "UPDATE events SET shipment_id=? WHERE tracking_number=? AND shipment_id IS NULL",
                (shipment_id, external_id),
            )
        self.db.commit()

    def resolve(self, id_type: str, external_id: str) -> Optional[str]:
        row = self.db.execute(
            "SELECT shipment_id FROM crosswalk WHERE id_type=? AND external_id=?", (id_type, external_id)
        ).fetchone()
        return row["shipment_id"] if row else None

    def shipment(self, shipment_id: str) -> sqlite3.Row:
        return self.db.execute("SELECT * FROM shipments WHERE shipment_id=?", (shipment_id,)).fetchone()

    def shipment_ids(self) -> list[str]:
        return [r["shipment_id"] for r in self.db.execute("SELECT shipment_id FROM shipments ORDER BY 1")]

    # ---------- ingestion ----------
    def add_event(self, e: ShipmentEvent, now: Optional[datetime] = None) -> bool:
        """Returns True if new, False if it was a duplicate (idempotent replay)."""
        now = now or datetime.now(timezone.utc)
        cur = self.db.execute(
            "INSERT OR IGNORE INTO events VALUES (?,?,?,?,?,?,?,?,?)",
            (e.idempotency_key, self.resolve("tracking", e.tracking_number), e.source,
             e.tracking_number, e.status.value, e.raw_code, e.event_time.isoformat(),
             now.isoformat(), e.location),
        )
        self.db.commit()
        return cur.rowcount == 1

    def add_reading(self, r: SensorReading) -> bool:
        cur = self.db.execute(
            "INSERT OR IGNORE INTO readings VALUES (?,?,?,?,?)",
            (r.device_id, r.ts.isoformat(), r.temp_c, r.lat, r.lon),
        )
        self.db.commit()
        return cur.rowcount == 1

    # ---------- reads ----------
    def events_for(self, shipment_id: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM events WHERE shipment_id=? ORDER BY event_time, ingest_time", (shipment_id,)
        ).fetchall()

    def unlinked_events(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM events WHERE shipment_id IS NULL").fetchall()

    def readings_for_device(self, device_id: str) -> list[SensorReading]:
        rows = self.db.execute("SELECT * FROM readings WHERE device_id=? ORDER BY ts", (device_id,)).fetchall()
        return [SensorReading(r["device_id"], datetime.fromisoformat(r["ts"]), r["temp_c"], r["lat"], r["lon"])
                for r in rows]

    def unlinked_devices(self) -> list[str]:
        rows = self.db.execute(
            "SELECT DISTINCT device_id FROM readings WHERE device_id NOT IN "
            "(SELECT external_id FROM crosswalk WHERE id_type='device')"
        ).fetchall()
        return [r["device_id"] for r in rows]

    def derive_state(self, shipment_id: str) -> tuple[Status, Optional[datetime], list[dict]]:
        """Replay the log in event-time order. Returns (status, last event time, anomalies)."""
        status, last_time, anomalies = Status.CREATED, None, []
        for row in self.events_for(shipment_id):
            s, t = Status(row["status"]), datetime.fromisoformat(row["event_time"])
            if s is Status.UNKNOWN:
                anomalies.append({"type": "unknown_code", "raw_code": row["raw_code"], "source": row["source"],
                                  "event_time": row["event_time"]})
                last_time = t
                continue
            if status in TERMINAL and s not in TERMINAL:
                anomalies.append({"type": "after_terminal", "status": s.value, "event_time": row["event_time"],
                                  "source": row["source"]})
                continue
            if RANK[s] < RANK[status]:
                # An older-looking status with a newer timestamp: keep progress, surface it.
                anomalies.append({"type": "regression", "from": status.value, "to": s.value,
                                  "event_time": row["event_time"]})
                continue
            status, last_time = s, t
        return status, last_time, anomalies
