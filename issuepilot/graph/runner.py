"""Start, pause and resume V6 runs, and summarise their traces."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from langgraph.types import Command

from issuepilot.graph.graph import Runtime, build_graph
from issuepilot.graph.state import AWAITING_HUMAN, ERROR, initial_state

RECURSION_LIMIT = 150


@dataclass
class Outcome:
    thread_id: str
    state: dict
    pending: dict | None

    @property
    def status(self) -> str:
        if self.pending is not None:
            return AWAITING_HUMAN
        return self.state.get("status") or ERROR


def _config(thread_id: str) -> dict:
    return {"configurable": {"thread_id": thread_id}, "recursion_limit": RECURSION_LIMIT}


def _outcome(graph: Any, thread_id: str) -> Outcome:
    snapshot = graph.get_state(_config(thread_id))
    pending = snapshot.interrupts[0].value if snapshot.interrupts else None
    return Outcome(thread_id, dict(snapshot.values), pending)


def start(rt: Runtime, issue_url: str, thread_id: str, checkpointer: Any,
          revision: str | None = None) -> Outcome:
    graph = build_graph(rt, checkpointer)
    graph.invoke(initial_state(issue_url, revision), _config(thread_id))
    return _outcome(graph, thread_id)


def resume(rt: Runtime, thread_id: str, answer: dict, checkpointer: Any) -> Outcome:
    graph = build_graph(rt, checkpointer)
    if not graph.get_state(_config(thread_id)).interrupts:
        raise ValueError(f"Run {thread_id} is not waiting for a human decision")
    graph.invoke(Command(resume=answer), _config(thread_id))
    return _outcome(graph, thread_id)


def summarize(state: dict, usage: dict | None = None) -> dict:
    """Per-node counts, time and tokens, the executed path, and per-attempt results."""
    events = state.get("events", [])
    per_node: dict[str, dict] = defaultdict(lambda: {"calls": 0, "seconds": 0.0, "model_requests": 0,
                                                     "input_tokens": 0, "output_tokens": 0})
    for event in events:
        bucket = per_node[event["node"]]
        bucket["calls"] += 1
        for key in ("seconds", "model_requests", "input_tokens", "output_tokens"):
            bucket[key] += event.get(key, 0)
    for bucket in per_node.values():
        bucket["seconds"] = round(bucket["seconds"], 3)
    path = [e["node"] + (f" [{e['note']}]" if e.get("note") else "")
            for e in events if e["node"] != "supervisor"]
    attempts = state.get("attempts", [])
    return {
        "status": state.get("status"),
        "detail": state.get("detail", ""),
        "path": path,
        "nodes": dict(per_node),
        "totals": {k: sum(b[k] for b in per_node.values())
                   for k in ("model_requests", "input_tokens", "output_tokens")},
        "repair_rounds": state.get("repair_rounds", 0),
        "attempts": [{k: a.get(k) for k in ("attempt", "verdict", "sandbox_status", "tests_only_status")}
                     for a in attempts],
        "first_attempt_verdict": attempts[0]["verdict"] if attempts else None,
        "human_decisions": state.get("human_log", []),
        "usage_by_stage": usage or {},
    }
