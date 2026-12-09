"""Demo: python -m exception_engine.cli

Loads the synthetic samples, ingests three messy sources, detects exceptions, lets the agent act,
approves one high-risk action as a human, then proves the audit chain catches tampering.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .adapters import SignatureError, sign
from .agent import ExceptionAgent
from .audit import AuditLog
from .models import Shipment
from .pipeline import Pipeline
from .resilience import TransientError
from .store import EventStore

SAMPLES = Path(__file__).resolve().parent.parent / "samples"
SECRET = b"demo-carrier-a-secret"


def flaky_courier():
    """Simulated courier line that times out once before answering, like a real IVR."""
    state = {"calls": 0}

    def call_courier(shipment_id: str, question: str) -> str:
        state["calls"] += 1
        if state["calls"] % 2 == 1:
            raise TransientError("courier line timed out")
        return f"courier confirmed status for {shipment_id}; new ETA in 2h"
    return call_courier


def build(now: datetime) -> Pipeline:
    audit = AuditLog()
    tools = {
        "call_courier": flaky_courier(),
        "notify_qa": lambda shipment_id, summary: f"QA notified for {shipment_id}",
        "page_on_call": lambda shipment_id, summary: f"on-call paged for {shipment_id}",
        "hold_for_disposition": lambda shipment_id, reason: f"{shipment_id} on QA hold",
        "open_ticket": lambda summary: "ticket opened",
    }
    pipe = Pipeline(EventStore(), ExceptionAgent(audit=audit, tools=tools), SECRET)
    pipe.register([Shipment(**s) for s in json.loads((SAMPLES / "shipments.json").read_text())])
    for item in json.loads((SAMPLES / "carrier_a_webhooks.json").read_text()):
        body = json.dumps(item).encode()
        pipe.ingest_carrier_a(body, sign(body, SECRET), now)
    try:
        pipe.ingest_carrier_a(b'{"tracking":"1Z999AA10123456784","code":"DL","ts":"2026-12-08T09:00:00-05:00"}',
                              "forged-signature", now)
    except SignatureError as exc:
        print(f"rejected forged webhook: {exc}")
    pipe.ingest_carrier_b((SAMPLES / "carrier_b_feed.csv").read_text(), now)
    pipe.ingest_sensors((SAMPLES / "sensor_readings.jsonl").read_text())
    return pipe


def main() -> None:
    now = datetime(2026, 12, 8, 22, 30, tzinfo=timezone(timedelta(hours=-5)))  # after hours on purpose
    pipe = build(now)
    s = pipe.stats
    print(f"ingested {s.new} new records, ignored {s.duplicates} duplicates, quarantined {len(s.quarantined)}")
    for raw, reason in s.quarantined:
        print(f"  quarantined: {reason}")
    print()
    for sid in pipe.store.shipment_ids():
        status, last, anomalies = pipe.store.derive_state(sid)
        print(f"{sid}: {status.value} (last event {last}) anomalies={len(anomalies)}")
    print("\nexceptions and agent actions:")
    for exc, actions in pipe.run(now):
        print(f"- [{exc.severity}] {exc.kind} {exc.shipment_id or ''}: {exc.detail}")
        for a in actions:
            print(f"    {a}")
    agent = pipe.agent
    print(f"\npending human approvals: {len(agent.pending)}")
    for pid in list(agent.pending):
        p = agent.pending[pid]
        if p.call["tool"] == "hold_for_disposition":
            print(f"  QA lead approves #{pid}: {agent.approve(pid, 'qa.lead', now)}")
    ok, bad = pipe.audit.verify()
    print(f"\naudit entries: {len(pipe.audit.entries)}, chain valid: {ok}")
    pipe.audit.entries[3]["reason"] = "edited after the fact"
    ok, bad = pipe.audit.verify()
    print(f"after editing entry 3: chain valid: {ok}, first bad entry: {bad}")


if __name__ == "__main__":
    main()
