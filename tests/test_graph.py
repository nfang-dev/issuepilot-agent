"""V6 LangGraph repair loop on synthetic issues (offline, scripted model, local pytest).

``LocalValidator`` stands in for Docker: it applies the draft to a copy of the
synthetic project and runs that project's own tests. The scripted model plays
each role, including deliberately wrong drafts, to exercise the review and
repair paths. These tests check orchestration, not live model quality.
"""
import json
import shutil
import sqlite3
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite import SqliteSaver

from issuepilot.graph import cli
from issuepilot.graph.checks import static_findings
from issuepilot.graph.graph import Runtime, build_graph, supervise
from issuepilot.graph.runner import resume, start, summarize
from issuepilot.graph.state import (
    AWAITING_HUMAN, DRAFT_READY, INCONCLUSIVE, REPAIR_EXHAUSTED, STOPPED, VERIFIED_FIX,
    initial_state, public_record,
)
from issuepilot.graph.validation import verdict
from synthetic_github import (
    ROWKIT_FILES, ROWKIT_SHA, ScriptedModel, SyntheticRepo, api_for, classification,
    git_apply, json_reply, materialize, rowkit, run_pytest, submit, tool_call,
)

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is required to apply diffs")

PARSER = "src/rowkit/parser.py"
PARSER_TEST = "tests/test_parser.py"
GOOD_FIX = {"path": PARSER, "old": "        elif char == delimiter:\n",
            "new": "        elif char == delimiter and not in_quotes:\n", "reason": "respect quotes"}
WRONG_FIX = {"path": PARSER, "old": "        elif char == delimiter:\n",
             "new": "        elif char == delimiter and in_quotes:\n", "reason": "inverted"}
LAST_LINE = ROWKIT_FILES[PARSER_TEST].splitlines(keepends=True)[-1]
GOOD_TEST = {"path": PARSER_TEST, "old": LAST_LINE,
             "new": LAST_LINE + "\n\ndef test_delimiter_inside_quotes():\n"
                                "    assert split_row('a,\"b,c\",d') == [\"a\", \"b,c\", \"d\"]\n",
             "reason": "regression test"}
WEAK_TEST = {"path": PARSER_TEST, "old": LAST_LINE,
             "new": LAST_LINE + "\n\ndef test_two_fields():\n"
                                "    assert split_row('a,b') == ['a', 'b']\n",
             "reason": "does not reproduce the bug"}
DISCOVERY = [
    tool_call("search_code", query="split_row", path_prefix=""),
    tool_call("read_file", path=PARSER),
    tool_call("find_test_files", source_path=PARSER),
    submit(source_files=[PARSER], test_files=[PARSER_TEST], rationale="delimiter branch ignores in_quotes"),
]


def role_of(request: dict) -> str:
    name = ((request.get("text") or {}).get("format") or {}).get("name")
    roles = {"issue_eligibility": "eligibility", "patch_review": "review",
             "failure_analysis": "failure", "repair_edits": None}
    if name == "repair_edits":
        return "test" if "test engineer" in request["instructions"] else "source"
    if name in roles:
        return roles[name]
    return "discovery" if request.get("tools") else "other"


class RoleModel(ScriptedModel):
    """ScriptedModel that knows the V6 roles (source, test, review, failure)."""

    def create(self, **kwargs):
        kwargs = dict(kwargs, input=list(kwargs.get("input", [])))
        self.requests.append(kwargs)
        if not self.steps:
            raise AssertionError(f"Unscripted {role_of(kwargs)} request")
        stage, reply = self.steps.pop(0)
        assert role_of(kwargs) == stage, f"expected {stage}, got {role_of(kwargs)}"
        return reply(kwargs) if callable(reply) else reply

    def roles(self) -> list[str]:
        return [role_of(r) for r in self.requests]


def edits(*items, summary="draft"):
    return json_reply({"summary": summary, "edits": list(items)})


def approve():
    return json_reply({"verdict": "approve", "target": "none", "issues": [], "summary": "looks right"})


def model(*steps, eligibility=None, discovery=DISCOVERY):
    script = [("eligibility", json_reply(eligibility or classification(mentioned_symbols=["split_row"])))]
    script += [("discovery", step) for step in discovery]
    return RoleModel(*script, *steps)


class LocalValidator:
    """Apply the draft to a local copy of a synthetic project and run its tests (trusted fixtures)."""

    def __init__(self, files: dict, tmp: Path):
        self.files, self.tmp, self.calls = files, tmp, 0

    def _run(self, patch: str) -> dict:
        self.calls += 1
        root = self.tmp / f"run{self.calls}" / "repo"
        materialize(self.files, root)
        baseline = run_pytest(root)
        applied = git_apply(root, patch)
        if applied.returncode:
            return {"status": "patch_apply_failed", "patch_apply": {"passed": False, "output": applied.stderr}}
        patched = run_pytest(root)
        return {"status": "patched_tests_passed" if patched.returncode == 0 else "patched_tests_failed",
                "baseline": {"passed": baseline.returncode == 0, "output": baseline.stdout[-2000:]},
                "patched": {"passed": patched.returncode == 0, "output": patched.stdout[-2000:]}}

    def validate(self, patch, tests_only, manifest):
        assert manifest["base_commit"] == ROWKIT_SHA and manifest["schema_version"] == 1
        report = {"full": self._run(patch)}
        if tests_only and report["full"]["status"] == "patched_tests_passed":
            report["tests_only"] = self._run(tests_only)
        return report


def runtime(client, tmp_path=None, files=ROWKIT_FILES, repo=None, **kwargs):
    api, _ = api_for(repo or rowkit(), 12)
    validator = LocalValidator(files, tmp_path) if tmp_path is not None else None
    kwargs.setdefault("auto_approve_execution", True)
    return Runtime(api=api, client=client, validator=validator, **kwargs)


def run(rt, thread="t1", saver=None):
    return start(rt, "https://github.com/acme/rowkit/issues/12", thread, saver or InMemorySaver())


# ---------------------------------------------------------------- happy path

@needs_git
def test_first_draft_is_verified_by_both_sandbox_runs(tmp_path):
    client = model(("source", edits(GOOD_FIX)), ("test", edits(GOOD_TEST)), ("review", approve()))
    rt = runtime(client, tmp_path)
    outcome = run(rt)

    assert outcome.status == VERIFIED_FIX
    trace = summarize(outcome.state)
    assert [a["verdict"] for a in trace["attempts"]] == ["passed"]
    assert trace["attempts"][0]["tests_only_status"] == "patched_tests_failed"  # test catches the bug
    assert rt.validator.calls == 2
    assert client.roles() == ["eligibility"] + ["discovery"] * 4 + ["source", "test", "review"]
    assert trace["nodes"]["patch_writer"]["model_requests"] == 1
    assert outcome.state["manifest"]["modified_files"] == [PARSER, PARSER_TEST]


@needs_git
def test_sandbox_failure_is_diagnosed_and_only_the_source_is_rewritten(tmp_path):
    client = model(
        ("source", edits(WRONG_FIX)), ("test", edits(GOOD_TEST)), ("review", approve()),
        ("failure", json_reply({"blame": "source", "diagnosis": "condition inverted",
                                "guidance": "split only when not inside quotes"})),
        ("source", edits(GOOD_FIX)), ("review", approve()),
    )
    rt = runtime(client, tmp_path)
    outcome = run(rt)

    assert outcome.status == VERIFIED_FIX
    assert [a["verdict"] for a in outcome.state["attempts"]] == ["failed", "passed"]
    assert outcome.state["repair_rounds"] == 1
    second_source_prompt = [r for r in client.requests if role_of(r) == "source"][1]
    assert "condition inverted" in second_source_prompt["input"][0]["content"]
    assert "test" not in client.roles()[-3:]  # the passing test was kept, not regenerated


@needs_git
def test_regression_test_that_passes_without_the_fix_is_rejected_by_rule(tmp_path):
    client = model(("source", edits(GOOD_FIX)), ("test", edits(WEAK_TEST)), ("review", approve()),
                   ("test", edits(GOOD_TEST)), ("review", approve()))
    rt = runtime(client, tmp_path)
    outcome = run(rt)

    assert outcome.status == VERIFIED_FIX
    assert [a["verdict"] for a in outcome.state["attempts"]] == ["regression_test_ineffective", "passed"]
    assert "failure" not in client.roles()  # decided by rule, no model call
    retry_prompt = [r for r in client.requests if role_of(r) == "test"][1]
    assert "also passes on the unfixed source" in retry_prompt["input"][0]["content"]


@needs_git
def test_repair_budget_is_enforced(tmp_path):
    failure = json_reply({"blame": "source", "diagnosis": "still wrong", "guidance": "try again"})
    client = model(("source", edits(WRONG_FIX)), ("test", edits(GOOD_TEST)), ("review", approve()),
                   ("failure", failure), ("source", edits(WRONG_FIX)), ("review", approve()))
    outcome = run(runtime(client, tmp_path, max_repairs=1))
    assert outcome.status == REPAIR_EXHAUSTED
    assert len(outcome.state["attempts"]) == 2


# ----------------------------------------------------------- review stage

INHERITED_TEST_FILE = '''from rowkit.parser import split_row


class TestComma:
    sep = ","

    def test_plain_fields(self):
        assert split_row("a" + self.sep + "b", self.sep) == ["a", "b"]


class TestSemicolon(TestComma):
    sep = ";"
'''
INHERITED_FILES = {**ROWKIT_FILES, PARSER_TEST: INHERITED_TEST_FILE}
TEST_IN_BASE_CLASS = {"path": PARSER_TEST, "old": '        assert split_row("a" + self.sep + "b", self.sep) == ["a", "b"]\n',
                      "new": '        assert split_row("a" + self.sep + "b", self.sep) == ["a", "b"]\n\n'
                             "    def test_delimiter_inside_quotes(self):\n"
                             "        assert split_row('a,\"b,c\",d') == [\"a\", \"b,c\", \"d\"]\n",
                      "reason": "regression test"}
TEST_AT_MODULE_LEVEL = {"path": PARSER_TEST, "old": '    sep = ";"\n',
                        "new": '    sep = ";"\n\n\ndef test_delimiter_inside_quotes():\n'
                               "    assert split_row('a,\"b,c\",d') == [\"a\", \"b,c\", \"d\"]\n",
                        "reason": "regression test"}


def inherited_repo():
    return SyntheticRepo("acme", "rowkit", "Python", INHERITED_FILES, rowkit().issues, ROWKIT_SHA)


def test_static_check_flags_a_test_added_to_an_inherited_class():
    findings = static_findings(INHERITED_FILES, [PARSER], [PARSER_TEST], [GOOD_FIX], [TEST_IN_BASE_CLASS])
    assert len(findings) == 1 and findings[0]["target"] == "test"
    assert "TestSemicolon" in findings[0]["issue"]
    assert static_findings(INHERITED_FILES, [PARSER], [PARSER_TEST], [GOOD_FIX], [TEST_AT_MODULE_LEVEL]) == []


@needs_git
def test_reviewer_sends_inherited_test_back_before_any_execution(tmp_path):
    client = model(("source", edits(GOOD_FIX)), ("test", edits(TEST_IN_BASE_CLASS)),
                   ("test", edits(TEST_AT_MODULE_LEVEL)), ("review", approve()))
    rt = runtime(client, tmp_path, files=INHERITED_FILES, repo=inherited_repo())
    outcome = run(rt)

    assert outcome.status == VERIFIED_FIX
    assert len(outcome.state["attempts"]) == 1  # caught by the static check, not by Docker
    retry_prompt = [r for r in client.requests if role_of(r) == "test"][1]
    assert "subclassed by TestSemicolon" in retry_prompt["input"][0]["content"]


def test_model_review_revision_goes_to_the_named_role():
    revise = json_reply({"verdict": "revise", "target": "source", "issues": ["also handle escaped quotes"],
                         "summary": "incomplete"})
    client = model(("source", edits(WRONG_FIX)), ("test", edits(GOOD_TEST)), ("review", revise),
                   ("source", edits(GOOD_FIX)), ("review", approve()))
    outcome = run(runtime(client))  # no validator: stops at a reviewed draft
    assert outcome.status == DRAFT_READY
    assert "and not in_quotes" in outcome.state["patch"]
    assert outcome.state["review_rounds"] == 1


def test_checker_rejection_is_retried_inside_the_writer():
    bad_anchor = dict(GOOD_FIX, old="        elif char == DELIM:\n")
    client = model(("source", edits(bad_anchor)), ("source", edits(GOOD_FIX)),
                   ("test", edits(GOOD_TEST)), ("review", approve()))
    outcome = run(runtime(client))
    assert outcome.status == DRAFT_READY
    retry = [r for r in client.requests if role_of(r) == "source"][1]
    assert "rejected by the patch checker" in retry["input"][0]["content"]


# --------------------------------------------------------- human in the loop

@needs_git
def test_execution_pauses_and_resumes_from_a_sqlite_checkpoint(tmp_path):
    db = tmp_path / "checkpoints.sqlite"
    client = model(("source", edits(GOOD_FIX)), ("test", edits(GOOD_TEST)), ("review", approve()))
    rt = runtime(client, tmp_path, auto_approve_execution=False)
    paused = run(rt, "run-1", SqliteSaver(sqlite3.connect(db, check_same_thread=False)))

    assert paused.status == AWAITING_HUMAN
    assert paused.pending["kind"] == "execution" and rt.validator.calls == 0
    assert paused.pending["modified_files"] == [PARSER, PARSER_TEST]

    # A new process: fresh runtime and saver, same database and run id. No model calls are replayed.
    rt2 = runtime(RoleModel(), tmp_path, auto_approve_execution=False)
    done = resume(rt2, "run-1", {"decision": "approve", "note": "read the diff"},
                  SqliteSaver(sqlite3.connect(db, check_same_thread=False)))
    assert done.status == VERIFIED_FIX
    assert done.state["human_log"] == [{"kind": "execution", "decision": "approve", "note": "read the diff"}]


def test_rejecting_execution_keeps_the_reviewed_draft():
    client = model(("source", edits(GOOD_FIX)), ("test", edits(GOOD_TEST)), ("review", approve()))
    saver = InMemorySaver()

    class NeverRun:
        def validate(self, *args):
            raise AssertionError("must not execute")

    api, _ = api_for(rowkit(), 12)
    rt = Runtime(api=api, client=client, validator=NeverRun())
    paused = run(rt, "r", saver)
    done = resume(rt, "r", {"decision": "reject"}, saver)
    assert paused.status == AWAITING_HUMAN and done.status == DRAFT_READY
    assert done.state["patch"] and "declined" in done.state["detail"]


def test_eligibility_needs_review_pauses_and_can_be_stopped():
    unsure = classification(requires_design_decision=True)
    client = RoleModel(("eligibility", json_reply(unsure)))
    saver = InMemorySaver()
    rt = runtime(client)
    paused = run(rt, "e", saver)
    assert paused.pending["kind"] == "eligibility"
    done = resume(rt, "e", {"decision": "stop"}, saver)
    assert done.status == STOPPED and client.roles() == ["eligibility"]


def test_human_can_supply_files_when_discovery_is_unsure():
    low = [tool_call("read_file", path=PARSER),
           submit(source_files=[PARSER], test_files=[], confidence="low", rationale="not sure")]
    client = model(("source", edits(GOOD_FIX)), ("test", edits(GOOD_TEST)), ("review", approve()),
                   discovery=low)
    saver = InMemorySaver()
    rt = runtime(client)
    paused = run(rt, "f", saver)
    assert paused.pending["kind"] == "files"
    assert paused.pending["provisional"]["source_files"] == [PARSER]

    done = resume(rt, "f", {"decision": "continue", "source_files": [PARSER], "test_files": [PARSER_TEST]}, saver)
    assert done.status == DRAFT_READY
    assert done.state["test_files"] == [PARSER_TEST]


def test_human_supplied_files_are_validated():
    low = [tool_call("read_file", path=PARSER),
           submit(source_files=[PARSER], test_files=[], confidence="low", rationale="not sure")]
    saver = InMemorySaver()
    rt = runtime(model(discovery=low))
    run(rt, "g", saver)
    done = resume(rt, "g", {"decision": "continue", "source_files": ["../etc/passwd.py"]}, saver)
    assert done.status == "needs_review" and "Not a permitted" in done.state["detail"]


# ------------------------------------------------------------ pure pieces

def test_supervisor_routing_is_deterministic():
    rt = Runtime(api=None, client=None, validator=object())
    state = initial_state("u")
    assert supervise(state, rt)["next"] == "triage"
    state["eligibility"] = {"status": "unsupported", "reasons": [{"detail": "docs only"}]}
    assert supervise(state, rt)["status"] == "unsupported"
    state.update(eligibility={"status": "eligible"}, discovery={"status": "selected"},
                 source_files=["a.py"], sources={"a.py": ""}, source_edits=[], test_edits=[],
                 review={"verdict": "approve"}, patch="p", manifest={},
                 validation={"verdict": "baseline_failing"})
    assert supervise(state, rt)["status"] == INCONCLUSIVE
    state["validation"] = {"verdict": "failed"}
    assert supervise(state, rt)["next"] == "failure_analyst"
    state["repair_rounds"] = rt.max_repairs
    assert supervise(state, rt)["status"] == REPAIR_EXHAUSTED


def test_verdict_mapping():
    passed = {"status": "patched_tests_passed"}
    assert verdict({"full": passed, "tests_only": {"status": "patched_tests_failed"}}) == "passed"
    assert verdict({"full": passed, "tests_only": passed}) == "regression_test_ineffective"
    assert verdict({"full": {"status": "patched_tests_failed", "baseline": {"passed": True}}}) == "failed"
    assert verdict({"full": {"status": "patched_tests_failed", "baseline": {"passed": False}}}) == "baseline_failing"
    assert verdict({"full": {"status": "docker_error"}}) == "inconclusive"


def test_public_record_omits_source_text():
    client = model(("source", edits(GOOD_FIX)), ("test", edits(GOOD_TEST)), ("review", approve()))
    outcome = run(runtime(client))
    record = json.dumps(public_record(outcome.state))
    assert "def split_row" not in record and "sources" not in json.loads(record)
    assert json.loads(record)["patch_sha256"]


def test_graph_shape():
    graph = build_graph(Runtime(api=None, client=None)).get_graph()
    assert {"supervisor", "triage", "investigator", "patch_writer", "test_writer", "reviewer",
            "human_review", "validator", "failure_analyst", "finalize"} <= set(graph.nodes)


# -------------------------------------------------------------------- CLI

def test_cli_pauses_then_resumes(tmp_path, monkeypatch, capsys):
    from issuepilot.github_api import GitHubAPI
    from synthetic_github import FakeGitHub

    fake = FakeGitHub(rowkit())
    client = model(("source", edits(GOOD_FIX)), ("test", edits(GOOD_TEST)), ("review", approve()),
                   eligibility=classification(requires_design_decision=True))
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(cli, "_openai_client", lambda: client)
    monkeypatch.setattr(cli, "GitHubAPI", lambda ref: GitHubAPI(ref, session=fake))
    runs = tmp_path / "runs"

    with pytest.raises(SystemExit) as paused:
        cli.main(["https://github.com/acme/rowkit/issues/12", "--runs", str(runs)])
    assert paused.value.code == 6
    run_id = capsys.readouterr().out.split("Run: ")[1].split()[0]

    cli.main(["--resume", run_id, "--decision", "continue", "--runs", str(runs)])
    out = runs / run_id
    assert (out / "fix.patch").read_text().startswith("diff --git a/src/rowkit/parser.py")
    trace = json.loads((out / "trace.json").read_text())
    assert trace["status"] == DRAFT_READY
    assert trace["human_decisions"][0]["kind"] == "eligibility"
    assert "def split_row" not in (out / "run.json").read_text()


def test_docker_validator_runs_tests_only_after_a_full_pass(tmp_path, monkeypatch):
    from issuepilot.graph import validation

    calls = []

    def fake_run(repo_dir, patch, tests, timeout, manifest=None):
        calls.append((patch.name, manifest is not None, patch.read_text()))
        return {"status": "patched_tests_passed" if patch.name == "fix.patch" else "patched_tests_failed"}

    monkeypatch.setattr(validation, "run_validation", fake_run)
    report = validation.DockerValidator(tmp_path).validate("FULL", "TESTS", {"patch_sha256": "x"})
    assert calls == [("fix.patch", True, "FULL"), ("tests_only.patch", False, "TESTS")]
    assert verdict(report) == "passed"

    calls.clear()
    monkeypatch.setattr(validation, "run_validation",
                        lambda *a, **k: calls.append(1) or {"status": "patched_tests_failed",
                                                            "baseline": {"passed": True}})
    assert verdict(validation.DockerValidator(tmp_path).validate("FULL", "TESTS", {})) == "failed"
    assert calls == [1]  # no tests-only run after a failed full run


# ------------------------------------------- writer self-correction on syntax

BROKEN_STRING = {"path": PARSER, "old": "        elif char == delimiter:\n",
                 # JSON "\n" decoded into a real newline inside the string literal
                 "new": "        elif char == delimiter and not in_quotes:  # '\n'\n", "reason": "x"}


def test_syntax_error_retry_shows_the_broken_lines():
    client = model(("source", edits(BROKEN_STRING)), ("source", edits(GOOD_FIX)),
                   ("test", edits(GOOD_TEST)), ("review", approve()))
    outcome = run(runtime(client))
    assert outcome.status == DRAFT_READY
    retry = [r for r in client.requests if role_of(r) == "source"][1]["input"][0]["content"]
    assert "unterminated string literal" in retry
    assert "> " in retry and "# '" in retry  # numbered excerpt with the marked line
    assert "JSON escaping of backslashes" in retry
    assert "write it as \\\\n in JSON" in client.requests[-4]["instructions"]
    assert outcome.state["rejected_drafts"][0]["role"] == "patch_writer"


def test_writer_gives_up_after_three_rejected_drafts_and_keeps_them():
    client = model(*[("source", edits(BROKEN_STRING))] * 3)
    outcome = run(runtime(client))
    assert outcome.status == "patch_failed"
    assert len(outcome.state["rejected_drafts"]) == 3
    assert "line " in outcome.state["rejected_drafts"][0]["error"]
    record = public_record(outcome.state)
    assert all("\n" not in r["error"] for r in record["rejected_drafts"])  # excerpts stay out of run.json
