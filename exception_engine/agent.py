"""Exception agent ("Act").

A planner proposes tool calls for each exception. Every proposal is validated against the tool schema
before anything runs (an LLM planner can return garbage, so malformed calls go to a person, never to a
tool). An autonomy policy decides what the agent may do alone and what needs a human: low-risk actions
like calling a courier for an update run automatically; irreversible or quality decisions like holding
product for QA disposition wait for approval. Every proposal, action, approval and rejection is written
to the same tamper-evident audit log.
"""
from __future__ import annotations

import itertools
import json
from dataclasses import dataclass, field
from datetime import datetime, time, timezone
from typing import Callable, Optional, Protocol

from .audit import AuditLog
from .models import ExceptionRecord
from .resilience import TransientError, with_retry

# tool name -> required arguments and their types
TOOL_SCHEMAS: dict[str, dict[str, type]] = {
    "call_courier": {"shipment_id": str, "question": str},
    "notify_qa": {"shipment_id": str, "summary": str},
    "page_on_call": {"shipment_id": str, "summary": str},
    "hold_for_disposition": {"shipment_id": str, "reason": str},
    "open_ticket": {"summary": str},
}
AUTO_ALLOWED = {"call_courier", "notify_qa", "open_ticket"}
NEEDS_APPROVAL = {"hold_for_disposition", "page_on_call"}


def validate_call(call: dict) -> Optional[str]:
    """Returns an error string, or None if the call is well-formed."""
    if not isinstance(call, dict) or call.get("tool") not in TOOL_SCHEMAS:
        return f"unknown tool: {call.get('tool') if isinstance(call, dict) else call!r}"
    args = call.get("args")
    if not isinstance(args, dict):
        return "args must be an object"
    schema = TOOL_SCHEMAS[call["tool"]]
    missing = [k for k in schema if k not in args]
    extra = [k for k in args if k not in schema]
    wrong = [k for k, t in schema.items() if k in args and not isinstance(args[k], t)]
    if missing or extra or wrong:
        return f"bad args for {call['tool']}: missing={missing} extra={extra} wrong_type={wrong}"
    return None


class Planner(Protocol):
    def plan(self, exc: ExceptionRecord, context: dict) -> list[dict]: ...


class RuleBasedPlanner:
    """Deterministic baseline. Also the fallback when an LLM planner fails."""

    def plan(self, exc: ExceptionRecord, context: dict) -> list[dict]:
        sid = exc.shipment_id or ""
        if exc.kind == "TEMP_EXCURSION" and exc.severity == "high":
            return [{"tool": "hold_for_disposition", "args": {"shipment_id": sid, "reason": exc.detail}},
                    {"tool": "notify_qa", "args": {"shipment_id": sid, "summary": exc.detail}}]
        if exc.kind in ("STALLED", "STATUS_CONFLICT"):
            calls = [{"tool": "call_courier", "args": {"shipment_id": sid,
                                                       "question": "Confirm current location and ETA"}}]
            if exc.severity == "high" and context.get("after_hours") and context.get("clinical"):
                calls.append({"tool": "page_on_call", "args": {"shipment_id": sid, "summary": exc.detail}})
            return calls
        return [{"tool": "open_ticket", "args": {"summary": f"{exc.kind}: {exc.detail}"}}]


class LLMPlanner:
    """Wraps any text-in, text-out model. The model must return a JSON list of tool calls.
    Anything that doesn't parse or validate is rejected, and the rule-based planner takes over."""

    def __init__(self, complete: Callable[[str], str], fallback: Optional[Planner] = None):
        self.complete, self.fallback = complete, fallback or RuleBasedPlanner()
        self.rejections: list[str] = []

    def plan(self, exc: ExceptionRecord, context: dict) -> list[dict]:
        prompt = json.dumps({"exception": exc.__dict__, "context": context,
                             "tools": {k: list(v) for k, v in TOOL_SCHEMAS.items()},
                             "instruction": "Return only a JSON list of {tool, args}."}, default=str)
        try:
            calls = json.loads(self.complete(prompt))
            if not isinstance(calls, list):
                raise ValueError("model output is not a JSON list")
            errors = [e for e in (validate_call(c) for c in calls) if e]
            if errors:
                raise ValueError("; ".join(errors))
            return calls
        except (ValueError, TypeError) as exc_err:
            self.rejections.append(str(exc_err))
            return self.fallback.plan(exc, context)


@dataclass
class PendingApproval:
    id: int
    call: dict
    exception_kind: str


@dataclass
class ExceptionAgent:
    audit: AuditLog
    tools: dict[str, Callable[..., str]]
    planner: Planner = field(default_factory=RuleBasedPlanner)
    business_hours: tuple[time, time] = (time(8, 0), time(18, 0))
    pending: dict[int, PendingApproval] = field(default_factory=dict)
    _ids: itertools.count = field(default_factory=lambda: itertools.count(1))
    actor: str = "agent:exception-engine-v1"

    def is_after_hours(self, now: datetime) -> bool:
        start, end = self.business_hours
        return not (start <= now.time() < end)

    def handle(self, exc: ExceptionRecord, clinical: bool, now: Optional[datetime] = None) -> list[str]:
        now = now or datetime.now(timezone.utc)
        context = {"clinical": clinical, "after_hours": self.is_after_hours(now)}
        results = []
        for call in self.planner.plan(exc, context):
            err = validate_call(call)
            if err:
                self.audit.append(self.actor, "rejected_call", exc.shipment_id, after=call, reason=err, now=now)
                results.append(f"rejected: {err}")
                continue
            if call["tool"] in NEEDS_APPROVAL:
                pid = next(self._ids)
                self.pending[pid] = PendingApproval(pid, call, exc.kind)
                self.audit.append(self.actor, "proposed", exc.shipment_id, after=call,
                                  reason=f"needs human approval ({exc.kind})", now=now)
                results.append(f"pending approval #{pid}: {call['tool']}")
            else:
                results.append(self._execute(call, self.actor, exc.shipment_id, now))
        return results

    def approve(self, pending_id: int, approver: str, now: Optional[datetime] = None) -> str:
        p = self.pending.pop(pending_id)
        self.audit.append(f"human:{approver}", "approved", p.call["args"].get("shipment_id"), after=p.call, now=now)
        return self._execute(p.call, f"human:{approver}", p.call["args"].get("shipment_id"), now)

    def reject(self, pending_id: int, approver: str, reason: str, now: Optional[datetime] = None) -> None:
        p = self.pending.pop(pending_id)
        self.audit.append(f"human:{approver}", "rejected", p.call["args"].get("shipment_id"), after=p.call,
                          reason=reason, now=now)

    def _execute(self, call: dict, actor: str, shipment_id, now) -> str:
        fn = self.tools[call["tool"]]
        try:
            result = with_retry(lambda: fn(**call["args"]), attempts=4, base=0.01, sleep=lambda s: None)
            self.audit.append(actor, call["tool"], shipment_id, after={"args": call["args"], "result": result},
                              now=now)
            return f"done: {call['tool']} -> {result}"
        except TransientError as exc:
            self.audit.append(actor, call["tool"] + "_failed", shipment_id, after=call["args"], reason=str(exc),
                              now=now)
            return f"failed after retries: {call['tool']}"
