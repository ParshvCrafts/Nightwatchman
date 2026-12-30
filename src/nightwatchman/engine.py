"""One tick: read the logs, follow up what already shipped, then work on the worst open incident.

This process holds the database, the settings, the trusted clone and your git credentials. It never runs a line that an
agent wrote, except the deploy command you chose, on a fix that passed everything.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path

from . import agent, collect, gates, sandbox, ship
from . import git as g
from .config import Config
from .store import Store, now

AGENT_PAUSE = timedelta(hours=1)


class Busy(Exception):
    pass


class Lock:
    """One tick at a time. The operating system drops the lock if the process dies."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(path, "a+b")

    def __enter__(self):
        try:
            if os.name == "nt":
                import msvcrt
                self.f.seek(0)
                msvcrt.locking(self.f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.f.close()
            raise Busy("another run is still working") from None
        return self

    def __exit__(self, *exc):
        self.f.close()


class Watchman:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.state = cfg.home / "state"
        self.repo = self.state / "trusted"
        self.store = Store(self.state / "incidents.db")

    # ---- telling you ---------------------------------------------------------------------------------------------
    def tell(self, text: str) -> None:
        print(text, flush=True)
        if self.cfg.notify.command:
            try:
                p = subprocess.run(self.cfg.notify.command, shell=True, input=text.encode(), capture_output=True, timeout=60)
                error = p.stderr.decode("utf-8", "replace")[-200:] if p.returncode else ""
            except subprocess.TimeoutExpired:
                error = "timed out"
            if error:
                print(f"(the notify command failed: {error})", flush=True)

    def tell_daily(self, key: str, text: str) -> None:
        today = f"{now():%Y-%m-%d}"
        if self.store.meta(f"told:{key}") != today:
            self.store.set_meta(f"told:{key}", today)
            self.tell(text)

    # ---- the tick ------------------------------------------------------------------------------------------------
    def tick(self) -> None:
        with Lock(self.state / "lock"):
            collect.collect(self.store, self.cfg.sources, self.tell)
            if self.store.meta("paused") == "yes":
                return
            self._recover()
            self._follow_up()
            if inc := self._next():
                self._guarded(inc, self._review if inc["status"] == "in_review" else self._work)
            self.store.set_meta("last_tick", now().isoformat())

    def _recover(self) -> None:
        sandbox.sweep(self.cfg.agent_image)
        for inc in self.store.all("working"):
            self.store.set(inc["id"], "open", "the last run was interrupted")
        if not (stuck := self.store.all("shipping")):
            return
        main = g.refresh(self.repo, self.cfg.repo.url, self.cfg.repo.branch)
        for inc in stuck:                                 # died between the push and the end of the deploy
            if g.ok(self.repo, "merge-base", "--is-ancestor", inc["shipped_sha"], main):
                ship.finish(self.cfg, self.store, self.repo, inc, self.tell)
            else:
                self.store.set(inc["id"], "approved", "the last run was interrupted before the merge")

    def _follow_up(self) -> None:
        if not any(self.store.all(s) for s in ("pr_open", "approved", "watching")):
            return
        try:
            main = g.refresh(self.repo, self.cfg.repo.url, self.cfg.repo.branch)
            ship.follow_prs(self.cfg, self.store, self.repo, main)
            for inc in self.store.all("approved"):
                self._merge(inc)
            ship.watch(self.cfg, self.store, self.repo, self.tell)
        except (g.GitError, ship.ShipError) as e:
            self.store.event(None, "follow_up_failed", error=str(e)[:300])
            self.tell_daily("follow_up", f"I could not check on earlier fixes: {e}")

    def _next(self) -> dict | None:
        t = now().isoformat()
        if self.store.meta("agent_down_until") > t:
            return None
        midnight = now().replace(hour=0, minute=0, second=0, microsecond=0)
        left = self.cfg.limits.agent_runs_per_day - self.store.count_since("agent_answered", midnight)
        waiting = [i for i in self.store.all("in_review") if (i["next_try_at"] or "") <= t]
        if left > 0 and waiting:
            return waiting[0]
        if left < 2:                                      # a fix that could not be reviewed today is started tomorrow
            return None
        ready = [i for i in self.store.all("open") if (i["next_try_at"] or "") <= t]
        return min(ready, key=lambda i: (-i["count"], i["first_seen"]), default=None)

    # ---- one incident --------------------------------------------------------------------------------------------
    def _guarded(self, inc: dict, step) -> None:
        """Run a step. Only an answer that was no good costs the incident an attempt; an outage around it does not."""
        iid = inc["id"]
        try:
            step(inc)
        except agent.BadAnswer as e:
            self.store.event(iid, "agent_answered", problem=str(e)[:300])
            self._retry(iid, str(e))
        except agent.AgentDown as e:
            self.store.set_meta("agent_down_until", (now() + AGENT_PAUSE).isoformat())
            self._later(iid, f"the agent is not available: {e}")
            self.tell_daily("agent", f"The agent is not available, so nothing gets fixed: {e}\nI try again every hour.")
        except (sandbox.SandboxError, g.GitError, ship.ShipError) as e:
            self._later(iid, f"{type(e).__name__}: {e}")
            self.tell_daily("setup", f"Something around the agent is broken, so nothing gets fixed: {e}")

    def _work(self, inc: dict) -> None:
        iid, attempt = inc["id"], inc["attempts"] + 1
        base = g.refresh(self.repo, self.cfg.repo.url, self.cfg.repo.branch)
        main = self._baseline(base)
        if main.problem:
            self._later(iid, "the checks cannot run")
            self.tell_daily("baseline", f"I found errors but cannot test any fix, so I am not trying: {main.problem}")
            return
        words = re.sub(r"[^a-z0-9]+", "-", inc["message"].lower()).strip("-")[:40].strip("-")
        self.store.set(iid, "working", f"attempt {attempt}", base_sha=base, branch=f"nightwatchman/{iid}-{words or 'fix'}")
        report, head = agent.fix(self.cfg, self.repo, inc, base)
        self.store.event(iid, "agent_answered", role="fix", attempt=attempt, **asdict(report), commit=head)
        self.store.update(iid, report=json.dumps(asdict(report)))
        if report.status == "not_a_bug":
            self.store.set(iid, "dormant", f"not a bug: {report.cause}")
            self.tell(f"Incident {iid} is not a bug, according to the agent: {report.cause}\nIt wakes up if the error returns.")
        elif report.status == "needs_human":
            self.store.set(iid, "needs_human", report.cause)
            self.tell(f"Incident {iid} needs you: {report.cause}")
        elif report.status == "cannot_fix":
            self._retry(iid, f"the agent could not fix it: {report.cause}")
        elif not head:
            self._retry(iid, "the agent said \"fixed\" but changed nothing")
        else:
            self._check(iid, base, head, main)

    def _check(self, iid: int, base: str, head: str, main: gates.Baseline) -> None:
        inc = self.store.get(iid)
        self._save_patch(iid, base, head)
        v = gates.judge(self.repo, base, head, inc["report"]["test"], inc["message"], self.cfg, main)
        checks = [asdict(c) for c in v.checks]
        self.store.event(iid, "checks", ok=v.ok, checks=checks)
        report = {**inc["report"], "checks": checks, "size": v.change.size, "already_red": v.already_red, "flaky": v.flaky}
        self.store.update(iid, report=json.dumps(report), fix_sha=head)
        if not v.ok:
            return self._retry(iid, v.why)
        rule = self.cfg.review.when
        if rule == "always" or (rule == "larger" and (v.change.size != "small" or v.flaky or v.already_red)):
            self.store.set(iid, "in_review", "passed the checks", next_try_at=None)
            return self._review(self.store.get(iid))
        why = "small" if rule == "larger" else "turned off"
        self.store.set(iid, "in_review", "no review needed", next_try_at=None)
        self._reviewed(iid, f"not reviewed by a second agent ({why})")

    def _review(self, inc: dict) -> None:
        """Its own state: when the reviewer is not available, the checked fix waits instead of being written again."""
        iid = inc["id"]
        if any(c["name"] == "review" for c in inc["report"]["checks"]):       # approved before; only the delivery failed
            return self._deliver(iid)
        approved, problems = agent.review(self.cfg, self.repo, inc, inc["base_sha"], inc["fix_sha"])
        self.store.event(iid, "agent_answered", role="review", approved=approved, problems=[] if approved else problems)
        if not approved:
            return self._retry(iid, "review: " + "; ".join(problems))
        self._reviewed(iid, "a second agent read the change and approved it")

    def _reviewed(self, iid: int, detail: str) -> None:
        report = self.store.get(iid)["report"]
        report["checks"].append(asdict(gates.Check("review", True, detail)))
        self.store.update(iid, report=json.dumps(report))
        self._deliver(iid)

    def _deliver(self, iid: int) -> None:
        report = self.store.get(iid)["report"]
        # In auto mode too, a person decides when a test was red on main or flaky: green proves less then.
        if self.cfg.ship.mode == "auto" and not report["already_red"] and not report["flaky"]:
            self.store.set(iid, "approved", "passed every check")
            self._merge(self.store.get(iid))
        else:
            ship.open_pr(self.cfg, self.store, self.repo, self.store.get(iid), self.tell)

    def _merge(self, inc: dict) -> None:
        def rejudge(main: str, head: str) -> str:
            b = self._baseline(main)
            if b.problem or b.red:
                return b.problem or "tests on main are failing"
            v = gates.judge(self.repo, main, head, inc["report"]["test"], inc["message"], self.cfg, b)
            self.store.event(inc["id"], "checks", ok=v.ok, checks=[asdict(c) for c in v.checks], why="main moved")
            return v.why
        ship.merge(self.cfg, self.store, self.repo, inc, self.tell, rejudge)

    def _baseline(self, base: str) -> gates.Baseline:
        """The suite on main, once per commit. A setup that cannot run is not remembered: you may be fixing it."""
        key = f"{base}|{self.cfg.tests}"
        cached = json.loads(self.store.meta("baseline", "{}"))
        if cached.get("key") == key:
            return gates.Baseline(red=cached["red"], passing=cached["passing"])
        b = gates.baseline(self.repo, base, self.cfg)
        if not b.problem:
            self.store.set_meta("baseline", json.dumps({"key": key, "red": b.red, "passing": b.passing}))
        return b

    def _save_patch(self, iid: int, base: str, head: str) -> None:
        folder = self.state / "patches"
        folder.mkdir(exist_ok=True)
        (folder / f"{iid}.patch").write_bytes(g.git(self.repo, "diff", "--binary", base, head, text=False))

    def _later(self, iid: int, note: str) -> None:
        """Not the incident's fault: try again later, no attempt spent. A fix that waits for its review keeps waiting."""
        status = "in_review" if self.store.get(iid)["status"] == "in_review" else "open"
        self.store.set(iid, status, note, next_try_at=self._soon())

    def _retry(self, iid: int, why: str) -> None:
        attempts = self.store.get(iid)["attempts"] + 1
        if attempts >= self.cfg.limits.attempts:
            self.store.set(iid, "needs_human", why, feedback=why, attempts=attempts)
            self.tell(f"Incident {iid} needs you. I tried {attempts} time(s) and no fix passed. Last reason: {why[:600]}\n"
                      f"The last attempt is in {self.state / 'patches' / f'{iid}.patch'}")
        else:
            self.store.set(iid, "open", why, feedback=why, attempts=attempts, next_try_at=self._soon())

    def _soon(self) -> str:
        return (now() + timedelta(minutes=self.cfg.limits.retry_after_min)).isoformat()

    # ---- for you ------------------------------------------------------------------------------------------------
    def problems(self) -> list[str]:
        """What `status` warns about and `health` fails on."""
        out = []
        for name in collect.blind(self.store, self.cfg.sources, timedelta(minutes=30)):
            out.append(f"the log \"{name}\" has not been read in the last 30 minutes")
        if self.store.meta("paused") == "yes":
            out.append("paused (nightwatchman resume)")
        if (until := self.store.meta("agent_down_until")) > now().isoformat():
            out.append(f"the agent was not available; next try {datetime.fromisoformat(until):%H:%M} UTC")
        return out
