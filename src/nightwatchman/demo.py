"""`nightwatchman demo`: a tiny shop with a real bug, its real crash in a real log, and the whole path to a fix.

Everything happens in one new folder, with a local git repository as the "remote". Nothing is pushed anywhere.
"""
from __future__ import annotations

import base64
import json
import shutil
import subprocess
import sys
from pathlib import Path

from . import agent, config, sandbox
from . import git as g
from .engine import Watchman

EXAMPLE = Path(__file__).with_name("example")
IMAGE = "nightwatchman-demo-tests"
TEAS = [{"name": "Earl Grey", "reviews": [{"stars": 3}]}, {"name": "Sencha", "reviews": [{"stars": 5}, {"stars": 4}]}]
MATCHA = {"name": "Matcha", "reviews": []}


def make_repo(folder: Path) -> Path:
    """The example as a bare repository with one commit; returns its path."""
    work, bare = folder / "shop-work", folder / "shop.git"
    shutil.copytree(EXAMPLE, work, ignore=shutil.ignore_patterns("scripted_agent.py", "__pycache__"))
    g.git(folder, "init", "-q", "--bare", "-b", "main", str(bare))
    g.git(work, "init", "-q", "-b", "main")
    g.git(work, "add", "-A")
    g.git(work, "commit", "-q", "-m", "Tea shop")
    g.git(work, "push", "-q", str(bare), "main")
    return bare


def serve(work: Path, log: Path, teas: list[dict]) -> str:
    """Render the shop's page once, with its log going where a server's log would."""
    data = work.parent / "teas.json"
    data.write_text(json.dumps(teas), encoding="utf-8")
    with open(log, "ab") as f:
        return subprocess.run([sys.executable, "-m", "shop", str(data)], cwd=work, stdout=subprocess.PIPE, stderr=f,
                              timeout=60).stdout.decode()


def settings(folder: Path, bare: Path, preset: str, log: Path, model: str = "",
             review_model: str = "", login: bool = False) -> config.Config:
    raw = {"repo": {"url": bare.as_posix(), "editable": ["shop/", "tests/"]}, "tests": {"image": IMAGE},
           "sources": [{"name": "shop", "path": log.as_posix()}], "agent": {"preset": preset, "model": model, "login": login},
           "review": {"model": review_model}}
    if preset == "scripted":
        code = base64.b64encode((EXAMPLE / "scripted_agent.py").read_bytes()).decode()
        raw["agent"] = {"preset": "custom", "command": "python /opt/scripted_agent.py",
                        "install": f"echo {code} | base64 -d > /opt/scripted_agent.py"}
    path = folder / f"watchman-{preset}" / "nightwatchman.toml"
    path.parent.mkdir()
    path.write_text(_toml(raw), encoding="utf-8")         # a real settings file, so every other command works on it too
    return config.load(path)


def _toml(raw: dict) -> str:
    """JSON strings and lists are valid TOML."""
    out = []
    for name, value in raw.items():
        for table in value if isinstance(value, list) else [value]:
            out.append(f"[[{name}]]" if isinstance(value, list) else f"[{name}]")
            out += [f"{k} = {json.dumps(v)}" for k, v in table.items()] + [""]
    return "\n".join(out)


def build_images(cfg: config.Config) -> None:
    sandbox.docker("build", "-q", "-t", IMAGE, "-", timeout=900,
                   input=b"FROM python:3.12-slim\nRUN pip install --no-cache-dir pytest==8.4.2\n")
    agent.build_image(cfg)


def run(folder: Path, preset: str, model: str = "", review_model: str = "", login: bool = False) -> int:
    folder.mkdir(parents=True)
    log, bare = folder / "shop.log", make_repo(folder)
    work = folder / "shop-work"
    log.touch()
    cfg = settings(folder, bare, preset, log, model, review_model, login)
    print("Building the two images (a few minutes the first time)...", flush=True)
    build_images(cfg)
    w = Watchman(cfg)
    w.tick()                                              # sees the log for the first time: only what comes next counts

    print("\nThe shop's page, with two teas:\n" + _indent(serve(work, log, TEAS)))
    print("\nSomeone adds Matcha, which nobody has reviewed yet. The page is empty, and the log says:")
    serve(work, log, [*TEAS, MATCHA])
    print(_indent(log.read_text(encoding="utf-8").strip().split("\n")[-1]))
    print(f"\nNightwatchman reads the log. The agent ({preset}) is working on it...", flush=True)
    w.tick()

    inc = w.store.all()[0]
    show = f"nightwatchman --config \"{cfg.home / 'nightwatchman.toml'}\" show {inc['id']}"
    for c in inc["report"].get("checks", []):
        print(f"  {'ok ' if c['ok'] else 'NO '} {c['name']:<8} {c['detail']}")
    if inc["status"] != "pr_open":
        print(f"\nNot fixed. The incident is now \"{inc['status']}\": {inc['note']}")
        print(f"Its whole story: {show}")
        return 1
    print("\nThe fix:\n" + _indent(g.git(bare, "show", "--format=%s", inc["fix_sha"])))
    g.git(work, "fetch", "-q", str(bare), inc["branch"])
    g.git(work, "merge", "-q", "--ff-only", "FETCH_HEAD")
    print("\nThe page with that branch merged:\n" + _indent(serve(work, log, [*TEAS, MATCHA])))
    print(f"\nIts whole story: {show}\n"
          f"To clean up, delete {folder} and run: docker rmi {cfg.agent_image} {IMAGE}")
    return 0


def _indent(text: str) -> str:
    return "\n".join("    " + ln for ln in text.rstrip().split("\n"))
