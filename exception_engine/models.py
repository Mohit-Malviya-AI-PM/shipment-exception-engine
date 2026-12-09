"""Canonical data model.

Every source (carrier webhook, carrier file feed, sensor feed) is mapped into
these types before anything else touches the data. Downstream code never sees
a carrier's raw shape, only the canonical one plus the raw code for audit.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Optional


class Status(str, Enum):
    CREATED = "CREATED"
    PICKED_UP = "PICKED_UP"
    IN_TRANSIT = "IN_TRANSIT"
    CUSTOMS_HOLD = "CUSTOMS_HOLD"
    OUT_FOR_DELIVERY = "OUT_FOR_DELIVERY"
    DELIVERED = "DELIVERED"
    RETURNED = "RETURNED"
    UNKNOWN = "UNKNOWN"  # an unmapped carrier code: never silently dropped


# Progress rank. Two statuses can share a rank (a customs hold is still "in transit").
RANK = {
    Status.CREATED: 0,
    Status.PICKED_UP: 1,
    Status.IN_TRANSIT: 2,
    Status.CUSTOMS_HOLD: 2,
    Status.OUT_FOR_DELIVERY: 3,
    Status.DELIVERED: 4,
    Status.RETURNED: 4,
}
TERMINAL = {Status.DELIVERED, Status.RETURNED}


def utc(dt: datetime) -> datetime:
    """Normalize to timezone-aware UTC. Naive datetimes are rejected on purpose."""
    if dt.tzinfo is None:
        raise ValueError("naive datetime: every timestamp must carry a UTC offset")
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class ShipmentEvent:
    source: str
    tracking_number: str
    status: Status
    raw_code: str
    event_time: datetime
    location: Optional[str] = None

    @property
    def idempotency_key(self) -> str:
        # Same carrier, same parcel, same code, same moment = same fact.
        return f"{self.source}|{self.tracking_number}|{self.raw_code}|{self.event_time.isoformat()}"


@dataclass(frozen=True)
class SensorReading:
    device_id: str
    ts: datetime
    temp_c: float
    lat: Optional[float] = None
    lon: Optional[float] = None


@dataclass
class Shipment:
    shipment_id: str
    tracking_numbers: list[str]
    device_id: Optional[str]
    po_number: Optional[str]
    temp_min_c: float
    temp_max_c: float
    max_excursion_minutes: int
    clinical: bool
    dest_lat: float
    dest_lon: float
    description: str = ""


@dataclass
class ExceptionRecord:
    shipment_id: Optional[str]
    kind: str
    severity: str  # "low" | "medium" | "high"
    detail: str
    evidence: dict = field(default_factory=dict)
