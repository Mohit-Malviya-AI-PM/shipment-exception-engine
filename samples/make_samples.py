"""Generates the synthetic demo data in this folder. All data is made up; no real customer or shipment."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).parent
ET = timezone(timedelta(hours=-5))

shipments = [
    {"shipment_id": "SHP-1001", "tracking_numbers": ["1Z999AA10123456784"], "device_id": "TRK-001",
     "po_number": "PO-7731", "temp_min_c": 2.0, "temp_max_c": 8.0, "max_excursion_minutes": 30,
     "clinical": True, "dest_lat": 39.9526, "dest_lon": -75.1652,
     "description": "Clinical trial kit, 2-8C, inbound to a Philadelphia site"},
    {"shipment_id": "SHP-1002", "tracking_numbers": ["CB-55501"], "device_id": "TRK-002",
     "po_number": "PO-7740", "temp_min_c": 2.0, "temp_max_c": 8.0, "max_excursion_minutes": 60,
     "clinical": False, "dest_lat": 42.3601, "dest_lon": -71.0589,
     "description": "Commercial refrigerated order, 2-8C, to a Boston pharmacy"},
    {"shipment_id": "SHP-1003", "tracking_numbers": ["1Z999AA10123456785"], "device_id": None,
     "po_number": "PO-7752", "temp_min_c": 15.0, "temp_max_c": 25.0, "max_excursion_minutes": 120,
     "clinical": True, "dest_lat": 40.7128, "dest_lon": -74.0060,
     "description": "Clinical supplies, controlled room temperature, to a New York site"},
]
(HERE / "shipments.json").write_text(json.dumps(shipments, indent=2))

def t(h, m, day=8):
    return datetime(2026, 12, day, h, m, tzinfo=ET).isoformat()

# Carrier A webhook deliveries, in ARRIVAL order (not event order), including a duplicate.
carrier_a = [
    {"tracking": "1Z999AA10123456784", "code": "PU", "ts": t(6, 10), "loc": "Newark, NJ"},
    {"tracking": "1Z999AA10123456784", "code": "IT", "ts": t(8, 30), "loc": "Newark, NJ"},
    {"tracking": "1Z999AA10123456784", "code": "IT", "ts": t(8, 30), "loc": "Newark, NJ"},  # duplicate
    {"tracking": "1Z999AA10123456784", "code": "WX", "ts": t(12, 0), "loc": "Trenton, NJ"},  # unmapped code
    {"tracking": "1Z999AA10123456784", "code": "CH", "ts": t(14, 0), "loc": "Philadelphia, PA"},
    {"tracking": "1Z999AA10123456784", "code": "DL", "ts": t(21, 15), "loc": "Philadelphia, PA"},
    {"tracking": "1Z999AA10123456784", "code": "IT", "ts": t(18, 0), "loc": "Philadelphia, PA"},  # arrives late
    {"tracking": "1Z999AA10123456784", "code": "IT", "ts": t(21, 40), "loc": "Philadelphia, PA"},  # after delivered
    {"tracking": "1Z999AA10123456785", "code": "PU", "ts": t(14, 0, 7), "loc": "Albany, NY"},
    {"tracking": "1Z999AA10123456785", "code": "IT", "ts": t(18, 0, 7), "loc": "Albany, NY"},
    {"tracking": "1Z000UNKNOWN0000001", "code": "PU", "ts": t(9, 0), "loc": "Newark, NJ"},  # not ours yet
]
(HERE / "carrier_a_webhooks.json").write_text(json.dumps(carrier_a, indent=2))

csv_rows = [
    "tracking_no,status_text,event_local_time,utc_offset_hours,city",
    "CB-55501,Picked up ,12/08/2026 07:05,-5,Hartford",
    "CB-55501,In Transit,12/08/2026 09:40,-5,Springfield",
    "CB-55501,Weather delay - MEM,12/08/2026 11:00,-5,Springfield",
    "CB-55501,Delivered,12/08/2026 13:30,-5,Boston",
    "CB-55501,Delivered,13/45/2026 13:30,-5,Boston",  # malformed date: quarantined
]
(HERE / "carrier_b_feed.csv").write_text("\n".join(csv_rows) + "\n")

lines = []
start = datetime(2026, 12, 8, 6, 0, tzinfo=ET)
for i in range(0, 15 * 6 + 3):  # every 10 min, 06:00 to about 21:20
    ts = start + timedelta(minutes=10 * i)
    if datetime(2026, 12, 8, 17, 0, tzinfo=ET) < ts < datetime(2026, 12, 8, 18, 0, tzinfo=ET):
        continue  # sensor lost signal: 60-minute gap
    temp = 5.0 + (0.3 if i % 2 else -0.2)
    if datetime(2026, 12, 8, 14, 10, tzinfo=ET) <= ts < datetime(2026, 12, 8, 15, 0, tzinfo=ET):
        temp = 8.6 + 0.2 * ((ts.minute // 10) % 4)  # warm on the customs dock
    lines.append({"device": "TRK-001", "ts": ts.isoformat(), "temp_c": round(temp, 2),
                  "lat": 39.95, "lon": -75.17})
lines.append(lines[5])  # sensor backfill resends a reading after reconnect: must dedupe
for i in range(0, 12):
    ts = datetime(2026, 12, 8, 12, 0, tzinfo=ET) + timedelta(minutes=20 * i)
    lat, lon = (42.2626, -71.8023)  # tracker still in Worcester after "delivered" in Boston
    lines.append({"device": "TRK-002", "ts": ts.isoformat(), "temp_c": 4.8, "lat": lat, "lon": lon})
for i in range(3):
    ts = datetime(2026, 12, 8, 10, 0, tzinfo=ET) + timedelta(minutes=30 * i)
    lines.append({"device": "TRK-009", "ts": ts.isoformat(), "temp_c": 5.5, "lat": 40.73, "lon": -74.17})
lines.append({"device": "TRK-002", "ts": "not-a-time", "temp_c": 4.0})  # malformed: quarantined
(HERE / "sensor_readings.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n")
print("samples written")
