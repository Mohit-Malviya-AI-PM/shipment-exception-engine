# Shipment Exception Engine

A working prototype of the core loop behind AI-run healthcare logistics. It ingests messy carrier and sensor feeds, works out the true state of each shipment, detects exceptions before they reach a patient, and lets an agent act on them, with human approval for anything risky and a tamper-evident audit trail of every step.

Python 3.9+ (standard library only) for the pipeline, TypeScript on Node 22.18+ (no dependencies) for the webhook gateway. All data is synthetic.

```bash
python3 samples/make_samples.py      # regenerate the synthetic feeds
python3 -m exception_engine.cli      # run the end-to-end demo
python3 -m pytest -q                 # 24 Python tests
cd webhook-gateway && npm test       # 4 TypeScript tests
CARRIER_A_SECRET=dev-secret npm start   # gateway on :8787, POST /webhooks/carrier-a with an x-signature header
```

## The problem it models

Critical shipments (clinical trial kits, cold-chain biologics) are tracked by several systems that disagree. One carrier pushes signed webhooks, another drops a CSV with local times and free-text statuses, and a temperature tracker reports on its own schedule. Events arrive twice, arrive late, use codes nobody mapped, and sometimes contradict each other: the carrier says "delivered" while the tracker is 60 km away. The job is to turn that into one trustworthy picture and act on what's wrong.

## How it works: See, Predict, Act

| Stage | Module | What it does |
| --- | --- | --- |
| Edge | `webhook-gateway/gateway.ts` | The endpoint carriers call. Verifies the HMAC over the raw bytes with a timing-safe compare, caps body size, rejects invalid JSON, answers 202 fast and appends the verified raw body to a queue file. It refuses to start without a signing secret. The Python side re-verifies every queued body before ingesting, so a tampered queue can't inject events. |
| See | `adapters.py` | One adapter per source. Carrier A: HMAC-SHA256 signature verified over the raw bytes before parsing. Carrier B: CSV with local time plus UTC offset, free-text statuses normalized. Sensors: JSON lines. Bad rows are quarantined with a reason, never dropped silently and never allowed to fail the whole batch. Unmapped codes become `UNKNOWN` and raise an exception, so a new carrier code is noticed the first day it appears. |
| See | `store.py` | Append-only event log in SQLite. The primary key is an idempotency key (source, tracking number, code, event time), so redelivered webhooks and resent files are no-ops. Event time and ingest time are stored separately. A crosswalk resolves tracking numbers, tracker IDs and PO numbers to one canonical shipment, and events that arrive before their link exists are backfilled when the link is created. Sensor readings are keyed on (device, timestamp), so backfill after a reconnect dedupes. |
| See | `store.derive_state` | Current status is derived by replaying the log in event-time order, never stored as a mutable field. A terminal status is never overwritten by a late or older event. Contradicting events are kept and surfaced as anomalies. |
| Predict | `excursion.py` | Excursions are contiguous out-of-range runs, measured from the first bad reading to the first good one. Sensor gaps are reported separately, because a gap means you can't prove the product stayed in range. Mean kinetic temperature (USP <1079>, dH/R about 10,000 K) is attached as evidence for the QA reviewer. |
| Predict | `rules.py` | Exceptions with evidence: temperature excursion (severity depends on clinical vs commercial and the allowed minutes), sensor data gap, stalled shipment (no scan for 12h), status conflict (delivered but GPS more than 5 km from destination), unknown status code, event after a terminal status, unlinked tracker, unlinked tracking number. |
| Act | `agent.py` | A planner proposes tool calls. Every call is validated against a schema before execution, and an LLM planner's malformed output falls back to the rule-based planner instead of running. An autonomy policy decides what the agent does alone (call the courier, notify QA, open a ticket) and what waits for a human (hold product for QA disposition, page on-call). After hours, only clinical high-severity issues propose waking someone up. |
| Act | `resilience.py` | Retries with capped exponential backoff and full jitter for transient failures only, plus a token bucket for carrier rate limits. Clock, sleep and randomness are injectable, so the behavior is tested without real waiting. |
| Audit | `audit.py` | Every detection, proposal, approval, rejection and action, by the agent or a person, goes into one hash chain (SHA-256 of the previous entry plus the canonical entry). Editing, deleting or reordering any entry fails verification from that point. The chain head should be anchored externally to also catch truncation. |

## What the demo shows

Running `python3 -m exception_engine.cli` on the synthetic data:

- A forged webhook is rejected before parsing.
- 117 records are ingested, 2 duplicates are ignored, and 2 malformed rows are quarantined with reasons.
- A late "in transit" scan that arrives after "delivered" doesn't move the shipment backward. A scan timestamped after delivery is flagged.
- A 50-minute warm spell on a customs dock is flagged as a high-severity excursion on a clinical kit. The agent notifies QA right away and proposes a QA hold, which waits for a human. A QA lead approves it, and both the approval and the hold land in the audit trail under the human's name.
- A carrier marks a commercial order delivered while its tracker is still 62 km away. The agent calls the courier through a line that times out once, retries, and gets an answer.
- A clinical shipment with no scan for 28.5 hours after hours gets a courier call plus a proposed page to on-call.
- A tracker that reports with no linked shipment is flagged (the "unlinked tracker" case).
- The audit chain verifies, and then fails at the exact entry that was edited.

## Design decisions and tradeoffs

- **Derive state, don't store it.** Replaying the log makes late events, corrections and reprocessing safe, and makes every status explainable. The cost is a read-time replay per shipment, which is cheap per shipment and can be cached as a projection.
- **Event time decides order. Terminal states are sticky.** "Delivered" followed by an older "in transit" is a delivery problem to surface, not a state to apply.
- **Fail loudly on the unknown.** Unknown codes, unlinked IDs and sensor gaps are exceptions, not silent defaults. A pipeline that quietly maps everything it doesn't recognize to "in transit" looks healthy while it's wrong.
- **Validate before you act.** The agent never executes a call that doesn't match a tool schema, whatever produced it.
- **Autonomy is a policy, not a prompt.** Which actions run alone and which wait for a person is a code-level allowlist, so it can be reviewed and audited.
- **One audit trail for humans and agents.** Reviewers can see exactly who or what did what, with what evidence.

## What I'd do next for production

- Swap the SQLite log for a stream, partitioned by shipment ID so each shipment's events stay ordered. Consumers commit offsets only after a successful write, a dead-letter topic catches poison messages, and the idempotency key makes at-least-once delivery safe.
- Store raw payloads next to canonical events, so a fixed adapter can reprocess history.
- Add a per-source health monitor that alerts when a feed goes quiet, plus a synthetic shipment that runs end to end every hour. A green health check on each service doesn't prove data is flowing.
- Rank source trust per customer and lane (for example sensor GPS over carrier status for location) instead of one global rule.
- Plug in an LLM planner behind the same validation and autonomy policy, with an offline eval set of past exceptions graded on the right action and the right extracted fields.
- Add an ETA model and excursion-risk prediction from lane history, weather and flight status, so exceptions are caught earlier.
