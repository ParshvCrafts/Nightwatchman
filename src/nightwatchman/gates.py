"""What a fix has to survive. The agent's own report is a claim; only these checks count.

  scope    small enough, builds on main, touches only folders you listed and nothing that configures tests or tools
  tests    no test deleted, skipped or switched off
  secrets  no key in the diff
  red      the new test fails on the code as it is now, so it really shows the bug
  green    the same test passes with the fix
  suite    everything that passed before still passes: first with the tests exactly as they are on main, then with the new ones

All of it runs outside the sandbox, on the trusted clone. Only the project's own tests run inside, on a clean export.
"""
from __future__ import annotations

import ast
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import git as g
from . import sandbox
from .config import Config
from .redact import clean, has_key, redact
from .runners import runner

PROTECTED_NAMES = {
    "conftest.py", "setup.py", "noxfile.py", "makefile",
    "package.json", "package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "bun.lockb", "pipfile", "go.mod", "go.sum",
    "gemfile", "composer.json", "environment.yml", "environment.yaml", "pom.xml", "build.gradle", "build.gradle.kts",
    "azure-pipelines.yml", "buildspec.yml", "cloudbuild.yaml",
    "sitecustomize.py", "usercustomize.py", "opencode.json", "opencode.jsonc"}
PROTECTED_STARTS = (".", "jest.config", "vitest.config")
PROTECTED_LIKE = re.compile(r"(?:requirements|constraints)[^/]*\.(?:txt|in)|dockerfile(?:\.[^/]*)?|jenkinsfile(?:\.[^/]*)?"
                            r"|(?:docker-)?compose[^/]*\.ya?ml|(?:claude|agents|gemini)\.(?:[^/]*\.)?md")
PROTECTED_ENDS = (".ini", ".cfg", ".toml", ".pth", ".lock", ".dockerfile")
PROTECTED_FOLDERS = {".git", ".github", ".gitlab", ".claude", ".codex", ".husky", ".githooks", ".vscode", "node_modules"}
WEAKENING = re.compile(
    r"pytest\.mark\.(?:skip|xfail)|pytest\.(?:skip|xfail|importorskip)\(|unittest\.(?:skip|expectedFailure)|skipTest\("
    r"|gitleaks:allow|\b(?:t|ctx|context)\.(?:skip|todo)\(|\b(?:it|test|describe)\.(?:skip|only|todo)\b|\bx(?:it|describe)\(|\{\s*(?:skip|todo|only)\s*:")
TEST_DEF = re.compile(r"^\s*(?:async\s+)?def\s+(test\w*)|^\s*(?:it|test|describe)\s*\(\s*['\"`]([^'\"`]+)")
LOOKS_LIKE_TEST = re.compile(r"(?:^|/)(?:test_[^/]*|[^/]+_test|tests)\.py$|(?:^|/)(?:test|test-[^/]*|[^/]+[._-]test)\.[cm]?[jt]s$|(?:^|/)test/[^/].*\.[cm]?[jt]s$")
IMPORTS = re.compile(r"\s*(?:import\b|from\b|\}\s*from\b|(?:const|let|var)\b.*\brequire\()")
HIDDEN = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]")     # makes a line read differently from what runs
IMPORT_NODES = (ast.Import, ast.ImportFrom)
IMPORT_ERRORS = ("ImportError", "ModuleNotFoundError")
NODE_IMPORT = re.compile(r"ERR_MODULE_NOT_FOUND|MODULE_NOT_FOUND|does not provide an export named")


@dataclass
class Check:
    name: str
    ok: bool
    detail: str


@dataclass
class Change:
    files: list[str]
    lines: int
    added: list[str]                     # added lines of every file
    problems: list[str]                  # scope
    test_problems: list[str]


@dataclass
class Verdict:
    checks: list[Check] = field(default_factory=list)
    change: Change | None = None
    already_red: list[str] = field(default_factory=list)   # tests that fail on main too
    passing: int = 0                                       # how many tests pass on main, when the runner says
    flaky: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.checks)

    @property
    def why(self) -> str:
        return "; ".join(f"{c.name}: {c.detail}" for c in self.checks if not c.ok)

    def add(self, name: str, ok: bool, detail: str) -> bool:
        self.checks.append(Check(name, ok, redact(clean(detail))))     # may quote test output, so an agent's text
        return ok


def is_test(path: str, cfg: Config) -> bool:
    return path.startswith(tuple(cfg.tests.paths))


def protected(path: str, cfg: Config) -> bool:
    parts = path.lower().split("/")
    return (not path.startswith(tuple(cfg.repo.editable)) or path.startswith(tuple(cfg.repo.protected) or ("\0",))
            or parts[-1] in PROTECTED_NAMES or parts[-1].startswith(PROTECTED_STARTS)
            or parts[-1].endswith(PROTECTED_ENDS) or bool(PROTECTED_LIKE.fullmatch(parts[-1]))
            or any(p in PROTECTED_FOLDERS for p in parts) or ".." in parts)


def examine(repo: Path, base: str, head: str, cfg: Config) -> Change:
    """The facts of base..head, read from git and never from the agent's description."""
    problems, tests = [], []
    if not g.ok(repo, "merge-base", "--is-ancestor", base, head) or base == head:
        problems.append("it is not a new commit on top of the current main")
    raw = g.git(repo, "diff", "--raw", "--no-renames", "--abbrev=40", "-z", base, head).split("\0")
    entries = [(m.split()[1], m.split()[4][:1], p) for m, p in zip(raw[::2], raw[1::2], strict=False)]
    files = [p for _, _, p in entries]
    if not files:
        problems.append("it changes nothing")
    lines = 0
    for row in g.git(repo, "diff", "--numstat", "--no-renames", "-z", base, head).split("\0"):
        if row.strip():
            a, d, path = row.split("\t", 2)
            if a == "-":
                problems.append(f"it changes a binary file: {path}")
                continue
            lines += int(a) + int(d)
    if hit := [p for p in files if protected(p, cfg)]:
        problems.append(f"it touches files a fix may not change: {', '.join(hit[:5])}")
    if odd := [p for mode, _, p in entries if mode in ("120000", "160000")]:
        problems.append(f"it adds a link or submodule: {', '.join(odd[:5])}")
    if len(files) > cfg.limits.files or lines > cfg.limits.lines:
        problems.append(f"it is too big: {len(files)} files and {lines} lines (limit {cfg.limits.files} and {cfg.limits.lines})")
        return Change(files, lines, [], problems, [])      # do not even load a huge diff

    if cfg.tests.runner != "custom" and (stray := [p for p in files if LOOKS_LIKE_TEST.search(p) and not is_test(p, cfg)]):
        problems.append(f"it touches a test outside tests.paths, where it would run unnoticed: {', '.join(stray[:5])}")

    added, gone, kept = [], [], set()
    for _, status, path in entries:
        if status == "D" and is_test(path, cfg):
            tests.append(f"it deletes {path}")
        in_hunk, first, was, new = False, False, [], set()
        for ln in g.git(repo, "diff", "--no-renames", "--no-ext-diff", "--no-textconv", "-U0", base, head, "--", path).split("\n"):
            if ln.startswith("@@"):
                in_hunk, first = True, is_test(path, cfg) and not path.endswith(".py")
            elif in_hunk and ln[:1] in "+-" and ln:
                m = TEST_DEF.match(ln[1:]) if is_test(path, cfg) else None
                name = (path, m.group(1) or m.group(2)) if m else None
                if ln[0] == "+":
                    added.append(ln[1:])
                    if first and ln[1:].strip():
                        if re.match(r"\s*return\b", ln[1:]):
                            tests.append(f"it returns early from a test in {path}")
                        first = False
                    new.add(ln[1:].strip())
                    if name:
                        kept.add(name)
                else:
                    was.append(ln[1:].strip())
                    if name:
                        gone.append(name)
        if status == "M" and is_test(path, cfg):
            # The old tests must pass as they are, so a good fix has no reason to change one. Imports may grow.
            if changed := [ln for ln in was if ln and ln not in new and not IMPORTS.match(ln)]:
                tests.append(f"it changes a line that was there in {path}, add new tests instead: {changed[0][:80]}")
            elif path.endswith(".py") and (other := _touched(g.show(repo, base, path), g.show(repo, head, path))):
                tests.append(f"in {path}, {other}; only new tests may be added")
    if lost := [f"{p}::{n}" for p, n in gone if (p, n) not in kept]:
        tests.append(f"it removes {', '.join(lost[:5])}")
    if weak := [ln.strip()[:80] for ln in added if WEAKENING.search(ln)]:
        tests.append(f"it adds a line that switches a test off: {weak[0]}")
    if any(HIDDEN.search(ln.removesuffix("\r")) for ln in added):
        problems.append("it adds an invisible control character")
    return Change(files, lines, added, problems, tests)


def _touched(before: bytes, after: bytes) -> str:
    """What was done to an existing Python test file besides adding to it; empty when it only grew. New functions, classes,
    imports and variables under new names are fine. Anything else could switch an old test off."""
    def problem(old: list[ast.stmt], new: list[ast.stmt]) -> str:
        same = {}
        for node in new:
            same.setdefault(ast.dump(node), []).append(node)
        taken = {n for node in old if not isinstance(node, IMPORT_NODES) for n in _names(node)}
        kept, classes = set(), {n.name: n for n in new if isinstance(n, ast.ClassDef)}
        for node in old:
            if twin := same.get(ast.dump(node)):
                kept.add(id(twin.pop(0)))
            elif isinstance(node, ast.ClassDef) and (twin := classes.get(node.name)):
                heads = [ast.dump(ast.ClassDef(c.name, c.bases, c.keywords, [], c.decorator_list)) for c in (node, twin)]
                if heads[0] != heads[1]:
                    return f"it changes the class {node.name}"
                if inside := problem(node.body, twin.body):
                    return inside
                kept.add(id(twin))
            elif not isinstance(node, IMPORT_NODES):
                return f"it changes {', '.join(_names(node)) or 'a statement'}"
        for node in new:
            if id(node) in kept:
                continue
            names = _names(node)
            if not names or "pytestmark" in names:
                return f"it adds a statement that is not a test: {ast.unparse(node)[:60]}"
            if clash := taken & set(names):
                return f"it defines {', '.join(clash)} again"
        return ""
    try:
        old = ast.parse(before).body
    except (SyntaxError, ValueError, RecursionError):
        return ""                                          # newer syntax than this Python knows; the other checks remain
    try:
        return problem(old, ast.parse(after).body)
    except (SyntaxError, ValueError, RecursionError):
        return "it can no longer be read as Python"


def _names(node: ast.stmt) -> list[str]:
    """The names a harmless statement defines; empty for any other statement."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [node.name]
    if isinstance(node, IMPORT_NODES):
        return [(a.asname or a.name).split(".")[0] for a in node.names]
    targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
    return [t.id for t in targets] if all(isinstance(t, ast.Name) for t in targets) else []


def find_secrets(repo: Path, base: str, head: str, added: list[str], own: list[str]) -> str:
    """`own`: the keys the agent was given, whatever their shape."""
    if any(key in ln for key in own for ln in added):
        return "the agent's own key is in the diff"
    if any(has_key(ln) for ln in added):
        return "a line in the diff looks like a real key"
    if shutil.which("gitleaks"):
        p = subprocess.run(["gitleaks", "git", "--no-banner", "--redact", f"--log-opts={base}..{head}", str(repo)],
                           capture_output=True, timeout=300)
        if b"unknown command" in p.stderr:
            raise sandbox.SandboxError("this gitleaks is too old: it needs version 8.19 or newer")
        if p.returncode != 0:
            return "gitleaks found a possible secret, or could not run"
    return ""


def run_tests(cfg: Config, tree: bytes, argv: list[str], replace: dict[str, bytes | None] | None = None) -> sandbox.Result:
    return sandbox.run(cfg.tests.image, argv, sandbox.Bundle().add_tree(tree, replace), timeout=cfg.tests.timeout_s,
                       owner=cfg.agent_image)


def tail(text: str, n: int = 600) -> str:
    return text.strip()[-n:]


@dataclass
class Baseline:
    problem: str = ""                    # why the setup cannot judge anything; empty when it can
    red: list[str] = field(default_factory=list)
    passing: int = 0


def how_many(rx: re.Pattern, output: str) -> int:
    m = rx.search(output)
    return int(m.group(1)) if m and rx.groups and (m.group(1) or "").isdigit() else 0


def baseline(repo: Path, base: str, cfg: Config) -> Baseline:
    """Can the checks judge anything today? Runs the suite on main before an agent is started, because a suite that
    cannot run would refuse every fix, the right ones too."""
    r = runner(cfg.tests)
    res = run_tests(cfg, g.archive(repo, base), r.suite)
    if res.timed_out:
        return Baseline(f"the test suite did not finish in {cfg.tests.timeout_s} s on main")
    if not r.passed.search(res.output):
        return Baseline(f"no test passes on main, so no fix could be judged (exit {res.code}): {tail(res.output)}")
    passing = how_many(r.passed, res.output)
    if res.code == 0:
        return Baseline(passing=passing)
    # Twice: a test that merely fails now and then is not "already red", and a fix that breaks it for good is still caught.
    red = r.failed_tests(res.output)
    if not red:
        return Baseline(f"the suite fails on main and does not say which tests (exit {res.code}): {tail(res.output)}")
    again = run_tests(cfg, g.archive(repo, base), r.suite)
    return Baseline(red=sorted(red & r.failed_tests(again.output)), passing=max(passing, how_many(r.passed, again.output)))


def judge(repo: Path, base: str, head: str, test_id: str, message: str, cfg: Config, main: Baseline) -> Verdict:
    """Every check, cheapest first, stopping at the first that fails."""
    v = Verdict(already_red=main.red, passing=main.passing)
    c = v.change = examine(repo, base, head, cfg)
    plural = "" if len(c.files) == 1 else "s"
    if not v.add("scope", not c.problems, "; ".join(c.problems) or f"{len(c.files)} file{plural}, {c.lines} lines, all in allowed folders"):
        return v
    if not v.add("tests", not c.test_problems, "; ".join(c.test_problems) or "none deleted, skipped or switched off"):
        return v
    leak = find_secrets(repo, base, head, c.added, cfg.agent.keys())
    if not v.add("secrets", not leak, leak or "none in the diff"):
        return v
    r = runner(cfg.tests)
    one = r.one(test_id)
    if not one:
        v.add("red", False, f"no runnable test was named (got {test_id[:120]!r})")
        return v
    test_files = [p for p in c.files if is_test(p, cfg)]
    new_tests = {p: data for p in test_files if (data := g.show(repo, head, p)) is not None}
    if not new_tests or (r.kind != "custom" and test_id.strip().split("::")[0] not in new_tests) or test_id.strip() in main.red:
        v.add("red", False, f"the named test is not one this fix adds or changes: {test_id[:120]}")
        return v

    # Red: today's code with only the new test files added.
    res = run_tests(cfg, g.archive(repo, base), one, new_tests)
    imports = [e for e in IMPORT_ERRORS if re.search(rf"^E\s+{e}\b", res.output, re.M) and e not in message]
    if r.kind == "node" and (m := NODE_IMPORT.search(res.output)) and m[0].strip() not in message:
        imports.append(m[0])
    if res.code == 0:
        v.add("red", False, "the new test passes without the fix, so it does not show the bug")
        return v
    if res.timed_out or not r.failed.search(res.output) or imports:
        v.add("red", False, f"the new test did not fail as a test on today's code, it could not run: {tail(res.output, 300)}")
        return v
    v.add("red", True, "the new test fails on today's code")

    head_tree = g.archive(repo, head)
    res = run_tests(cfg, head_tree, one)
    if not v.add("green", res.code == 0 and bool(r.passed.search(res.output)),
                 "the same test passes with the fix" if res.code == 0 and r.passed.search(res.output)
                 else f"the new test does not pass with the fix (exit {res.code}): {tail(res.output, 300)}"):
        return v

    # The old tests as they are on main: an emptied, shadowed or patched one cannot vouch for the fix.
    problem = _suite(cfg, head_tree, r, v, {p: g.show(repo, base, p) for p in test_files})
    if problem:
        problem = f"with the tests as they are on main: {problem}"
    problem = problem or _suite(cfg, head_tree, r, v, more=int(r.kind != "custom"))      # the new test must come on top of the old ones
    v.add("suite", not problem, problem or "everything that passed before still passes")
    return v


def _suite(cfg: Config, tree: bytes, r, v: Verdict, replace: dict[str, bytes | None] | None = None, more: int = 0) -> str:
    res = run_tests(cfg, tree, r.suite, replace)
    if res.timed_out:
        return f"the suite did not finish in {cfg.tests.timeout_s} s"
    if res.code == 0 and not r.passed.search(res.output):
        return "the suite is green but no test ran"
    if v.passing and (now := how_many(r.passed, res.output)) < v.passing + more and res.code == 0:
        return f"fewer tests ran than expected ({now} passed, {v.passing} on main{', and the new one' if more else ''})"
    if res.code == 0:
        return ""
    if not r.failures:
        return f"the suite fails with the fix (exit {res.code}): {tail(res.output)}"
    new = r.failed_tests(res.output) - set(v.already_red)
    if not new:
        if r.passed.search(res.output) and v.already_red and r.failed_tests(res.output):
            return ""
        return f"the suite broke without naming a test (exit {res.code}): {tail(res.output)}"
    # Once more, the whole suite: a fix that breaks shared state fails only in a full run, a flaky test fails once.
    again = run_tests(cfg, tree, r.suite, replace)
    still = r.failed_tests(again.output) - set(v.already_red)
    if again.timed_out or still or (again.code != 0 and not r.failed_tests(again.output)):
        return f"tests that pass on main fail with the fix: {', '.join(sorted(still or new)[:8])}"
    v.flaky = sorted({*v.flaky, *new})
    return ""
