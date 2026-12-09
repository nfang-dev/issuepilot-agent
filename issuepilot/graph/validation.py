"""Run a draft in the existing Docker sandbox, twice.

1. Full patch: existing tests plus the new regression test must pass.
2. Tests only: the regression test alone, against the UNFIXED source, must fail.
   If it passes, the test does not reproduce the bug and proves nothing.

The second run is what turns "tests pass" into evidence that the fix matters.
"""
from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Protocol

from issuepilot.sandbox import run_validation

PASSED = "patched_tests_passed"
FAILED = "patched_tests_failed"


class Validator(Protocol):
    def validate(self, patch: str, tests_only: str | None, manifest: dict) -> dict: ...


def verdict(report: dict) -> str:
    """Summarise a validator report as passed / failed / regression_test_ineffective / inconclusive."""
    full = report.get("full") or {}
    status = full.get("status")
    if status == PASSED:
        only = (report.get("tests_only") or {}).get("status")
        if only == PASSED:
            return "regression_test_ineffective"
        return "passed"
    if status in (FAILED, "patch_rejected", "patch_apply_failed"):
        baseline = full.get("baseline")
        if status == FAILED and baseline is not None and not baseline.get("passed"):
            # The suite was already red before the patch; compare is still useful but unclear.
            return "baseline_failing"
        return "failed"
    return "inconclusive"


class DockerValidator:
    """Uses ``issuepilot.sandbox.run_validation`` on a local checkout of the pinned commit."""

    def __init__(self, repo_dir: Path, tests: list[str] | None = None, timeout: int = 300):
        self.repo_dir = Path(repo_dir)
        self.tests = tests or ["pytest", "-q"]
        self.timeout = timeout

    def validate(self, patch: str, tests_only: str | None, manifest: dict) -> dict:
        with tempfile.TemporaryDirectory(prefix="issuepilot-v6-") as tmp:
            root = Path(tmp)
            (root / "fix.patch").write_text(patch, encoding="utf-8")
            (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            report: dict[str, Any] = {"full": self._run(root / "fix.patch", root / "manifest.json")}
            if tests_only and report["full"].get("status") == PASSED:
                (root / "tests_only.patch").write_text(tests_only, encoding="utf-8")
                report["tests_only"] = self._run(root / "tests_only.patch", None)
            return report

    def _run(self, patch: Path, manifest: Path | None) -> dict:
        try:
            return run_validation(self.repo_dir, patch, self.tests, self.timeout, manifest=manifest)
        except (ValueError, RuntimeError, OSError) as exc:
            return {"status": "input_error", "error": str(exc)[:500]}


def prepare_checkout(repository: str, revision: str, root: Path) -> Path:
    """Clone (once) and check out the pinned commit in a directory this tool owns."""
    repo_dir = root / repository.replace("/", "__")

    def git(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                              timeout=900, check=False)

    if not (repo_dir / ".git").exists():
        root.mkdir(parents=True, exist_ok=True)
        cloned = git("clone", "--filter=blob:none", f"https://github.com/{repository}", str(repo_dir))
        if cloned.returncode:
            raise RuntimeError(f"git clone failed: {cloned.stderr[-300:]}")
    git("fetch", "--quiet", "origin", revision, cwd=repo_dir)
    switched = git("checkout", "--quiet", "--force", "--detach", revision, cwd=repo_dir)
    if switched.returncode:
        raise RuntimeError(f"git checkout failed: {switched.stderr[-300:]}")
    git("clean", "-fdxq", cwd=repo_dir)
    return repo_dir


class CheckoutValidator:
    """Clones the target repository at the pinned commit the first time it is needed."""

    def __init__(self, root: Path, tests: list[str] | None = None, timeout: int = 300):
        self.root = Path(root)
        self.tests = tests
        self.timeout = timeout

    def validate(self, patch: str, tests_only: str | None, manifest: dict) -> dict:
        try:
            repo_dir = prepare_checkout(manifest["repository"], manifest["base_commit"], self.root)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            return {"full": {"status": "checkout_error", "error": str(exc)[:500]}}
        return DockerValidator(repo_dir, self.tests, self.timeout).validate(patch, tests_only, manifest)
