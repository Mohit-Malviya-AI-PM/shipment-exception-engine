import json
import random
from datetime import datetime, timedelta, timezone

import pytest

from exception_engine.adapters import SignatureError, parse_carrier_a, parse_carrier_b_csv, sign
from exception_engine.agent import ExceptionAgent, LLMPlanner, validate_call
from exception_engine.audit import AuditLog
from exception_engine.excursion import find_excursions, find_gaps, mkt_c
from exception_engine.models import ExceptionRecord, SensorReading, Shipment, ShipmentEvent, Status
from exception_engine.resilience import TokenBucket, TransientError, backoff_delays, with_retry
from exception_engine.rules import evaluate, haversine_km
from exception_engine.store import EventStore

UTC = timezone.utc
T0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


def ship(**kw):
    base = dict(shipment_id="S1", tracking_numbers=["T1"], device_id="D1", po_number="P1", temp_min_c=2.0,
                temp_max_c=8.0, max_excursion_minutes=30, clinical=True, dest_lat=40.0, dest_lon=-75.0)
    base.update(kw)
    return Shipment(**base)


def ev(status, minutes, tracking="T1", code=None):
    return ShipmentEvent("carrier_a", tracking, status, code or status.value, T0 + timedelta(minutes=minutes))


# ---------- adapters ----------
def test_webhook_rejects_bad_signature():
    body = b'{"tracking":"T1","code":"DL","ts":"2026-12-08T12:00:00+00:00"}'
    with pytest.raises(SignatureError):
        parse_carrier_a(body, "bad", b"secret")


def test_webhook_maps_known_and_unknown_codes():
    body = json.dumps([{"tracking": "T1", "code": "dl", "ts": "2026-12-08T12:00:00-05:00"},
                       {"tracking": "T1", "code": "ZZ", "ts": "2026-12-08T13:00:00-05:00"}]).encode()
    res = parse_carrier_a(body, sign(body, b"k"), b"k")
    assert [e.status for e in res.events] == [Status.DELIVERED, Status.UNKNOWN]
    assert res.events[0].event_time.tzinfo == UTC and res.events[0].event_time.hour == 17


def test_csv_quarantines_bad_rows_without_failing_batch():
    text = ("tracking_no,status_text,event_local_time,utc_offset_hours,city\n"
            "A1, Delivered ,12/08/2026 13:30,-5,Boston\n"
            "A1,Delivered,13/45/2026 13:30,-5,Boston\n")
    res = parse_carrier_b_csv(text)
    assert len(res.events) == 1 and res.events[0].status is Status.DELIVERED
    assert len(res.quarantined) == 1


# ---------- store ----------
def test_duplicate_events_are_idempotent():
    st = EventStore(); st.register_shipment(ship())
    assert st.add_event(ev(Status.IN_TRANSIT, 0)) is True
    assert st.add_event(ev(Status.IN_TRANSIT, 0)) is False


def test_late_older_event_does_not_regress_delivered():
    st = EventStore(); st.register_shipment(ship())
    st.add_event(ev(Status.DELIVERED, 60))
    st.add_event(ev(Status.IN_TRANSIT, 30))  # arrives late, happened earlier
    status, last, anomalies = st.derive_state("S1")
    assert status is Status.DELIVERED and anomalies == []


def test_event_after_terminal_is_surfaced_not_applied():
    st = EventStore(); st.register_shipment(ship())
    st.add_event(ev(Status.DELIVERED, 60))
    st.add_event(ev(Status.IN_TRANSIT, 90))
    status, _, anomalies = st.derive_state("S1")
    assert status is Status.DELIVERED and anomalies[0]["type"] == "after_terminal"


def test_events_before_link_backfill_when_linked():
    st = EventStore()
    st.add_event(ev(Status.PICKED_UP, 0, tracking="LATE"))
    assert len(st.unlinked_events()) == 1
    st.register_shipment(ship(tracking_numbers=["LATE"]))
    assert st.unlinked_events() == [] and len(st.events_for("S1")) == 1


def test_sensor_backfill_dedupes():
    st = EventStore()
    r = SensorReading("D1", T0, 5.0)
    assert st.add_reading(r) and not st.add_reading(r)


# ---------- excursions ----------
def readings(temps, step=10):
    return [SensorReading("D1", T0 + timedelta(minutes=step * i), t, 40.0, -75.0) for i, t in enumerate(temps)]


def test_excursion_duration_and_peak():
    exs = find_excursions(readings([5, 9, 9.5, 9, 5]), 2, 8)
    assert len(exs) == 1 and exs[0].minutes == 30 and exs[0].peak_c == 9.5 and exs[0].recovered


def test_unrecovered_and_cold_excursion():
    exs = find_excursions(readings([5, 1.5, 1.0]), 2, 8)
    assert exs[0].peak_c == 1.0 and not exs[0].recovered


def test_gap_detection():
    rs = readings([5, 5]) + [SensorReading("D1", T0 + timedelta(minutes=90), 5.0)]
    assert len(find_gaps(rs, timedelta(minutes=30))) == 1


def test_mkt_constant_equals_value_and_weights_heat():
    assert mkt_c([5.0] * 10) == pytest.approx(5.0, abs=1e-9)
    assert mkt_c([2.0, 8.0]) > 5.0  # Arrhenius weighting: warm periods count more than the arithmetic mean


# ---------- rules ----------
def test_conflict_when_delivered_but_gps_far_away():
    st = EventStore(); st.register_shipment(ship(clinical=False, max_excursion_minutes=60))
    st.add_event(ev(Status.DELIVERED, 0))
    st.add_reading(SensorReading("D1", T0 + timedelta(minutes=20), 5.0, 40.5, -75.0))  # ~55 km north
    kinds = [e.kind for e in evaluate(st, T0 + timedelta(hours=1))]
    assert "STATUS_CONFLICT" in kinds


def test_stalled_and_unlinked_tracker():
    st = EventStore(); st.register_shipment(ship(device_id=None))
    st.add_event(ev(Status.IN_TRANSIT, 0))
    st.add_reading(SensorReading("ORPHAN", T0, 5.0))
    kinds = {e.kind for e in evaluate(st, T0 + timedelta(hours=13))}
    assert {"STALLED", "UNLINKED_TRACKER"} <= kinds


def test_haversine_sanity():
    assert haversine_km(40.7128, -74.0060, 39.9526, -75.1652) == pytest.approx(130, abs=5)


# ---------- audit ----------
def test_audit_chain_detects_edit_delete_and_reorder():
    log = AuditLog()
    for i in range(4):
        log.append("agent", f"a{i}", "S1", now=T0)
    assert log.verify() == (True, None)
    edited = AuditLog(); edited.entries = [dict(e) for e in log.entries]; edited.entries[2]["after"] = "x"
    assert edited.verify() == (False, 2)
    deleted = AuditLog(); deleted.entries = [dict(e) for e in log.entries]; del deleted.entries[1]
    assert deleted.verify()[0] is False
    swapped = AuditLog(); swapped.entries = [dict(e) for e in log.entries]
    swapped.entries[1], swapped.entries[2] = swapped.entries[2], swapped.entries[1]
    assert swapped.verify()[0] is False


# ---------- agent ----------
def tools(log):
    return {"call_courier": lambda shipment_id, question: "ok", "notify_qa": lambda shipment_id, summary: "ok",
            "page_on_call": lambda shipment_id, summary: "paged",
            "hold_for_disposition": lambda shipment_id, reason: "held", "open_ticket": lambda summary: "t"}


def test_high_risk_action_waits_for_human_and_is_audited():
    log = AuditLog(); agent = ExceptionAgent(audit=log, tools=tools(log))
    exc = ExceptionRecord("S1", "TEMP_EXCURSION", "high", "50 min over")
    out = agent.handle(exc, clinical=True, now=T0)
    assert any(o.startswith("pending approval") for o in out)
    assert not any(e["action"] == "hold_for_disposition" for e in log.entries)
    pid = next(iter(agent.pending))
    agent.approve(pid, "qa.lead", now=T0)
    assert log.entries[-1]["actor"] == "human:qa.lead" and log.entries[-1]["action"] == "hold_for_disposition"
    assert log.verify()[0]


def test_invalid_llm_output_falls_back_and_never_executes():
    log = AuditLog()
    bad_llm = LLMPlanner(lambda prompt: '[{"tool": "delete_shipment", "args": {}}]')
    agent = ExceptionAgent(audit=log, tools=tools(log), planner=bad_llm)
    out = agent.handle(ExceptionRecord("S1", "STALLED", "medium", "no scan"), clinical=False, now=T0)
    assert bad_llm.rejections and out == ["done: call_courier -> ok"]


def test_validate_call_catches_wrong_types():
    assert validate_call({"tool": "notify_qa", "args": {"shipment_id": 7, "summary": "x"}})
    assert validate_call({"tool": "notify_qa", "args": {"shipment_id": "S1", "summary": "x"}}) is None


def test_after_hours_clinical_stall_proposes_page():
    log = AuditLog(); agent = ExceptionAgent(audit=log, tools=tools(log))
    night = datetime(2026, 12, 8, 23, 0, tzinfo=UTC)
    out = agent.handle(ExceptionRecord("S1", "STALLED", "high", "28h"), clinical=True, now=night)
    assert any("page_on_call" in o for o in out)
    day = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
    out = agent.handle(ExceptionRecord("S1", "STALLED", "high", "28h"), clinical=True, now=day)
    assert not any("page_on_call" in o for o in out)


# ---------- resilience ----------
def test_retry_recovers_from_transient_errors():
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise TransientError("timeout")
        return "ok"
    assert with_retry(flaky, attempts=5, sleep=lambda s: None) == "ok" and calls["n"] == 3


def test_backoff_is_capped_and_jittered():
    ds = list(backoff_delays(8, base=1, cap=4, rng=random.Random(1)))
    assert len(ds) == 7 and all(0 <= d <= 4 for d in ds)


def test_token_bucket_limits_rate():
    clock = {"t": 0.0}
    b = TokenBucket(rate_per_sec=1, capacity=2, clock=lambda: clock["t"])
    assert b.try_acquire() and b.try_acquire() and not b.try_acquire()
    clock["t"] = 1.0
    assert b.try_acquire()


# ---------- gateway queue hand-off ----------
def test_queue_from_gateway_is_reverified():
    import base64 as b64
    from exception_engine.pipeline import Pipeline
    st = EventStore(); st.register_shipment(ship())
    log = AuditLog()
    pipe = Pipeline(st, ExceptionAgent(audit=log, tools=tools(log)), b"k")
    good = b'{"tracking":"T1","code":"PU","ts":"2026-12-08T07:00:00-05:00"}'
    tampered = b'{"tracking":"T1","code":"DL","ts":"2026-12-08T07:00:00-05:00"}'
    lines = [json.dumps({"signature": sign(good, b"k"), "body_b64": b64.b64encode(good).decode()}),
             json.dumps({"signature": sign(good, b"k"), "body_b64": b64.b64encode(tampered).decode()})]
    assert pipe.ingest_carrier_a_queue("\n".join(lines)) == 1
    assert st.derive_state("S1")[0] is Status.PICKED_UP
