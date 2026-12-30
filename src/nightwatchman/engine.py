"""One tick: read the logs, follow up what already shipped, then work on the worst open incident.

This process holds the database, the settings, the trusted clone and your git credentials. It never runs a line that an
agent wrote, except the deploy command you chose, on a fix that passed everything.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import traceback
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path

from . import agent, collect, gates, sandbox, ship
from . import git as g
from .config import Config
from .store import Store, now

AGENT_PAUSE = timedelta(hours=1)
CRASHES = 3                              # in a row on one incident, before it costs an attempt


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
        """Watching comes first, and one that cannot be looked up does not stop the others."""
        todo = [i for s in ("watching", "pr_open", "approved") for i in self.store.all(s)]
        if not todo:
            return
        try:
            main = g.refresh(self.repo, self.cfg.repo.url, self.cfg.repo.branch)
        except g.GitError as e:
            self.tell_daily("follow_up", f"I could not check on earlier fixes: {e}")
            return
        for inc in todo:
            try:
                if inc["status"] == "watching":
                    ship.watch(self.cfg, self.store, self.repo, inc, self.tell)
                elif inc["status"] == "pr_open":
                    ship.follow_pr(self.store, self.repo, main, inc)
                else:
                    self._merge(inc)
            except (g.GitError, ship.ShipError, sandbox.SandboxError) as e:
                self.store.event(inc["id"], "follow_up_failed", error=str(e)[:300])
                self.tell_daily(f"follow_up:{inc['id']}", f"Incident {inc['id']}: I could not check on its fix: {e}")

    def _next(self) -> dict | None:
        t = now().isoformat()
        if self.store.meta("agent_down_until") > t:
            return None
        midnight = now().replace(hour=0, minute=0, second=0, microsecond=0)
        # Counted when it starts, so that a crash of this program cannot hide a run. Known outages are taken off again.
        used = self.store.count_since("agent_started", midnight) - self.store.count_since("agent_outage", midnight)
        left = self.cfg.limits.agent_runs_per_day - used
        waiting = [i for i in self.store.all("in_review") if (i["next_try_at"] or "") <= t]
        if left > 0 and waiting:
            return waiting[0]
        if left < 2:                                      # a fix that could not be reviewed today is started tomorrow
            return None
        ready = [i for i in self.store.all("open") if (i["next_try_at"] or "") <= t]
        return min(ready, key=lambda i: (self._crashes(i["id"]), -i["count"], i["first_seen"]), default=None)

    def _crashes(self, iid: int) -> int:
        """How often the agent has crashed on this incident since it last answered."""
        n = 0
        for e in self.store.events(iid):
            n = 0 if e["event"] == "agent_answered" else n + (e["event"] == "agent_crashed")
        return n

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
            self.store.event(iid, "agent_crashed" if isinstance(e, agent.AgentCrashed) else "agent_outage", error=str(e)[:300])
            if self._crashes(iid) >= CRASHES:
                self.store.event(iid, "agent_answered", problem="crashed too often")
                self._retry(iid, f"the agent crashed on this {CRASHES} times in a row: {e}")
                return
            self.store.set_meta("agent_down_until", (now() + AGENT_PAUSE).isoformat())
            self._later(iid, f"the agent is not available: {e}")
            self.tell_daily("agent", f"The agent is not available, so nothing gets fixed: {e}\nI try again every hour.")
        except (sandbox.SandboxError, g.GitError, ship.ShipError) as e:
            self._later(iid, f"{type(e).__name__}: {e}")
            self.tell_daily("setup", f"Something around the agent is broken, so nothing gets fixed: {e}")
        except Exception as e:  # noqa: BLE001 - a mistake in this program must not send one incident round for ever
            self.store.event(iid, "error", traceback=traceback.format_exc()[-3000:])
            self._retry(iid, f"{type(e).__name__}: {e}")

    def _still(self, iid: int, status: str) -> bool:
        """You may have ignored it while an agent was working."""
        return self.store.get(iid)["status"] == status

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
        self.store.event(iid, "agent_started", role="fix")
        report, head = agent.fix(self.cfg, self.repo, inc, base)
        self.store.event(iid, "agent_answered", role="fix", attempt=attempt, **asdict(report), commit=head)
        self.store.update(iid, report=json.dumps(asdict(report)))
        if not self._still(iid, "working"):
            return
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
        report = {**inc["report"], "checks": checks, "already_red": v.already_red, "flaky": v.flaky}
        self.store.update(iid, report=json.dumps(report), fix_sha=head)
        if not v.ok:
            return self._retry(iid, v.why)
        if not self._still(iid, "working"):
            return
        self.store.set(iid, "in_review", "passed the checks", next_try_at=None)
        if self.cfg.review.when == "always":
            self._review(self.store.get(iid))
        else:
            self._reviewed(iid, "not reviewed by a second agent (turned off)")

    def _review(self, inc: dict) -> None:
        """Its own state: when the reviewer is not available, the checked fix waits instead of being written again."""
        iid = inc["id"]
        if any(c["name"] == "review" for c in inc["report"]["checks"]):       # approved before; only the delivery failed
            return self._deliver(iid)
        self.store.event(iid, "agent_started", role="review")
        approved, problems = agent.review(self.cfg, self.repo, inc, inc["base_sha"], inc["fix_sha"])
        self.store.event(iid, "agent_answered", role="review", approved=approved, problems=[] if approved else problems)
        if not self._still(iid, "in_review"):
            return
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
        def rejudge(main: str, head: str) -> tuple[str, bool]:
            b = self._baseline(main)
            if b.problem or b.red:
                return b.problem or "tests on main are failing", False
            v = gates.judge(self.repo, main, head, inc["report"]["test"], inc["message"], self.cfg, b)
            self.store.event(inc["id"], "checks", ok=v.ok, checks=[asdict(c) for c in v.checks], why="main moved")
            return v.why, bool(v.flaky)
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
        """Not the incident's fault: try again later, no attempt spent. Only work in progress goes back; a fix that waits for
        its review keeps waiting, and one that is on its way to main is picked up where it stopped."""
        status = self.store.get(iid)["status"]
        if status in ("open", "working", "in_review"):
            self.store.set(iid, "in_review" if status == "in_review" else "open", note, next_try_at=self._soon())
        else:
            self.store.event(iid, "interrupted", note=note)

    def _retry(self, iid: int, why: str) -> None:
        if self.store.get(iid)["status"] not in ("open", "working", "in_review"):
            return self._later(iid, why)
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
