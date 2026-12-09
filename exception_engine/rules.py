"""Exception detection ("Predict" before it reaches a patient).

Each rule reads only canonical data from the store and returns ExceptionRecords with the evidence
that triggered them, so a person or the agent can act without re-deriving anything.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta

from .excursion import find_excursions, find_gaps, mkt_c
from .models import TERMINAL, ExceptionRecord, Status
from .store import EventStore

STALL_HOURS = 12
MAX_SENSOR_GAP = timedelta(minutes=30)
CONFLICT_KM = 5.0


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def evaluate(store: EventStore, now: datetime) -> list[ExceptionRecord]:
    found: list[ExceptionRecord] = []
    for sid in store.shipment_ids():
        found += _evaluate_shipment(store, sid, now)
    for dev in store.unlinked_devices():
        found.append(ExceptionRecord(None, "UNLINKED_TRACKER", "high",
                                     f"Sensor {dev} is reporting but is not linked to any shipment",
                                     {"device_id": dev}))
    for row in store.unlinked_events():
        found.append(ExceptionRecord(None, "UNLINKED_TRACKING_NUMBER", "medium",
                                     f"{row['source']} sent {row['tracking_number']} with no matching shipment",
                                     {"tracking_number": row["tracking_number"], "source": row["source"]}))
    return found


def _evaluate_shipment(store: EventStore, sid: str, now: datetime) -> list[ExceptionRecord]:
    s = store.shipment(sid)
    out: list[ExceptionRecord] = []
    status, last_time, anomalies = store.derive_state(sid)

    for a in anomalies:
        kind = {"unknown_code": "UNKNOWN_STATUS_CODE", "after_terminal": "EVENT_AFTER_TERMINAL",
                "regression": "STATUS_REGRESSION"}[a["type"]]
        if a["type"] == "unknown_code":
            detail = f"{a['source']} sent unmapped status '{a['raw_code']}'; add it to the adapter map"
        elif a["type"] == "after_terminal":
            detail = f"{a['source']} reported {a['status']} at {a['event_time']} after a terminal status"
        else:
            detail = f"status went from {a['from']} back to {a['to']} at {a['event_time']}; kept {a['from']}"
        out.append(ExceptionRecord(sid, kind, "medium", detail, a))

    if status not in TERMINAL and last_time and now - last_time > timedelta(hours=STALL_HOURS):
        hours = round((now - last_time).total_seconds() / 3600, 1)
        out.append(ExceptionRecord(sid, "STALLED", "high" if s["clinical"] else "medium",
                                   f"No carrier scan for {hours}h while {status.value}",
                                   {"last_event_time": last_time.isoformat(), "status": status.value}))

    device = _device_for(store, sid)
    if device:
        readings = store.readings_for_device(device)
        if readings:
            for ex in find_excursions(readings, s["temp_min_c"], s["temp_max_c"]):
                over = ex.minutes > s["max_excursion_minutes"] or not ex.recovered
                out.append(ExceptionRecord(
                    sid, "TEMP_EXCURSION",
                    "high" if over and s["clinical"] else ("medium" if over else "low"),
                    f"{ex.minutes:.0f} min outside {s['temp_min_c']}-{s['temp_max_c']}C, peak {ex.peak_c}C "
                    f"(allowed {s['max_excursion_minutes']} min)",
                    {"start": ex.start.isoformat(), "end": ex.end.isoformat(), "minutes": round(ex.minutes, 1),
                     "peak_c": ex.peak_c, "recovered": ex.recovered,
                     "mkt_c": round(mkt_c([r.temp_c for r in readings]), 2)}))
            for g in find_gaps(readings, MAX_SENSOR_GAP):
                out.append(ExceptionRecord(sid, "SENSOR_DATA_GAP", "medium",
                                           f"No sensor data for {g.minutes:.0f} min",
                                           {"start": g.start.isoformat(), "end": g.end.isoformat()}))
            # Source conflict: carrier says delivered, GPS after delivery says far from destination.
            if status is Status.DELIVERED and last_time:
                after = [r for r in readings if r.ts >= last_time and r.lat is not None]
                if after:
                    km = haversine_km(after[-1].lat, after[-1].lon, s["dest_lat"], s["dest_lon"])
                    if km > CONFLICT_KM:
                        out.append(ExceptionRecord(
                            sid, "STATUS_CONFLICT", "high",
                            f"Carrier says DELIVERED but tracker is {km:.1f} km from destination",
                            {"km_from_destination": round(km, 1), "delivered_at": last_time.isoformat(),
                             "last_gps_at": after[-1].ts.isoformat()}))
    return out


def _device_for(store: EventStore, sid: str):
    row = store.db.execute("SELECT external_id FROM crosswalk WHERE id_type='device' AND shipment_id=?",
                           (sid,)).fetchone()
    return row["external_id"] if row else None
