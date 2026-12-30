"""Git, always in the trusted clone and never in a folder an agent could have prepared."""
from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path

SAFE = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "commit.gpgsign=false",
        "-c", "core.autocrlf=false", "-c", "core.quotePath=false", "-c", "core.pager=cat",
        "-c", "transfer.fsckObjects=true", "-c", "fetch.fsckObjects=true",
        "-c", "user.name=nightwatchman", "-c", "user.email=nightwatchman@localhost"]
FLAKY = re.compile(r"could not read|timed? ?out|connection|could not resolve|unable to access|early EOF|hung up", re.I)


class GitError(Exception):
    pass


def git(repo: Path, *args: str, text: bool = True, input: bytes | None = None, check: bool = True, timeout: int = 600):
    try:
        p = subprocess.run(["git", *SAFE, "-C", str(repo), *args], capture_output=True, input=input, timeout=timeout,
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_EDITOR": "true"})
    except subprocess.TimeoutExpired:
        raise GitError(f"git {args[0]} timed out after {timeout} s") from None
    if check and p.returncode != 0:
        raise GitError(f"git {args[0]} failed: {p.stderr.decode('utf-8', 'replace').strip()[-300:]}")
    return p.stdout.decode("utf-8", "replace") if text else p.stdout


def ok(repo: Path, *args: str) -> bool:
    return subprocess.run(["git", *SAFE, "-C", str(repo), *args], capture_output=True, timeout=600).returncode == 0


def net(repo: Path, *args: str, tries: int = 3) -> str:
    """Git that talks to the remote: a flaky network is retried after 5 and 20 seconds."""
    for n in range(tries):
        try:
            return git(repo, *args)
        except GitError as e:
            if n == tries - 1 or not FLAKY.search(str(e)):
                raise
            time.sleep(5 * 4 ** n)
    raise AssertionError("unreachable")


def refresh(repo: Path, url: str, branch: str) -> str:
    """The trusted clone, clean and at the newest commit of `branch`. Returns that commit."""
    if not (repo / ".git").exists():
        repo.mkdir(parents=True, exist_ok=True)
        git(repo, "init", "-q")
        git(repo, "remote", "add", "origin", url)
    git(repo, "remote", "set-url", "origin", url)
    # `git archive` leaves out what the project marks export-ignore, often its tests. This file overrules the project's.
    (repo / ".git/info").mkdir(exist_ok=True)
    (repo / ".git/info/attributes").write_text("* -export-ignore -export-subst\n")
    for op in ("rebase", "revert"):
        git(repo, op, "--abort", check=False)
    net(repo, "fetch", "-q", "--prune", "origin", "+refs/heads/*:refs/remotes/origin/*")
    git(repo, "checkout", "-q", "--force", "--detach", f"origin/{branch}")
    git(repo, "clean", "-ffdxq")
    return git(repo, "rev-parse", "HEAD").strip()


def archive(repo: Path, ref: str) -> bytes:
    """The tracked files at `ref`, nothing else: what an agent left lying around cannot help a test pass."""
    return git(repo, "archive", "--format=tar", ref, text=False)


def show(repo: Path, ref: str, path: str) -> bytes | None:
    p = subprocess.run(["git", *SAFE, "-C", str(repo), "cat-file", "blob", f"{ref}:{path}"], capture_output=True, timeout=60)
    return p.stdout if p.returncode == 0 else None


def patch_id(repo: Path, base: str, head: str) -> str:
    """Equal for the same change on top of different commits."""
    out = git(repo, "patch-id", "--stable", input=git(repo, "diff", base, head, text=False)).split()
    return out[0] if out else ""
