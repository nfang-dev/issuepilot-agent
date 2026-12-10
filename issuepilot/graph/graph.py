"""V6: a LangGraph repair loop around the V5 stages.

    supervisor ──► triage ─► investigator ─► patch_writer ─► test_writer ─► reviewer
        ▲                                                                     │
        │      human_review (interrupt)    validator (Docker)    failure_analyst
        └──────────────────────── every worker returns here ──────────────────┘

The supervisor is plain code, not a model: it reads the state and picks the next
worker, so every routing decision is deterministic, testable and logged. Model
calls happen only inside workers, each with a narrow role and a budget.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable

import requests
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from issuepilot.discovery import SELECTED, discover_files
from issuepilot.eligibility import ELIGIBLE, check_eligibility
from issuepilot.github_api import allowed_path
from issuepilot.graph import agents
from issuepilot.graph.checks import static_findings
from issuepilot.graph.state import (
    DRAFT_READY, ERROR, INCONCLUSIVE, NEEDS_REVIEW, PATCH_FAILED, REPAIR_EXHAUSTED, STOPPED,
    UNSUPPORTED, VERIFIED_FIX, RepairState,
)
from issuepilot.graph.validation import Validator, verdict
from issuepilot.patch_generator import MAX_FILES, MAX_TOTAL_BYTES, render_patch, sha256_text
from issuepilot.pipeline import UsageMeter

WORKERS = ("triage", "investigator", "patch_writer", "test_writer", "reviewer",
           "human_review", "validator", "failure_analyst")


@dataclass
class Runtime:
    """Everything the nodes need that must not live in checkpointed state."""
    api: Any
    client: Any
    model: str = "gpt-5-mini"
    validator: Validator | None = None
    max_repairs: int = 2            # sandbox-driven repair rounds after the first attempt
    max_reviews: int = 2            # reviewer-requested revisions per attempt
    auto_approve_execution: bool = False
    accept_needs_review: bool = False
    investigation: str = ""
    discovery_tool_calls: int = 14
    discovery_rounds: int = 10
    meter: UsageMeter = field(init=False)

    def __post_init__(self) -> None:
        self.meter = UsageMeter(self.client)


# ------------------------------------------------------------------ tracing

def _totals(usage: dict) -> tuple[int, int, int]:
    return (sum(b["requests"] for b in usage.values()),
            sum(b["input_tokens"] for b in usage.values()),
            sum(b["output_tokens"] for b in usage.values()))


def traced(name: str, rt: Runtime, fn: Callable[[RepairState], dict]) -> Callable[[RepairState], dict]:
    """Record duration, model usage and a short outcome for every node execution."""
    def wrapper(state: RepairState) -> dict:
        rt.meter.stage = name
        before = _totals(rt.meter.usage)
        started = time.monotonic()
        update = fn(state) or {}
        after = _totals(rt.meter.usage)
        event = {"node": name, "seconds": round(time.monotonic() - started, 3),
                 "model_requests": after[0] - before[0],
                 "input_tokens": after[1] - before[1], "output_tokens": after[2] - before[2]}
        if "next" in update and name == "supervisor":
            event["next"] = update["next"]
        if update.get("status"):
            event["status"] = update["status"]
        if update.get("_note"):
            event["note"] = update.pop("_note")
        update["events"] = [event]
        return update
    return wrapper


# --------------------------------------------------------------- supervisor

def _done(status: str, detail: str = "") -> dict:
    return {"status": status, "detail": detail[:500], "next": "finalize"}


def _ask(kind: str, question: str, options: list[str], **context: Any) -> dict:
    return {"next": "human_review",
            "pending": {"kind": kind, "question": question, "options": options, **context}}


def supervise(state: RepairState, rt: Runtime) -> dict:
    """Pick the next worker from the state alone. Pure routing; no I/O, no model."""
    if state.get("status"):
        return {"next": "finalize"}
    approvals = state.get("approvals") or {}

    eligibility = state.get("eligibility")
    if eligibility is None:
        return {"next": "triage"}
    if eligibility["status"] == UNSUPPORTED:
        return _done(UNSUPPORTED, "; ".join(r["detail"] for r in eligibility.get("reasons", [])))
    if eligibility["status"] != ELIGIBLE and not approvals.get("eligibility"):
        if rt.accept_needs_review:
            return {"next": "human_review", "pending": {"kind": "eligibility", "auto": True}}
        return _ask("eligibility", "Triage marked this issue needs_review. Continue anyway?",
                    ["continue", "stop"], reasons=eligibility.get("reasons", []))

    discovery = state.get("discovery")
    if discovery is None:
        return {"next": "investigator"}
    if not state.get("source_files"):
        if discovery["status"] == UNSUPPORTED:
            return _done(UNSUPPORTED, discovery.get("rationale") or discovery.get("reason", ""))
        return _ask("files", "File discovery was not confident. Confirm or override the files to edit.",
                    ["continue", "stop"], reason=discovery.get("reason"),
                    provisional=discovery.get("provisional") or {})
    if not state.get("sources"):
        return {"next": "investigator"}

    if state.get("source_edits") is None:
        return {"next": "patch_writer"}
    if state.get("test_files") and state.get("test_edits") is None:
        return {"next": "test_writer"}
    if state.get("review") is None:
        return {"next": "reviewer"}

    if rt.validator is None:
        return _done(DRAFT_READY, "Reviewed draft; no sandbox configured, so it was not executed")
    if state.get("validation") is None:
        patch_sha = sha256_text(state["patch"])
        approved = approvals.get("execution") in ("all", patch_sha)
        if not approved and not rt.auto_approve_execution:
            return _ask("execution", "Run this draft's tests in the Docker sandbox?",
                        ["approve", "approve_all", "reject"], patch_sha256=patch_sha,
                        modified_files=(state.get("manifest") or {}).get("modified_files", []),
                        attempt=state.get("repair_rounds", 0) + 1)
        return {"next": "validator"}

    result = state["validation"]["verdict"]
    if result == "passed":
        return _done(VERIFIED_FIX, "Patched suite passes and the new test fails without the fix")
    if result in ("inconclusive", "baseline_failing"):
        return _done(INCONCLUSIVE, f"Sandbox could not judge the draft ({result})")
    if state.get("repair_rounds", 0) >= rt.max_repairs:
        return _done(REPAIR_EXHAUSTED, f"Still failing after {rt.max_repairs} repair rounds ({result})")
    return {"next": "failure_analyst"}


# ------------------------------------------------------------------ workers

def triage(state: RepairState, rt: Runtime) -> dict:
    api = rt.api
    try:
        issue = api.get_issue()
    except ValueError as exc:  # pull request URL
        return {**_done(UNSUPPORTED, str(exc)), "eligibility": {"status": UNSUPPORTED}}
    revision = api.resolve_revision(state.get("revision"))
    tree = api.list_tree_at_revision(revision)
    comments = api.get_issue_comments()
    decision = check_eligibility(issue, comments, api.get_repository_metadata(), tree, rt.meter,
                                 model=rt.model, explicit_revision=state.get("revision") is not None)
    return {"issue": issue, "comments": comments, "revision": revision,
            "eligibility": decision.to_dict(), "_note": decision.status}


def investigator(state: RepairState, rt: Runtime) -> dict:
    update: dict = {}
    if state.get("discovery") is None:
        found = discover_files(rt.api, rt.meter, state["issue"], state["comments"], state["revision"],
                               model=rt.model, hints=state["eligibility"].get("mentioned_symbols"),
                               max_tool_calls=rt.discovery_tool_calls, max_rounds=rt.discovery_rounds)
        update["discovery"] = found.to_dict()
        update["_note"] = f"{found.status} ({found.reason})"
        if found.status != SELECTED:
            return update
        update["source_files"], update["test_files"] = found.source_files, found.test_files
    files = update.get("source_files", state.get("source_files", [])) + \
        update.get("test_files", state.get("test_files", []))
    sources = {path: rt.api.read_source_at_revision(path, state["revision"]) for path in files}
    if sum(len(text.encode("utf-8")) for text in sources.values()) > MAX_TOTAL_BYTES:
        return {**update, **_done(PATCH_FAILED, "Selected files exceed the 44KB prompt limit")}
    update["sources"] = sources
    return update


def patch_writer(state: RepairState, rt: Runtime) -> dict:
    feedback = dict(state.get("feedback") or {})
    context = "\n\n".join(filter(None, [rt.investigation.strip(),
                                        (state.get("discovery") or {}).get("rationale", "")]))
    try:
        edits, summary, retries = agents.write_source_fix(
            rt.meter, rt.model, state["issue"], state["sources"], state["source_files"],
            state.get("test_files", []), context, feedback.get("source", []))
    except ValueError as exc:
        return {**_done(PATCH_FAILED, f"Source fix rejected by the patch checker: {exc}"),
                "rejected_drafts": _rejections("patch_writer", exc)}
    feedback["source"] = []
    return {"source_edits": edits, "plan_summary": summary, "feedback": feedback,
            "rejected_drafts": [{"role": "patch_writer", "error": e} for e in retries],
            "_note": f"{len(edits)} edits" + (f", {len(retries)} checker retries" if retries else "")}


def _rejections(role: str, exc: Exception) -> list[dict]:
    errors = getattr(exc, "errors", None) or [str(exc)]
    return [{"role": role, "error": e[:2000]} for e in errors]


def test_writer(state: RepairState, rt: Runtime) -> dict:
    feedback = dict(state.get("feedback") or {})
    source_diff = render_patch({p: state["sources"][p] for p in state["source_files"]},
                               state["source_edits"])[0]
    try:
        edits, _, _ = agents.write_regression_test(
            rt.meter, rt.model, state["issue"], state["sources"], state["test_files"],
            state["source_files"], source_diff, feedback.get("test", []))
    except ValueError as exc:
        # No test yet: the reviewer's static check will send this back with the reason.
        feedback["test"] = [f"Previous test edits were rejected: {str(exc)[:300]}"]
        return {"test_edits": [], "feedback": feedback, "rejected_drafts": _rejections("test_writer", exc),
                "_note": "no valid test edits"}
    feedback["test"] = []
    return {"test_edits": edits, "feedback": feedback, "_note": f"{len(edits)} edits"}


def render_draft(state: RepairState) -> tuple[str, str | None, list[str]]:
    """Render source and test edits as separate diff sections (disjoint files)."""
    sources = state["sources"]
    source_part, changed = render_patch({p: sources[p] for p in state["source_files"]},
                                        state["source_edits"])
    test_part = None
    if state.get("test_edits"):
        test_part, test_changed = render_patch({p: sources[p] for p in state["test_files"]},
                                               state["test_edits"])
        changed = sorted(changed + test_changed)
    return source_part + (test_part or ""), test_part, changed


def build_manifest(state: RepairState, rt: Runtime, patch: str, changed: list[str]) -> dict:
    """Same schema as V4/V5 so ``issuepilot.sandbox`` verifies provenance unchanged."""
    files = state["source_files"] + state.get("test_files", [])
    return {
        "schema_version": 1, "status": "draft_unverified",
        "repository": f"{rt.api.ref.owner}/{rt.api.ref.repo}",
        "issue_url": state["issue"]["url"], "base_commit": state["revision"], "model": rt.model,
        "source_sha256": {p: sha256_text(state["sources"][p]) for p in files},
        "patch_sha256": sha256_text(patch), "selected_files": files, "modified_files": changed,
        "summary": state.get("plan_summary", ""), "engine": "langgraph-v6",
        "warning": "Model-drafted patch. Review before opening a pull request.",
    }


def reviewer(state: RepairState, rt: Runtime) -> dict:
    patch, _, changed = render_draft(state)
    findings = static_findings(state["sources"], state["source_files"], state.get("test_files", []),
                               state["source_edits"], state.get("test_edits") or [])
    blocking = [f for f in findings if f.get("blocking")]
    if blocking:
        targets = {f["target"] for f in blocking}
        review = {"verdict": "revise", "target": "source" if "source" in targets else "test",
                  "issues": [f["issue"] for f in blocking], "summary": "Static checks failed",
                  "by": "static_checks"}
    else:
        try:
            review = {**agents.review_patch(rt.meter, rt.model, state["issue"], patch, findings),
                      "by": "model"}
        except ValueError as exc:
            review = {"verdict": "approve", "target": "none", "issues": [],
                      "summary": f"Review unavailable ({exc}); sandbox decides", "by": "fallback"}
    update: dict = {"patch": patch, "manifest": build_manifest(state, rt, patch, changed),
                    "_note": f"{review['verdict']} by {review['by']}"}
    rounds = state.get("review_rounds", 0)
    if review["verdict"] == "revise" and rounds < rt.max_reviews:
        target = review["target"] if review["target"] in ("source", "test") else "source"
        feedback = dict(state.get("feedback") or {})
        feedback[target] = review["issues"]
        update.update({"review": None, "review_rounds": rounds + 1, "feedback": feedback,
                       f"{target}_edits": None})
        return update
    if review["verdict"] == "revise":
        review["unresolved"] = True  # budget spent: the sandbox becomes the judge
    update["review"] = review
    return update


def human_review(state: RepairState, rt: Runtime) -> dict:
    """The only node that pauses. LangGraph checkpoints the state and waits for an answer."""
    question = state["pending"]
    kind = question["kind"]
    answer = {"decision": "continue", "note": "--accept-needs-review"} if question.get("auto") \
        else interrupt(question)
    if not isinstance(answer, dict):
        answer = {"decision": str(answer)}
    decision = answer.get("decision")
    log = [{"kind": kind, "decision": decision, "note": str(answer.get("note", ""))[:300]}]
    approvals = dict(state.get("approvals") or {})
    update: dict = {"pending": None, "human_log": log, "_note": f"{kind}: {decision}"}

    if decision in ("stop", "reject"):
        if kind == "execution":
            return {**update, **_done(DRAFT_READY, "Human declined sandbox execution; draft not run")}
        return {**update, **_done(STOPPED, f"Stopped by human at {kind}")}
    if kind == "eligibility":
        approvals["eligibility"] = True
    elif kind == "execution":
        approvals["execution"] = "all" if decision == "approve_all" else question["patch_sha256"]
    elif kind == "files":
        provisional = question.get("provisional") or {}
        source = answer.get("source_files") or provisional.get("source_files") or []
        tests = answer.get("test_files") if "test_files" in answer else provisional.get("test_files", [])
        problems = _check_human_files(rt, state["revision"], source, tests or [])
        if problems:
            return {**update, **_done(NEEDS_REVIEW, "; ".join(problems))}
        update.update({"source_files": source, "test_files": tests or [], "sources": {}})
    update["approvals"] = approvals
    return update


def _check_human_files(rt: Runtime, revision: str, source: list[str], tests: list[str]) -> list[str]:
    tree = rt.api.list_tree_at_revision(revision)["files"]
    problems = []
    if not source:
        problems.append("No source files were chosen")
    if len(source) + len(tests) > MAX_FILES or len(set(source + tests)) != len(source + tests):
        problems.append(f"Choose at most {MAX_FILES} unique files")
    for path in source + tests:
        if path not in tree or not allowed_path(path) or not path.endswith(".py"):
            problems.append(f"Not a permitted .py file at the pinned commit: {path}")
    return problems


def validator(state: RepairState, rt: Runtime) -> dict:
    _, tests_only, _ = render_draft(state)
    report = rt.validator.validate(state["patch"], tests_only, state["manifest"])
    result = verdict(report)
    full = report.get("full") or {}
    attempt = {
        "attempt": state.get("repair_rounds", 0) + 1,
        "patch_sha256": sha256_text(state["patch"]),
        "verdict": result,
        "sandbox_status": full.get("status"),
        "baseline_passed": (full.get("baseline") or {}).get("passed"),
        "tests_only_status": (report.get("tests_only") or {}).get("status"),
        "review": state.get("review"),
    }
    return {"validation": {"verdict": result, "report": _trim(report)}, "attempts": [attempt],
            "_note": result}


def _trim(report: dict) -> dict:
    """Keep pytest tails, not whole logs, in checkpointed state."""
    def short(run: dict | None) -> dict | None:
        if not run:
            return run
        out = {k: v for k, v in run.items() if k not in ("baseline", "patched", "patch_check", "patch_apply")}
        for key in ("baseline", "patched", "patch_check", "patch_apply"):
            if isinstance(run.get(key), dict):
                out[key] = {**run[key], "output": (run[key].get("output") or "")[-4000:]}
        return out
    return {"full": short(report.get("full")), "tests_only": short(report.get("tests_only"))}


def failure_analyst(state: RepairState, rt: Runtime) -> dict:
    result = state["validation"]["verdict"]
    if result == "regression_test_ineffective":
        analysis = {"blame": "test", "by": "rule",
                    "diagnosis": "The new test also passes on the unfixed source.",
                    "guidance": "Write a test that reproduces the reported behaviour: it must fail "
                                "before the source change and pass after it."}
    else:
        try:
            analysis = {**agents.analyze_failure(rt.meter, rt.model, state["issue"], state["patch"],
                                                 state["validation"]["report"]), "by": "model"}
        except ValueError as exc:
            analysis = {"blame": "both", "by": "fallback", "diagnosis": str(exc)[:200],
                        "guidance": "Re-check the fix and the test against the sandbox output."}
    if analysis["blame"] == "environment":
        return {**_done(INCONCLUSIVE, analysis["diagnosis"]), "_note": "environment"}
    note = f"{analysis['diagnosis']} Guidance: {analysis['guidance']}"[:1200]
    feedback = dict(state.get("feedback") or {})
    update: dict = {"repair_rounds": state.get("repair_rounds", 0) + 1, "review": None,
                    "review_rounds": 0, "validation": None, "patch": None,
                    "_note": f"blame={analysis['blame']} ({analysis['by']})"}
    for part in (("source", "test") if analysis["blame"] == "both" else (analysis["blame"],)):
        if part == "test" and not state.get("test_files"):
            part = "source"
        feedback[part] = [note]
        update[f"{part}_edits"] = None
    update["feedback"] = feedback
    return update


def finalize(state: RepairState, rt: Runtime) -> dict:
    return {"_note": state.get("status") or ""}


# -------------------------------------------------------------------- build

def _guarded(fn: Callable[[RepairState, Runtime], dict], rt: Runtime) -> Callable[[RepairState], dict]:
    def call(state: RepairState) -> dict:
        try:
            return fn(state, rt)
        except (requests.RequestException, ValueError, KeyError) as exc:
            return _done(ERROR, f"{type(exc).__name__}: {str(exc)[:300]}")
    return call


def build_graph(rt: Runtime, checkpointer: Any = None):
    graph = StateGraph(RepairState)
    nodes = {"supervisor": supervise, "triage": triage, "investigator": investigator,
             "patch_writer": patch_writer, "test_writer": test_writer, "reviewer": reviewer,
             "human_review": human_review, "validator": validator,
             "failure_analyst": failure_analyst, "finalize": finalize}
    for name, fn in nodes.items():
        graph.add_node(name, traced(name, rt, _guarded(fn, rt)))
    graph.add_edge(START, "supervisor")
    graph.add_conditional_edges("supervisor", lambda s: s["next"],
                                {name: name for name in (*WORKERS, "finalize")})
    for name in WORKERS:
        graph.add_edge(name, "supervisor")
    graph.add_edge("finalize", END)
    return graph.compile(checkpointer=checkpointer)
