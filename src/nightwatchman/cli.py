"""The command line."""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
import time
import traceback
from dataclasses import replace
from pathlib import Path

from . import agent, collect, config, demo, gates, sandbox, ship
from . import git as g
from .engine import Busy, Lock, Watchman
from .redact import redact
from .store import now

TEMPLATE = '''# Nightwatchman settings. Keep this file outside the repository it watches.
# Every setting with its default: docs/configuration.md

[repo]
url = ""                              # what you would give to `git clone`
branch = "main"
editable = ["src/", "tests/"]         # the only folders a fix may change

[tests]
image = ""                            # a Docker image with your project's dependencies (tests run without a network)
runner = "pytest"                     # pytest, node or custom
paths = ["tests/"]

[[sources]]                           # one block per log
type = "file"                         # file, journal (systemd) or docker
path = "/var/log/myapp.log"

[agent]
preset = "claude"                     # claude, codex, opencode or custom; to choose: nightwatchman agents

[ship]
mode = "pr"                           # "auto" merges, deploys, watches and undoes by itself: read docs/auto-mode.md first
'''


def cmd_init(args) -> int:
    path = Path(args.config)
    if path.exists():
        print(f"{path} exists already; not touching it")
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(TEMPLATE, encoding="utf-8")
    print(f"Wrote {path}. Fill in repo.url, tests.image and the log, then run: nightwatchman check")
    return 0


def cmd_check(args) -> int:
    """Try every part once and say what to fix. Starts no agent."""
    w = Watchman(config.load(args.config))
    cfg, bad = w.cfg, 0

    def step(name: str, fn) -> bool:
        nonlocal bad
        try:
            problem, note = "", fn()
        except Exception as e:  # noqa: BLE001 - the point of this command is to show what is wrong
            problem, note = str(e), ""
            bad += 1
        print(f"{'NO ' if problem else 'ok '} {name}{': ' + (problem or note) if problem or note else ''}", flush=True)
        return not problem

    def tests():
        b = gates.baseline(w.repo, g.git(w.repo, "rev-parse", "HEAD").strip(), cfg)
        if b.problem:
            raise RuntimeError(b.problem)
        w.store.set_meta("cannot_test", "")
        return f"{b.passing or 'some'} pass on {cfg.repo.branch}" + (f", {len(b.red)} already fail" if b.red else "")

    def key():
        if problem := cfg.agent.missing():
            raise RuntimeError(problem)

    def image():
        agent.build_image(cfg)
        return cfg.agent_image

    def read(s):
        collect.READERS[s.type](s, "")

    def github():
        if ship.GITHUB.match(cfg.repo.url):
            if not shutil.which("gh"):
                raise RuntimeError("install the GitHub CLI (gh) to open pull requests; without it a branch is pushed")
            ship.gh("auth", "status")
        return "" if ship.GITHUB.match(cfg.repo.url) else "not a GitHub address: a fix is pushed as a branch"

    with Lock(w.state / "lock"):
        docker = step("docker", lambda: "version " + sandbox.docker("version", "--format", "{{.Server.Version}}").decode().strip())
        cloned = step("clone the repository", lambda: g.refresh(w.repo, cfg.repo.url, cfg.repo.branch)[:10])
        if docker and cloned:
            step("run the tests", tests)
        if docker:
            step("build the agent's image", image)
        step("agent key", key)
        for s in cfg.sources:
            step(f"read the log \"{s.name}\"", lambda s=s: read(s))
        step("pull requests", github)
        if not shutil.which("gitleaks"):
            print("--  gitleaks is not installed: diffs are scanned with the built-in patterns only")
    print("\nReady: nightwatchman run --every 5" if not bad else f"\n{bad} thing(s) to fix")
    return 1 if bad else 0


def cmd_run(args) -> int:
    w = Watchman(config.load(args.config))
    while True:
        try:
            w.tick()
        except Busy as e:
            print(e)
        except Exception as e:  # noqa: BLE001 - a dropped network or a stopped Docker must not end the watch
            if not args.every:
                raise
            traceback.print_exc()                         # `health` fails too when no pass completes for two hours
            w.tell_daily("tick", f"This pass failed, so nothing was watched or fixed: {type(e).__name__}: {e}")
        if not args.every:
            return 0
        time.sleep(args.every * 60)


def cmd_status(args) -> int:
    w = Watchman(config.load(args.config))
    for p in w.problems():
        print(f"! {p}")
    rows = [i for i in w.store.all() if args.all or i["status"] not in ("done", "ignored", "dormant")]
    for i in rows:
        print(f"{i['id']:>4}  {i['status']:<12} {i['count']:>5}x  {i['source']:<14} {i['message'][:80]}")
    if not rows:
        print("no open incidents")
    return 0


def cmd_health(args) -> int:
    """For an outside monitor: exit code 1 when the watchman itself is not doing its job."""
    problems = Watchman(config.load(args.config)).problems()
    print("\n".join(problems) or "ok")
    return 1 if problems else 0


def cmd_show(args) -> int:
    w, inc = _incident(args)
    print(f"Incident {inc['id']}: {inc['status']}{' (' + inc['note'] + ')' if inc['note'] else ''}")
    print(f"{inc['source']}, seen {inc['count']} time(s), first {inc['first_seen'][:19]}, last {inc['last_seen'][:19]}\n\n{inc['message']}\n")
    for e in w.store.events(inc["id"]):
        rest = {k: v for k, v in e.items() if k not in ("at", "event") and v not in ("", [], None)}
        checks = rest.pop("checks", [])
        print(f"{e['at'][:19]}  {e['event']}  " + ", ".join(f"{k}: {v}" for k, v in rest.items()))
        for c in checks:
            print(f"{'':21}{'ok ' if c['ok'] else 'NO '} {c['name']}: {c['detail'][:300]}")
    return 0


def _incident(args) -> tuple[Watchman, dict]:
    w = Watchman(config.load(args.config))
    inc = w.store.get(args.id)
    if not inc:
        raise SystemExit(f"there is no incident {args.id}")
    return w, inc


def cmd_report(args) -> int:
    """File an error the logs do not show."""
    w = Watchman(config.load(args.config))
    detail = sys.stdin.read() if args.detail == "-" else Path(args.detail).read_text(encoding="utf-8") if args.detail else ""
    ev = collect.Event(redact(args.message), redact(detail or args.message), now())
    print(f"incident {w.store.record(collect.fingerprint('report', ev), 'report', ev.message, ev.evidence, ev.at)}")
    return 0


def cmd_retry(args) -> int:
    w, inc = _incident(args)
    if inc["status"] not in ("needs_human", "dormant", "ignored", "open", "done"):
        raise SystemExit(f"incident {inc['id']} is {inc['status']}; nothing to retry")
    w.store.set(inc["id"], "open", "you asked for another try", attempts=0, next_try_at=None)
    return 0


def cmd_ignore(args) -> int:
    w, inc = _incident(args)
    w.store.set(inc["id"], "ignored", "you ignored it")
    return 0


def cmd_pause(args) -> int:
    Watchman(config.load(args.config)).store.set_meta("paused", "yes" if args.command == "pause" else "no")
    return 0


def cmd_demo(args) -> int:
    folder = Path(args.folder) if args.folder else Path(tempfile.mkdtemp(prefix="nightwatchman-")) / "demo"
    if folder.exists():
        print(f"{folder} exists already")
        return 1
    preset = "scripted" if args.scripted else args.agent
    if args.login and preset != "codex":
        print("--login goes with --agent codex. For a Claude plan run `claude setup-token` and set CLAUDE_CODE_OAUTH_TOKEN.")
        return 1
    problem = replace(config.PRESETS[preset], login=args.login).missing() if preset in config.PRESETS else ""
    if problem:
        print(f"{problem}\n\nYour choices:\n")
        cmd_agents(args)
        return 1
    return demo.run(folder.resolve(), preset, args.model, args.review_model, args.login)


CHOICES = """claude     Claude Code. A strong choice for real work.
           With a Claude plan: run `claude setup-token`, then set CLAUDE_CODE_OAUTH_TOKEN. It uses your plan's limits.
           With an API key: set ANTHROPIC_API_KEY. You pay for what it uses.
codex      Codex. A strong choice for real work.
           With a ChatGPT plan: sign in with `codex login`, then agent.login = true. It uses your plan's limits.
           With an API key: set CODEX_API_KEY. You pay for what it uses.
opencode   OpenCode with a free model. No account, but it has a small limit that can stop a fix halfway, and its provider
           may keep your code. For a first look, not for private code.
custom     Any command that reads a task and edits a folder: docs/agents.md
"""


def cmd_agents(args) -> int:
    print(CHOICES)
    ready = [f"{name} ({'free' if not a.env else 'key found'})" for name, a in config.PRESETS.items() if not a.missing()]
    if not config.Agent(login=True).missing():
        ready.append("codex (sign-in found, with agent.login or `demo --agent codex --login`)")
    print("Ready on this computer: " + ", ".join(ready))
    print("Set your choice as agent.preset in the settings file, or try it with: nightwatchman demo --agent NAME")
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):               # a Windows console may not speak UTF-8
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(prog="nightwatchman", description="Turns errors in your logs into tested pull requests.")
    p.add_argument("--config", default=os.environ.get("NIGHTWATCHMAN_CONFIG", "nightwatchman.toml"),
                   help="the settings file (default: nightwatchman.toml, or NIGHTWATCHMAN_CONFIG)")
    sub = p.add_subparsers(dest="command", required=True, metavar="command")

    def add(name, fn, text):
        s = sub.add_parser(name, help=text, description=text)
        s.set_defaults(fn=fn)
        return s

    d = add("demo", cmd_demo, "watch it fix a real bug in a tiny example shop")
    d.add_argument("--scripted", action="store_true", help="use a stand-in for the agent: no model, no key")
    d.add_argument("--agent", choices=list(config.PRESETS), default="claude")
    d.add_argument("--login", action="store_true", help="codex: use the sign-in on this computer (a ChatGPT plan), not a key")
    d.add_argument("--model", default="", help="another model than the agent's default")
    d.add_argument("--review-model", default="", help="another model for the second agent, which reviews the fix")
    d.add_argument("--folder", help="where to work (default: a new temporary folder)")
    add("agents", cmd_agents, "which coding agents you can plug in, and which are ready on this computer")
    add("init", cmd_init, "write a settings file to fill in")
    add("check", cmd_check, "try every part once and say what to fix")
    r = add("run", cmd_run, "one pass: read the logs, follow up, work on one incident")
    r.add_argument("--every", type=float, metavar="MINUTES", help="keep going, with this pause between passes")
    s = add("status", cmd_status, "what is open")
    s.add_argument("--all", action="store_true", help="closed incidents too")
    add("health", cmd_health, "exit code 1 when the watchman itself is stuck, for an outside monitor")
    for name, fn, text in (("show", cmd_show, "everything that happened to one incident"),
                           ("retry", cmd_retry, "try an incident again"), ("ignore", cmd_ignore, "never work on it")):
        add(name, fn, text).add_argument("id", type=int)
    f = add("report", cmd_report, "file an error the logs do not show")
    f.add_argument("message")
    f.add_argument("--detail", help="a file with more evidence, or - for standard input")
    add("pause", cmd_pause, "keep reading the logs, but change nothing")
    add("resume", cmd_pause, "work again")

    args = p.parse_args(argv)
    try:
        return args.fn(args)
    except (config.ConfigError, g.GitError, sandbox.SandboxError, ship.ShipError, Busy) as e:
        print(f"nightwatchman: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
