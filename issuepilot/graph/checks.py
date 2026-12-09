"""Deterministic checks the reviewer gets as facts, before any model opinion.

The inherited-test check comes from live run 1 (itsdangerous #429): the model
put its regression test in ``TestURLSafeSerializer``, which
``TestURLSafeTimedSerializer`` subclasses, so the test also ran against the
timed serializer and failed there. That mistake is cheap to detect statically.
"""
from __future__ import annotations

import ast

from issuepilot.eligibility import is_test_path


def _apply(text: str, edits: list[dict], path: str) -> str:
    for edit in edits:
        if edit["path"] == path:
            text = text.replace(edit["old"], edit["new"], 1)
    return text


def _test_names(tree: ast.Module) -> dict[str, str | None]:
    """test function name -> enclosing class name (None for module level)."""
    names: dict[str, str | None] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            names[node.name] = None
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test"):
                    names[f"{node.name}.{item.name}"] = node.name
    return names


def _subclasses(tree: ast.Module, base: str) -> list[str]:
    found: list[str] = []
    frontier = [base]
    classes = [n for n in tree.body if isinstance(n, ast.ClassDef)]
    while frontier:
        current = frontier.pop()
        for cls in classes:
            bases = {b.id if isinstance(b, ast.Name) else getattr(b, "attr", None) for b in cls.bases}
            if current in bases and cls.name not in found:
                found.append(cls.name)
                frontier.append(cls.name)
    return found


def new_tests(original: str, patched: str) -> dict[str, str | None]:
    before = _test_names(ast.parse(original))
    after = _test_names(ast.parse(patched))
    return {name: cls for name, cls in after.items() if name not in before}


def static_findings(sources: dict[str, str], source_files: list[str], test_files: list[str],
                    source_edits: list[dict], test_edits: list[dict]) -> list[dict]:
    findings: list[dict] = []
    if not any(e["path"] in source_files for e in source_edits):
        findings.append({"target": "source", "blocking": True,
                         "issue": "The draft does not change any library source file."})
    if any(is_test_path(e["path"]) for e in source_edits):
        findings.append({"target": "source", "blocking": True,
                         "issue": "The source fix edits a test file."})
    if not test_files:
        return findings
    added: dict[str, str | None] = {}
    for path in test_files:
        patched = _apply(sources[path], test_edits, path)
        for name, cls in new_tests(sources[path], patched).items():
            added[name] = cls
            if cls:
                subclasses = _subclasses(ast.parse(patched), cls)
                if subclasses:
                    findings.append({
                        "target": "test", "blocking": True,
                        "issue": (f"New test {name} is defined in class {cls}, which is subclassed by "
                                  f"{', '.join(subclasses)}; it will also run in those classes. "
                                  "Move it to a module-level function or a class with no subclasses."),
                    })
    if not added:
        findings.append({"target": "test", "blocking": True,
                         "issue": "No new test function was added to the selected test files."})
    return findings
