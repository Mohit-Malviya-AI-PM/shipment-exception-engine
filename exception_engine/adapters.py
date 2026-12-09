"""Source adapters: one per integration, each mapping a messy feed to the canonical model.

Carrier A pushes signed JSON webhooks. Carrier B drops a CSV file with local
times and free-text statuses. The sensor vendor sends JSON lines. Bad input is
quarantined with a reason instead of crashing the batch or being dropped.
"""
from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .models import SensorReading, ShipmentEvent, Status, utc


class SignatureError(Exception):
    pass


@dataclass
class AdapterResult:
    events: list = field(default_factory=list)
    quarantined: list = field(default_factory=list)  # (raw, reason)


# ---------- Carrier A: signed JSON webhook ----------
CARRIER_A_CODES = {
    "PU": Status.PICKED_UP,
    "IT": Status.IN_TRANSIT,
    "CH": Status.CUSTOMS_HOLD,
    "OD": Status.OUT_FOR_DELIVERY,
    "DL": Status.DELIVERED,
    "RT": Status.RETURNED,
}


def sign(body: bytes, secret: bytes) -> str:
    return hmac.new(secret, body, hashlib.sha256).hexdigest()


def parse_carrier_a(body: bytes, signature: str, secret: bytes) -> AdapterResult:
    """Verify the HMAC over the raw bytes first, then parse. Never parse unverified input."""
    if not hmac.compare_digest(sign(body, secret), signature or ""):
        raise SignatureError("carrier_a webhook signature mismatch")
    out = AdapterResult()
    payload = json.loads(body)
    for item in payload if isinstance(payload, list) else [payload]:
        try:
            code = str(item["code"]).strip().upper()
            out.events.append(ShipmentEvent(
                source="carrier_a",
                tracking_number=str(item["tracking"]).strip(),
                status=CARRIER_A_CODES.get(code, Status.UNKNOWN),
                raw_code=code,
                event_time=utc(datetime.fromisoformat(item["ts"])),
                location=item.get("loc"),
            ))
        except (KeyError, ValueError, TypeError) as exc:
            out.quarantined.append((item, f"carrier_a: {exc}"))
    return out


# ---------- Carrier B: CSV file feed with local times and free text ----------
CARRIER_B_TEXT = {
    "picked up": Status.PICKED_UP,
    "in transit": Status.IN_TRANSIT,
    "held at customs": Status.CUSTOMS_HOLD,
    "out for delivery": Status.OUT_FOR_DELIVERY,
    "delivered": Status.DELIVERED,
    "returned to sender": Status.RETURNED,
}


def parse_carrier_b_csv(text: str) -> AdapterResult:
    out = AdapterResult()
    for row in csv.DictReader(io.StringIO(text)):
        try:
            raw = (row.get("status_text") or "").strip()
            local = datetime.strptime(row["event_local_time"].strip(), "%m/%d/%Y %H:%M")
            offset = timedelta(hours=float(row["utc_offset_hours"]))
            out.events.append(ShipmentEvent(
                source="carrier_b",
                tracking_number=row["tracking_no"].strip(),
                status=CARRIER_B_TEXT.get(raw.lower(), Status.UNKNOWN),
                raw_code=raw,
                event_time=utc(local.replace(tzinfo=timezone(offset))),
                location=(row.get("city") or "").strip() or None,
            ))
        except (KeyError, ValueError, TypeError) as exc:
            out.quarantined.append((dict(row), f"carrier_b: {exc}"))
    return out


# ---------- Sensor feed: JSON lines ----------
def parse_sensor_lines(text: str) -> tuple[list[SensorReading], list]:
    readings, quarantined = [], []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            d = json.loads(line)
            readings.append(SensorReading(
                device_id=d["device"],
                ts=utc(datetime.fromisoformat(d["ts"])),
                temp_c=float(d["temp_c"]),
                lat=d.get("lat"),
                lon=d.get("lon"),
            ))
        except (KeyError, ValueError, TypeError) as exc:
            quarantined.append((line, f"sensor: {exc}"))
    return readings, quarantined
