"""One tick: read the logs, follow up what already shipped, then work on the worst open incident.

This process holds the database, the settings, the trusted clone and your git credentials. It never runs a line that an
agent wrote, except the deploy command you chose, on a fix that passed everything.
"""
from __future__ import annotations

import json
import os
import re
import traceback
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path

from . import agent, collect, gates, sandbox, ship
from . import git as g
from .config import Config
from .redact import redact
from .store import Store, now

AGENT_PAUSE = timedelta(hours=1)
FREE_OUTAGES = 6                         # a day; after that they count, in case it was no outage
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
        text = redact(text)                                # it may quote output, and it leaves this machine
        for key in self.cfg.agent.keys():
            text = text.replace(key, "[REDACTED]")
        print(text, flush=True)
        if self.cfg.notify.command:
            code, output = ship.shell(self.cfg.notify.command, 60, input=text.encode())
            if code != 0:
                print(f"(the notify command {'timed out' if code is None else 'failed: ' + output[-200:]})", flush=True)

    def tell_daily(self, key: str, text: str) -> None:
        today = f"{now():%Y-%m-%d}"
        if self.store.meta(f"told:{key}") != today:
            self.store.set_meta(f"told:{key}", today)
            self.tell(text)

    # ---- the tick ------------------------------------------------------------------------------------------------
    def tick(self) -> None:
        with Lock(self.state / "lock"):
            collect.collect(self.store, self.cfg.sources, self.tell)
            if self._paused():
                return
            self._recover()
            self._follow_up()
            if not self._settling() and (inc := self._next()):
                self._guarded(inc, self._review if inc["status"] == "in_review" else self._work)
                collect.collect(self.store, self.cfg.sources, self.tell)      # that may have taken an hour
            self.store.set_meta("last_tick", now().isoformat())

    def _paused(self) -> bool:
        return self.store.meta("paused") == "yes"

    def _settling(self) -> bool:
        """Right after a deploy the log is read again before a long run starts. A line in a log file counts from the last look,
        so one look inside the grace period, followed by an hour of work, would excuse an hour of errors."""
        fresh = (now() - timedelta(seconds=self.cfg.ship.grace_s)).isoformat()
        return any(i["shipped_base"] and i["shipped_at"] > fresh for i in self.store.all("watching"))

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
        for old in todo:
            inc = self.store.get(old["id"])
            if inc["status"] != old["status"] or self._paused():
                continue                                   # you changed your mind while an earlier one was looked after
            try:
                if inc["status"] == "watching":
                    ship.watch(self.cfg, self.store, self.repo, inc, self.tell)
                elif inc["status"] == "pr_open":
                    ship.follow_pr(self.store, self.repo, main, inc)
                else:
                    self._merge(inc)
            except Exception as e:  # noqa: BLE001 - whatever it is, the other fixes still need watching
                self.store.event(inc["id"], "follow_up_failed", error=f"{type(e).__name__}: {e}"[:300])
                self.tell_daily(f"follow_up:{inc['id']}", f"Incident {inc['id']}: I could not check on its fix: {e}")

    def _next(self) -> dict | None:
        t = now().isoformat()
        if self.store.meta("agent_down_until") > t:
            return None
        midnight = now().replace(hour=0, minute=0, second=0, microsecond=0)
        # Counted when it starts, so that a crash of this program cannot hide a run. Known outages are taken off again.
        used = self.store.count_since("agent_started", midnight) - min(FREE_OUTAGES, self.store.count_since("agent_outage", midnight))
        left = self.cfg.limits.agent_runs_per_day - used
        # A fix that could not be reviewed today is started tomorrow.
        need = {"in_review": 1, "open": 1 if self.cfg.review.when == "never" else 2}
        ready = [i for s in need if left >= need[s] for i in self.store.all(s) if (i["next_try_at"] or "") <= t]
        # A checked fix goes first, unless its reviewer keeps failing: that must not hold up everything else.
        return min(ready, key=lambda i: (self._in_a_row(i["id"], "agent_crashed", "agent_outage"), i["status"] != "in_review",
                                         -i["count"], i["first_seen"]), default=None)

    def _in_a_row(self, iid: int, *names: str) -> int:
        """How often this happened with the incident since an agent last answered."""
        n = 0
        for e in self.store.events(iid):
            n = 0 if e["event"] == "agent_answered" else n + (e["event"] in names)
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
            if self._in_a_row(iid, "agent_crashed") >= CRASHES:
                self.store.event(iid, "agent_answered", problem="crashed too often")
                if self._still(iid, "in_review"):          # the fix is good as far as anyone knows: do not write it again
                    self.store.set(iid, "needs_human", f"the reviewer crashed {CRASHES} times in a row: {e}")
                    self.tell(f"Incident {iid}: a fix passed the tests, but the reviewer crashed {CRASHES} times in a row: {e}\n"
                              f"The fix is in {self.state / 'patches' / f'{iid}.patch'}")
                    return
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
        """You may have ignored it while an agent or the tests were running."""
        return self.store.get(iid)["status"] == status

    def _work(self, inc: dict) -> None:
        iid, attempt = inc["id"], inc["attempts"] + 1
        base = g.refresh(self.repo, self.cfg.repo.url, self.cfg.repo.branch)
        main = self._baseline(base)
        if main.problem:
            self._later(iid, "the checks cannot run")
            self.tell_daily("baseline", f"I found errors but cannot test any fix, so I am not trying: {main.problem}")
            return
        if not self._still(iid, "open") or self._paused():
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
        if not self._still(iid, "in_review") or self._paused():      # paused: it is delivered when you resume
            return
        if self.cfg.ship.mode == "auto" and not ship.unsure(self.store.get(iid)["report"]):
            self.store.set(iid, "approved", "passed every check")
            self._merge(self.store.get(iid))
        else:
            ship.open_pr(self.cfg, self.store, self.repo, self.store.get(iid), self.tell)

    def _merge(self, inc: dict) -> None:
        def rejudge(main: str, head: str) -> tuple[str, dict]:
            b = self._baseline(main)
            if b.problem:                                  # not the fix's fault: it waits
                raise ship.ShipError(f"main moved and the checks cannot run there: {b.problem}")
            v = gates.judge(self.repo, main, head, inc["report"]["test"], inc["message"], self.cfg, b)
            self.store.event(inc["id"], "checks", ok=v.ok, checks=[asdict(c) for c in v.checks], why="main moved")
            review = [c for c in inc["report"]["checks"] if c["name"] == "review"]
            return v.why, {**inc["report"], "checks": [asdict(c) for c in v.checks] + review, "already_red": v.already_red, "flaky": v.flaky}
        ship.merge(self.cfg, self.store, self.repo, inc, self.tell, rejudge)

    def _baseline(self, base: str) -> gates.Baseline:
        """The suite on main, once per commit and image. A setup that cannot run is not remembered: you may be fixing it."""
        key = f"{base}|{self.cfg.tests}|{sandbox.image_id(self.cfg.tests.image)}"
        cached = json.loads(self.store.meta("baseline", "{}"))
        if cached.get("key") == key:
            self.store.set_meta("cannot_test", "")
            return gates.Baseline(red=cached["red"], passing=cached["passing"])
        b = gates.baseline(self.repo, base, self.cfg)
        self.store.set_meta("cannot_test", b.problem[:300])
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
        # The log is read at the start of a pass, and a pass may be an agent working for a while. Not for ever, though.
        busy = self._running()
        for name in collect.blind(self.store, self.cfg.sources, self.longest() if busy else timedelta(minutes=30)):
            out.append(f"the log \"{name}\" has not been read for a while")
        if (problem := self.store.meta("cannot_test")) and self.store.all("open"):
            out.append(f"no fix can be tested: {problem}")
        if self.store.meta("paused") == "yes":
            out.append("paused (nightwatchman resume)")
        if (until := self.store.meta("agent_down_until")) > now().isoformat():
            out.append(f"the agent was not available; next try {datetime.fromisoformat(until):%H:%M} UTC")
        if self.store.meta("last_tick") < (now() - max(timedelta(hours=2), self.longest() if busy else timedelta())).isoformat():
            out.append("no pass has been completed for hours")
        return out

    def _running(self) -> bool:
        try:
            with Lock(self.state / "lock"):
                return False
        except Busy:
            return True

    def longest(self) -> timedelta:
        """How long one pass may take when the agent, the reviewer and every test run use all of their time."""
        c = self.cfg
        return timedelta(minutes=30, seconds=c.agent.timeout_s + c.review.timeout_s + 8 * c.tests.timeout_s)
