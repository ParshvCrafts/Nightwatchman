"""After the checks: open a pull request, or (auto mode) merge, deploy, watch, and undo it if the error returns."""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from . import collect
from . import git as g
from .config import Config
from .redact import clean, redact
from .store import Store, now

GITHUB = re.compile(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([\w.-]+/[\w.-]+?)(?:\.git)?/?$")
MAX_PUSHES = 5


class ShipError(Exception):
    pass


def quoted(text: str) -> str:
    """A stranger's or an agent's text as inline code, where GitHub follows no mention, link, image or issue number."""
    return "`" + " ".join(str(text).split()).replace("`", "'").replace("|", "\\|") + "`"


def body(inc: dict) -> str:
    r = inc["report"]
    rows = "\n".join(f"| {'✅' if c['ok'] else '❌'} | {c['name']} | {quoted(c['detail'])} |" for c in r["checks"])
    notes = ""
    if r.get("already_red"):
        notes += f"\n\nAlready failing on the main branch, so not judged: {quoted(', '.join(r['already_red'][:8]))}"
    if r.get("flaky"):
        notes += f"\n\nFailed once with this fix and passed on a second full run: {quoted(', '.join(r['flaky'][:8]))}"
    return (f"**The error**, seen {inc['count']} time(s) in {quoted(inc['source'])}:\n\n> {quoted(inc['message'])}\n\n"
            f"**The cause, according to the agent that wrote this fix**\n\n> {quoted(r['cause'])}\n\n"
            f"**What was checked, outside the agent's reach**\n\n| | Check | Result |\n|---|---|---|\n{rows}{notes}\n\n"
            f"Regression test: {quoted(r['test'])}\n\nMerging is your decision. If the error returns afterwards, "
            f"incident {inc['id']} opens again.\n")


def gh(*args: str, input: str | None = None) -> str:
    try:
        p = subprocess.run(["gh", *args], input=input, capture_output=True, text=True, encoding="utf-8", timeout=120)
    except subprocess.TimeoutExpired:
        raise ShipError(f"gh {' '.join(args[:2])} timed out") from None
    if p.returncode != 0:
        raise ShipError(f"gh {' '.join(args[:2])} failed: {p.stderr.strip()[-300:]}")
    return p.stdout


def open_pr(cfg: Config, store: Store, repo: Path, inc: dict, tell) -> None:
    g.net(repo, "push", "-q", "--force", "origin", f"{inc['fix_sha']}:refs/heads/{inc['branch']}")
    m = GITHUB.match(cfg.repo.url)
    if not (m and shutil.which("gh")):
        store.set(inc["id"], "pr_open", f"pushed branch {inc['branch']}")
        tell(f"Incident {inc['id']}: a tested fix is on the branch {inc['branch']}. Merge it if you agree.\n{inc['report']['summary']}")
        return
    title = g.git(repo, "show", "-s", "--format=%s", inc["fix_sha"]).strip()
    try:
        url = gh("pr", "create", "--repo", m[1], "--head", inc["branch"], "--base", cfg.repo.branch, "--title", title,
                 "--body-file", "-", input=body(inc)).strip().split("\n")[-1]
    except ShipError as e:
        if "already exists" not in str(e):
            raise
        url = json.loads(gh("pr", "view", inc["branch"], "--repo", m[1], "--json", "url"))["url"]
        gh("pr", "edit", inc["branch"], "--repo", m[1], "--title", title, "--body-file", "-", input=body(inc))
    store.set(inc["id"], "pr_open", f"pull request {url}", pr_url=url)
    tell(f"Incident {inc['id']}: a tested fix is waiting for you: {url}")


def follow_pr(store: Store, repo: Path, main: str, inc: dict) -> None:
    """Notice what you did with a pull request: merged means watch for the error, closed means you said no."""
    state, sha, at = "", inc["fix_sha"], now().isoformat()
    if inc["pr_url"]:
        pr = json.loads(gh("pr", "view", inc["pr_url"], "--json", "state,mergeCommit,mergedAt"))
        state = pr["state"]
        if state == "MERGED":
            if not pr["mergeCommit"]:
                return                                     # GitHub is still working it out; ask again next time
            sha, at = pr["mergeCommit"]["oid"], datetime.fromisoformat(pr["mergedAt"].replace("Z", "+00:00")).isoformat()
    elif merged := _landed(repo, inc, main):
        state, sha = "MERGED", merged
    if state == "MERGED":
        store.set(inc["id"], "watching", "you merged it", shipped_sha=sha, shipped_base=None, shipped_at=at, recurred_at=None)
    elif state == "CLOSED":
        store.set(inc["id"], "ignored", "you closed the pull request")


def _landed(repo: Path, inc: dict, main: str) -> str:
    """The commit on main that has the fix, also when it was squashed or rebased on the way there."""
    if g.ok(repo, "merge-base", "--is-ancestor", inc["fix_sha"], main):
        return inc["fix_sha"]
    same = g.patch_id(repo, inc["base_sha"], inc["fix_sha"])
    for sha in g.git(repo, "rev-list", "--no-merges", "-n", "200", f"{inc['base_sha']}..{main}").split():
        if g.patch_id(repo, f"{sha}^", sha) == same:
            return sha
    return ""


def deploy(cfg: Config, repo: Path, sha: str) -> None:
    if not cfg.ship.deploy:
        return
    g.git(repo, "checkout", "-q", "--force", "--detach", sha)
    env = {**os.environ, "NIGHTWATCHMAN_SHA": sha, "NIGHTWATCHMAN_REPO": str(repo)}
    code, output = shell(cfg.ship.deploy, cfg.ship.deploy_timeout_s, cwd=cfg.home, env=env)
    if code is None:
        raise ShipError(f"the deploy command did not finish in {cfg.ship.deploy_timeout_s} s")
    if code != 0:
        raise ShipError(f"the deploy command failed (exit {code}): {redact(output.strip()[-300:])}")


def shell(command: str, timeout: float, input: bytes = b"", cwd: Path | None = None, env=None) -> tuple[int | None, str]:
    """One of your own commands: (exit code or None when its time was up, output). The output goes to a file, because a server
    that the command leaves running would keep a pipe open, and we would wait for as long as it lives."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as inp:
        inp.write(input)
        inp.seek(0)
        p = subprocess.Popen(command, shell=True, cwd=cwd, env=env, stdin=inp, stdout=out, stderr=out, start_new_session=True)
        try:
            code = p.wait(timeout)
        except subprocess.TimeoutExpired:
            code = None
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
            else:
                os.killpg(p.pid, signal.SIGKILL)
            p.wait(30)
        out.seek(0, os.SEEK_END)
        out.seek(max(0, out.tell() - 20_000))
        return code, clean(out.read().decode("utf-8", "replace"))


def unsure(report: dict) -> bool:
    """A test was red on main, or failed once with the fix: green proves less then, so a person decides."""
    return bool(report.get("already_red") or report.get("flaky"))


def merge(cfg: Config, store: Store, repo: Path, inc: dict, tell, rejudge) -> None:
    """approved -> main -> deployed -> watching. The commit that ships is exactly the commit that was checked."""
    iid = inc["id"]
    main = g.refresh(repo, cfg.repo.url, cfg.repo.branch)
    head = inc["fix_sha"]
    if main != inc["base_sha"]:                          # main moved: same change on the new main, checked again
        before = g.patch_id(repo, inc["base_sha"], head)
        g.git(repo, "checkout", "-q", "--detach", head)
        moved = g.ok(repo, "rebase", "-q", "--onto", main, inc["base_sha"])
        head = g.git(repo, "rev-parse", "HEAD").strip()
        if not moved or g.patch_id(repo, main, head) != before:
            g.git(repo, "rebase", "--abort", check=False)
            store.set(iid, "open", "main changed the same code; the fix is written again")
            return
        why, report = rejudge(main, head)
        if why:
            store.set(iid, "open", f"main moved and the fix no longer passes: {why}", feedback=why)
            return
        store.update(iid, fix_sha=head, base_sha=main, report=json.dumps(report))
    if store.get(iid)["status"] != "approved" or store.meta("paused") == "yes":      # you stepped in meanwhile
        return
    if unsure(store.get(iid)["report"]):
        open_pr(cfg, store, repo, store.get(iid), tell)
        return
    store.set(iid, "shipping", shipped_sha=head, shipped_base=main, shipped_at=None, recurred_at=None)
    try:
        g.net(repo, "push", "-q", "origin", f"{head}:refs/heads/{cfg.repo.branch}")
    except g.GitError as e:
        main = g.refresh(repo, cfg.repo.url, cfg.repo.branch)
        if g.ok(repo, "merge-base", "--is-ancestor", head, main):       # it did arrive; only the answer got lost
            finish(cfg, store, repo, store.get(iid), tell)
            return
        # Someone pushed first, or the remote said no.
        tries = store.meta(f"pushes:{iid}", "0")
        store.set_meta(f"pushes:{iid}", str(int(tries) + 1))
        if int(tries) + 1 >= MAX_PUSHES:
            store.set(iid, "needs_human", f"could not push to {cfg.repo.branch}: {e}")
            tell(f"Incident {iid}: the fix is ready, but I cannot push to {cfg.repo.branch}: {e}")
        else:
            store.set(iid, "approved", f"push refused, trying again: {e}")
        return
    finish(cfg, store, repo, store.get(iid), tell)


def finish(cfg: Config, store: Store, repo: Path, inc: dict, tell) -> None:
    """Main has the fix: deploy it and start watching. Also resumes a run that died between the two."""
    iid, sha = inc["id"], inc["shipped_sha"]
    store.set_meta(f"pushes:{iid}", "0")
    try:
        deploy(cfg, repo, sha)
    except (ShipError, g.GitError) as e:
        store.set(iid, "needs_human", f"merged as {sha[:10]}, but {e}")
        tell(f"Incident {iid}: the fix is merged ({sha[:10]}) but not live: {e}")
        return
    # Whatever the old code logged while we worked is read now, so it cannot be mistaken for a recurrence.
    collect.collect(store, cfg.sources, tell)
    live = "live" if cfg.ship.deploy else "on main, which I take to deploy itself"
    store.set(iid, "watching", "merged and deployed" if cfg.ship.deploy else "merged", shipped_at=now().isoformat(), recurred_at=None)
    tell(f"Incident {iid}: fixed and {live} ({sha[:10]}). {inc['report']['summary']}\n"
         f"I am watching the log for {cfg.ship.watch_hours:g} hours and undo it if the error returns.")


def watch(cfg: Config, store: Store, repo: Path, inc: dict, tell) -> None:
    iid = inc["id"]
    shipped = datetime.fromisoformat(inc["shipped_at"])
    came_back = inc["recurred_at"] and datetime.fromisoformat(inc["recurred_at"]) > shipped + timedelta(seconds=cfg.ship.grace_s)
    if came_back and inc["shipped_base"]:
        undo(cfg, store, repo, inc, tell)
    elif came_back:                                      # you merged it, so undoing it is your call as well
        store.set(iid, "needs_human", "the error came back after the fix was merged")
        tell(f"Incident {iid}: the error came back after you merged the fix: {inc['message'][:200]}\n"
             "If the fix is live, look at it again. If you deploy later than you merge, set ship.grace_s to that delay.")
    elif now() - shipped > timedelta(hours=cfg.ship.watch_hours):
        has_log = inc["source"] in {s.name for s in cfg.sources}         # one you filed by hand has none
        if not has_log or store.meta(f"active:{inc['source']}") > inc["shipped_at"]:
            store.set(iid, "done", f"no recurrence in {cfg.ship.watch_hours:g} hours")
        # else: the log has been silent since. Silence is not proof, so keep watching.


def undo(cfg: Config, store: Store, repo: Path, inc: dict, tell) -> None:
    iid, sha = inc["id"], inc["shipped_sha"]
    try:
        g.refresh(repo, cfg.repo.url, cfg.repo.branch)
        g.git(repo, "revert", "--no-edit", f"{inc['shipped_base']}..{sha}")
        new = g.git(repo, "rev-parse", "HEAD").strip()
        g.net(repo, "push", "-q", "origin", f"{new}:refs/heads/{cfg.repo.branch}")
        deploy(cfg, repo, new)
    except (g.GitError, ShipError) as e:
        store.set(iid, "needs_human", f"the error came back and undoing the fix failed: {e}")
        tell(f"URGENT, incident {iid}: the error came back and I could not undo the fix {sha[:10]}: {e}")
        return
    store.set(iid, "needs_human", f"the error came back, so {sha[:10]} was undone")
    tell(f"Incident {iid}: the error came back, so I undid the fix {sha[:10]} and deployed again. It needs a person now.")
