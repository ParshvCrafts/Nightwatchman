"""How to run a project's tests and read the outcome. An exit code alone is not evidence that anything ran."""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass

from .config import Tests

TEST_ID = re.compile(r"[\w][\w./:\[\] ,'\"()-]{0,300}")


@dataclass
class Runner:
    suite: list[str]
    passed: re.Pattern
    failed: re.Pattern
    failures: re.Pattern | None          # finds the names of failed tests, when the runner prints them
    kind: str
    one_template: list[str]

    def failed_tests(self, output: str) -> set[str]:
        """Their names, from the summary at the end only: above it stands whatever the program logged."""
        _, summary, names = output.rpartition("short test summary info")
        return set(self.failures.findall(names)) if self.failures and summary else set()

    def one(self, test_id: str) -> list[str] | None:
        """The command for a single test, or None when the id is not one we can run."""
        test_id = test_id.strip()
        if not TEST_ID.fullmatch(test_id) or ".." in test_id.split("::")[0].split("/"):
            return None
        if self.kind == "node":
            path, _, name = test_id.partition("::")
            if not re.fullmatch(r"[\w./-]+\.(?:test\.)?[cm]?[jt]s", path):
                return None
            return ["node", "--test", *([f"--test-name-pattern=^{re.escape(name)}$"] if name else []), path]
        if self.kind == "pytest" and not re.fullmatch(r"[\w./-]+\.py::.+", test_id):
            return None
        return [test_id if part == "{test}" else part.replace("{test}", test_id) for part in self.one_template]


def runner(t: Tests) -> Runner:
    if t.runner == "pytest":
        base = ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]
        return Runner([*base, "-rfE"], re.compile(r"\b([1-9]\d*) passed\b"), re.compile(r"\b[1-9]\d* failed\b"),
                      re.compile(r"^(?:FAILED|ERROR) ([^\[\n]+?(?:\[.*?\])?)(?: - .*)?$", re.M), "pytest", [*base, "{test}"])
    if t.runner == "node":
        return Runner(["node", "--test"], re.compile(r"^(?:#|ℹ) pass ([1-9]\d*)", re.M),
                      re.compile(r"^(?:#|ℹ) fail [1-9]\d*", re.M), None, "node", [])
    return Runner(shlex.split(t.suite), re.compile(t.passed, re.M), re.compile(t.failed, re.M), None, "custom",
                  shlex.split(t.one))
