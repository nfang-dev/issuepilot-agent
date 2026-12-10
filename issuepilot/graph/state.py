"""Shared state for the V6 repair graph.

Everything here is plain JSON-like data so LangGraph can checkpoint it and a
paused run can be resumed in a later process. Clients (GitHub, OpenAI, Docker)
are never stored in state; they live in ``Runtime`` and are re-created on resume.
"""
from __future__ import annotations

import operator
from typing import Annotated, Any, TypedDict

# Terminal statuses and CLI exit codes. V5 codes keep their meaning.
VERIFIED_FIX = "verified_fix"          # sandbox passed and the regression test catches the bug
DRAFT_READY = "draft_ready"            # reviewed diff, not executed (no sandbox or human declined)
UNSUPPORTED = "unsupported"
NEEDS_REVIEW = "needs_review"
PATCH_FAILED = "patch_failed"
REPAIR_EXHAUSTED = "repair_exhausted"  # sandbox kept failing after the repair budget
INCONCLUSIVE = "validation_inconclusive"  # baseline broken or Docker error: cannot judge the patch
STOPPED = "stopped_by_human"
ERROR = "error"
AWAITING_HUMAN = "awaiting_human"      # not terminal: the graph is paused at an interrupt

EXIT_CODES = {VERIFIED_FIX: 0, DRAFT_READY: 0, ERROR: 1, UNSUPPORTED: 3, NEEDS_REVIEW: 4,
              PATCH_FAILED: 5, AWAITING_HUMAN: 6, REPAIR_EXHAUSTED: 7, INCONCLUSIVE: 8,
              STOPPED: 9}


class RepairState(TypedDict, total=False):
    # Inputs
    issue_url: str
    revision: str | None

    # Triage
    issue: dict
    comments: list[dict]
    eligibility: dict | None

    # Investigation
    discovery: dict | None
    source_files: list[str]
    test_files: list[str]
    sources: dict[str, str]          # exact file text at the pinned commit (kept out of reports)

    # Patch drafting
    source_edits: list[dict] | None
    test_edits: list[dict] | None
    plan_summary: str
    feedback: dict[str, list[str]]   # "source" / "test" -> notes for the next draft
    patch: str | None
    manifest: dict | None
    review: dict | None
    review_rounds: int
    rejected_drafts: Annotated[list[dict], operator.add]  # checker errors, kept for debugging

    # Validation and repair
    validation: dict | None
    repair_rounds: int
    attempts: Annotated[list[dict], operator.add]

    # Human in the loop
    pending: dict | None             # question that the human_review node will ask
    approvals: dict                  # e.g. {"eligibility": True, "execution": "all"}
    human_log: Annotated[list[dict], operator.add]

    # Routing and outcome
    next: str
    status: str | None
    detail: str

    # Observability
    events: Annotated[list[dict], operator.add]


def initial_state(issue_url: str, revision: str | None = None) -> RepairState:
    return RepairState(
        issue_url=issue_url, revision=revision, eligibility=None, discovery=None,
        source_files=[], test_files=[], sources={}, source_edits=None, test_edits=None,
        plan_summary="", feedback={"source": [], "test": []}, patch=None, manifest=None,
        review=None, review_rounds=0, rejected_drafts=[], validation=None, repair_rounds=0, attempts=[],
        pending=None, approvals={}, human_log=[], next="", status=None, detail="", events=[],
    )


def public_record(state: dict[str, Any]) -> dict:
    """Audit record for disk: decisions, attempts and trace, never fetched source text."""
    from issuepilot.patch_generator import sha256_text

    hidden = {"sources", "issue", "comments", "patch", "source_edits", "test_edits", "next"}
    record = {k: v for k, v in state.items() if k not in hidden}
    record["patch_sha256"] = sha256_text(state["patch"]) if state.get("patch") else None
    # Checker messages only; the code excerpts shown to the model stay out of the record.
    record["rejected_drafts"] = [{"role": r["role"], "error": r["error"].splitlines()[0]}
                                 for r in state.get("rejected_drafts", [])]
    record["warning"] = ("Model-drafted changes. A passing sandbox run is evidence, not proof; "
                         "review the diff before opening a pull request.")
    return record
