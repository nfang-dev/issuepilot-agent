"""Run the benchmark cases through the V6 LangGraph repair loop and compare with V5.

Same requirements as run.py (OPENAI_API_KEY, GITHUB_TOKEN, git, the sandbox Docker image).
Each case runs once at its base commit with --accept-needs-review and automatic sandbox
approval, because nobody is at the keyboard during a benchmark. Every outcome is kept.

    python benchmark/run_graph.py --cases benchmark/holdout.json --results benchmark/results-graph
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402

from benchmark.harness import (  # noqa: E402
    BENCH_DIR, CASES_FILE, issue_url, load_cases, render_graph_markdown, score_graph_case,
)
from issuepilot.github_api import GitHubAPI, parse_issue_url  # noqa: E402
from issuepilot.graph.graph import Runtime  # noqa: E402
from issuepilot.graph.runner import start, summarize  # noqa: E402
from issuepilot.graph.state import public_record  # noqa: E402
from issuepilot.graph.validation import CheckoutValidator  # noqa: E402


def run_case(case: dict, out: Path, checkouts: Path, model: str, max_repairs: int) -> tuple[dict, dict]:
    from openai import OpenAI

    url = issue_url(case)
    rt = Runtime(api=GitHubAPI(parse_issue_url(url)), client=OpenAI(), model=model,
                 validator=CheckoutValidator(checkouts), max_repairs=max_repairs,
                 auto_approve_execution=True, accept_needs_review=True)
    outcome = start(rt, url, case["id"], InMemorySaver(), revision=case["base_commit"])
    record, trace = public_record(outcome.state), summarize(outcome.state, rt.meter.usage)
    if outcome.state.get("patch"):
        (out / "fix.patch").write_text(outcome.state["patch"], encoding="utf-8")
    (out / "run.json").write_text(json.dumps(record, indent=2, default=str), encoding="utf-8")
    (out / "trace.json").write_text(json.dumps(trace, indent=2), encoding="utf-8")
    return trace, record


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cases", type=Path, default=CASES_FILE)
    parser.add_argument("--case", action="append", help="Run only these case ids (repeatable)")
    parser.add_argument("--model", default="gpt-5-mini")
    parser.add_argument("--max-repairs", type=int, default=2)
    parser.add_argument("--results", type=Path, default=BENCH_DIR / "results-graph")
    parser.add_argument("--checkouts", type=Path, default=BENCH_DIR / "checkouts")
    parser.add_argument("--v5-results", type=Path, help="V5 summary.json to compare against")
    args = parser.parse_args()
    cases = [c for c in load_cases(args.cases) if not args.case or c["id"] in args.case]
    rows = []
    for i, case in enumerate(cases, 1):
        out = args.results / case["id"]
        out.mkdir(parents=True, exist_ok=True)
        print(f"[{i}/{len(cases)}] {case['id']}: running ...", flush=True)
        trace, record = run_case(case, out, args.checkouts, args.model, args.max_repairs)
        rows.append(score_graph_case(case, trace, record))
        print(f"    status={trace['status']} attempts={[a['verdict'] for a in trace['attempts']]}")
    v5 = {}
    if args.v5_results and args.v5_results.exists():
        v5 = {r["id"]: r["outcome"] for r in json.loads(args.v5_results.read_text())["cases"]}
    (args.results / "summary.json").write_text(json.dumps({"cases": rows}, indent=2))
    markdown = render_graph_markdown(rows, v5)
    (args.results / "summary.md").write_text(markdown)
    print(markdown)


if __name__ == "__main__":
    main()
