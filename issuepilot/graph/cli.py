"""``issuepilot-graph``: V6 repair loop from an issue URL, with pause/resume.

    issuepilot-graph https://github.com/OWNER/REPO/issues/N --clone
    issuepilot-graph --resume RUN_ID --decision approve
    issuepilot-graph --draw
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import uuid
from pathlib import Path

from issuepilot.github_api import SHA_RE, GitHubAPI, parse_issue_url
from issuepilot.graph.graph import Runtime, build_graph
from issuepilot.graph.runner import Outcome, resume, start, summarize
from issuepilot.graph.state import EXIT_CODES, public_record
from issuepilot.graph.validation import CheckoutValidator, DockerValidator

DECISIONS = ("continue", "stop", "approve", "approve_all", "reject")


def _checkpointer(runs: Path):
    from langgraph.checkpoint.sqlite import SqliteSaver

    runs.mkdir(parents=True, exist_ok=True)
    return SqliteSaver(sqlite3.connect(runs / "checkpoints.sqlite", check_same_thread=False))


def _runtime(options: dict, client) -> Runtime:
    validator = None
    if options.get("repo_dir"):
        validator = DockerValidator(Path(options["repo_dir"]), options["tests"], options["timeout"])
    elif options.get("clone"):
        validator = CheckoutValidator(Path(options["runs"]) / "checkouts", options["tests"], options["timeout"])
    return Runtime(
        api=GitHubAPI(parse_issue_url(options["issue_url"])), client=client, model=options["model"],
        validator=validator, max_repairs=options["max_repairs"], max_reviews=options["max_reviews"],
        auto_approve_execution=options["auto_approve_execution"],
        accept_needs_review=options["accept_needs_review"],
        discovery_tool_calls=options["max_tool_calls"],
    )


def _openai_client():
    from openai import OpenAI

    return OpenAI()


def _write_outputs(out: Path, outcome: Outcome, rt: Runtime) -> None:
    out.mkdir(parents=True, exist_ok=True)
    state = outcome.state
    if state.get("patch"):
        (out / "fix.patch").write_text(state["patch"], encoding="utf-8")
        (out / "manifest.json").write_text(json.dumps(state["manifest"], indent=2), encoding="utf-8")
    (out / "run.json").write_text(json.dumps(public_record(state), indent=2, default=str), encoding="utf-8")
    (out / "trace.json").write_text(json.dumps(summarize(state, rt.meter.usage), indent=2), encoding="utf-8")


def _report(outcome: Outcome, out: Path) -> None:
    trace = summarize(outcome.state)
    print(f"Run: {outcome.thread_id}")
    print("Path: " + " -> ".join(trace["path"]))
    for attempt in trace["attempts"]:
        print(f"  attempt {attempt['attempt']}: {attempt['verdict']} "
              f"(sandbox={attempt['sandbox_status']}, test-without-fix={attempt['tests_only_status']})")
    print(f"Status: {outcome.status}")
    if outcome.state.get("detail"):
        print(f"Detail: {outcome.state['detail']}")
    if outcome.status == "patch_failed":
        for rejected in outcome.state.get("rejected_drafts", []):
            print(f"\nRejected {rejected['role']} draft:\n{rejected['error']}")
    if outcome.pending:
        question = outcome.pending
        print(f"\nWaiting for a decision ({question['kind']}): {question['question']}")
        context = {k: v for k, v in question.items() if k not in ("kind", "question", "options")}
        if context:
            print(json.dumps(context, indent=2)[:3000])
        print(f"Answer with: issuepilot-graph --resume {outcome.thread_id} "
              f"--decision {{{','.join(question['options'])}}}")
    print(f"Outputs: {out}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="IssuePilot V6: LangGraph repair loop with "
                                                 "review, Docker validation and human checkpoints")
    parser.add_argument("issue_url", nargs="?", help="https://github.com/OWNER/REPO/issues/NUMBER")
    parser.add_argument("--revision", help="Pin every read to this 40-character commit SHA")
    sandbox = parser.add_mutually_exclusive_group()
    sandbox.add_argument("--repo-dir", type=Path, help="Local checkout at the pinned commit for Docker tests")
    sandbox.add_argument("--clone", action="store_true", help="Clone the target repo at the pinned commit "
                                                              "into the runs folder for Docker tests")
    parser.add_argument("--test", nargs="+", default=["pytest", "-q"], help="Sandbox pytest command")
    parser.add_argument("--timeout", type=int, default=300, help="Sandbox seconds per pytest run")
    parser.add_argument("--max-repairs", type=int, default=2, help="Repair rounds after a failed sandbox run")
    parser.add_argument("--max-reviews", type=int, default=2, help="Reviewer revisions per attempt")
    parser.add_argument("--max-tool-calls", type=int, default=14, help="Discovery exploration budget")
    parser.add_argument("--auto-approve-execution", action="store_true",
                        help="Do not pause before running drafts in Docker (trusted repos only)")
    parser.add_argument("--accept-needs-review", action="store_true",
                        help="Continue past an eligibility needs_review without pausing")
    parser.add_argument("--model", default="gpt-5-mini")
    parser.add_argument("--runs", type=Path, default=Path("issuepilot-runs"),
                        help="Folder for checkpoints and per-run outputs")
    parser.add_argument("--resume", metavar="RUN_ID", help="Answer a paused run")
    parser.add_argument("--decision", choices=DECISIONS)
    parser.add_argument("--source-files", nargs="+", help="With --decision continue on a files question")
    parser.add_argument("--test-files", nargs="*", help="With --decision continue on a files question")
    parser.add_argument("--note", default="", help="Free-text reason, saved in the run record")
    parser.add_argument("--draw", action="store_true", help="Print the graph as Mermaid and exit")
    args = parser.parse_args(argv)

    if args.draw:
        options = {"issue_url": "https://github.com/o/r/issues/1", "model": "", "max_repairs": 0,
                   "max_reviews": 0, "auto_approve_execution": False, "accept_needs_review": False,
                   "max_tool_calls": 1, "tests": None, "timeout": 10}
        print(build_graph(_runtime(options, client=None)).get_graph().draw_mermaid())
        return
    if not os.getenv("OPENAI_API_KEY"):
        parser.error("OPENAI_API_KEY is required")

    if args.resume:
        if not args.decision:
            parser.error("--resume needs --decision")
        out = args.runs / args.resume
        try:
            options = json.loads((out / "options.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            parser.error(f"Unknown run id: {args.resume}")
        answer = {"decision": args.decision, "note": args.note}
        if args.source_files:
            answer["source_files"] = args.source_files
        if args.test_files is not None:
            answer["test_files"] = args.test_files
        rt = _runtime(options, _openai_client())
        try:
            outcome = resume(rt, args.resume, answer, _checkpointer(args.runs))
        except ValueError as exc:
            parser.error(str(exc))
    else:
        if not args.issue_url:
            parser.error("Give an issue URL, --resume RUN_ID, or --draw")
        try:
            parse_issue_url(args.issue_url)
        except ValueError as exc:
            parser.error(str(exc))
        if args.revision and not SHA_RE.fullmatch(args.revision):
            parser.error("--revision must be a full 40-character commit SHA")
        if not 0 <= args.max_repairs <= 5 or not 0 <= args.max_reviews <= 5:
            parser.error("--max-repairs and --max-reviews must be between 0 and 5")
        run_id = uuid.uuid4().hex[:12]
        out = args.runs / run_id
        options = {"issue_url": args.issue_url, "model": args.model, "runs": str(args.runs),
                   "repo_dir": str(args.repo_dir.resolve()) if args.repo_dir else None,
                   "clone": args.clone, "tests": args.test, "timeout": args.timeout,
                   "max_repairs": args.max_repairs, "max_reviews": args.max_reviews,
                   "max_tool_calls": args.max_tool_calls,
                   "auto_approve_execution": args.auto_approve_execution,
                   "accept_needs_review": args.accept_needs_review}
        out.mkdir(parents=True, exist_ok=True)
        (out / "options.json").write_text(json.dumps(options, indent=2), encoding="utf-8")
        rt = _runtime(options, _openai_client())
        outcome = start(rt, args.issue_url, run_id, _checkpointer(args.runs), revision=args.revision)

    _write_outputs(out, outcome, rt)
    _report(outcome, out)
    code = EXIT_CODES.get(outcome.status, 1)
    if code:
        sys.exit(code)


if __name__ == "__main__":
    main()
