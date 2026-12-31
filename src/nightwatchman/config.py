"""Settings: one TOML file that lives outside the repository being watched, so no fix can change it.

A misspelt setting stops the start with a message that names it.
"""
from __future__ import annotations

import hashlib
import os
import re
import shlex
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

from . import login


class ConfigError(Exception):
    pass


@dataclass
class Repo:
    url: str = ""                       # anything `git clone` accepts, including a local path
    branch: str = "main"
    editable: list[str] = field(default_factory=list)      # the only folders a fix may touch
    protected: list[str] = field(default_factory=list)     # exceptions inside them


@dataclass
class Tests:
    image: str = ""                     # a Docker image with your project's dependencies; tests run offline
    runner: str = "pytest"              # pytest | node | custom
    paths: list[str] = field(default_factory=lambda: ["tests/"])
    suite: str = ""                     # custom only: the full suite
    one: str = ""                       # custom only: one test, with {test} where its id goes
    passed: str = ""                    # custom only: a regex that shows at least one test passed
    failed: str = ""                    # custom only: a regex that shows a test failed
    timeout_s: int = 1200


@dataclass
class Source:
    name: str = ""
    type: str = "file"                  # file | journal | docker
    path: str = ""                      # file: the log file
    unit: str = ""                      # journal: the systemd unit
    container: str = ""                 # docker: the container
    errors: list[str] = field(default_factory=lambda: [r"\b(ERROR|CRITICAL|FATAL)\b"])
    ignore: list[str] = field(default_factory=list)


@dataclass
class Agent:
    preset: str = "claude"              # claude | codex | opencode | custom
    model: str = ""                     # presets: another model than the agent's default
    command: str = ""                   # custom: a shell command; the task is on standard input
    install: str = ""                   # custom: a Dockerfile RUN line that installs it
    env: list[str] = field(default_factory=list)           # names of the variables that hold its key
    hosts: list[str] = field(default_factory=list)         # the only hosts it may reach (HTTPS)
    timeout_s: int = 2700
    login: bool = False                 # codex only: use the sign-in on this computer (a ChatGPT plan) instead of a key

    def keys(self) -> list[str]:
        """The values of its keys, to look for them where they do not belong."""
        found = [os.environ.get(name, "") for name in self.env]
        if self.login:
            try:
                found += login.tokens().values()
            except login.NoLogin:
                pass                                       # then no agent can run either
        return [v for v in found if len(v) >= 8]

    def missing(self) -> str:
        """What keeps it from starting, or "" when it has what it needs."""
        if self.login:
            try:
                login.prepare()
            except login.NoLogin as e:
                return str(e)
        elif self.env and not any(os.environ.get(k) for k in self.env):
            return f"no key: set {' or '.join(self.env)}"
        return ""


@dataclass
class Review:
    when: str = "always"                # always | never (pull requests only)
    model: str = ""                     # presets: another model than the one that writes the fix
    command: str = ""                   # another command than agent.command, from the same image
    timeout_s: int = 1200


@dataclass
class Ship:
    mode: str = "pr"                    # pr | auto
    deploy: str = ""                    # auto: your deploy command; it gets the commit in NIGHTWATCHMAN_SHA
    deploy_timeout_s: int = 900
    watch_hours: float = 24.0
    grace_s: int = 180                  # errors this soon after a deploy are the restart, not a recurrence


@dataclass
class Limits:
    attempts: int = 3                   # per incident
    agent_runs_per_day: int = 10        # fixes and reviews together
    retry_after_min: int = 30
    files: int = 15
    lines: int = 800


@dataclass
class Notify:
    command: str = ""                   # gets the message on standard input; empty = print


@dataclass
class Config:
    home: Path
    repo: Repo
    tests: Tests
    sources: list[Source]
    agent: Agent
    review: Review
    ship: Ship
    limits: Limits
    notify: Notify

    @property
    def agent_image(self) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", self.home.name.lower()).strip("-") or "default"
        # The folder's path is in the name too: two watchmen on one machine must not share containers.
        return f"nightwatchman-agent-{slug}-{hashlib.sha256(str(self.home).encode()).hexdigest()[:8]}"


MODEL = " --model {model}"
PRESETS = {
    # In all of them, the container is the wall, so the agent's own permission prompts are off inside it.
    "claude": Agent(
        preset="claude", command="claude -p --dangerously-skip-permissions --model {model}",
        install="npm install -g --prefix /opt/agent @anthropic-ai/claude-code",
        env=["ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"], hosts=["api.anthropic.com"]),
    "codex": Agent(
        preset="codex", command="codex exec --skip-git-repo-check --sandbox danger-full-access --model {model} -",
        install="npm install -g --prefix /opt/agent @openai/codex",
        env=["CODEX_API_KEY"], hosts=["api.openai.com"]),
    # A free model without an account. Its provider may keep what it reads, so use it for code that is public anyway.
    "opencode": Agent(
        preset="opencode", command="opencode run --auto --print-logs --log-level ERROR --model {model}", model="opencode/big-pickle",
        install="npm install -g --prefix /opt/agent opencode-ai", hosts=["opencode.ai"]),
}
# Free limits are per model, so the reviewer brings its own. It also makes for a more independent opinion.
REVIEW_MODELS = {"opencode": "opencode/deepseek-v4.1-flash-free"}
SECTIONS = {"repo": Repo, "tests": Tests, "agent": Agent, "review": Review, "ship": Ship, "limits": Limits,
            "notify": Notify}


def _section(name: str, cls, raw):
    if not isinstance(raw, dict):
        raise ConfigError(f"[{name}] must be a table")
    known = {f.name: f for f in fields(cls)}
    for key, value in raw.items():
        if key not in known:
            raise ConfigError(f"unknown setting {name}.{key} (known: {', '.join(known)})")
        default = getattr(cls(), key)
        ok = isinstance(value, (int, float)) and not isinstance(value, bool) if isinstance(default, float) \
            else type(value) is type(default)
        if not ok:
            raise ConfigError(f"{name}.{key} must be a {type(default).__name__}, got {value!r}")
        if isinstance(default, list) and not all(isinstance(v, str) for v in value):
            raise ConfigError(f"{name}.{key} must be a list of strings")
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value <= 0:
            raise ConfigError(f"{name}.{key} must be more than 0")
    return cls(**raw)


def _choice(name: str, value: str, allowed: tuple[str, ...]) -> None:
    if value not in allowed:
        raise ConfigError(f"{name} must be one of {', '.join(allowed)}, got {value!r}")


def _with_model(command: str, model: str) -> str:
    return command.replace(MODEL, f" --model {shlex.quote(model)}" if model else "")      # none: the agent picks its own


def parse(raw: dict, home: Path) -> Config:
    for key in raw:
        if key not in (*SECTIONS, "sources"):
            raise ConfigError(f"unknown section [{key}] (known: {', '.join(SECTIONS)}, sources)")
    made = {name: _section(name, cls, raw.get(name, {})) for name, cls in SECTIONS.items()}
    sources = [_section("sources", Source, s) for s in raw.get("sources", [])]
    repo, tests, agent, review = made["repo"], made["tests"], made["agent"], made["review"]

    if not repo.url:
        raise ConfigError("repo.url is missing")
    if not repo.editable:
        raise ConfigError("repo.editable is missing: list the folders a fix may change, for example [\"src/\", \"tests/\"]")
    for key, paths in (("repo.editable", repo.editable), ("repo.protected", repo.protected), ("tests.paths", tests.paths)):
        for p in paths:
            if not p or p.startswith(("/", "./")) or ".." in p.split("/") or "\\" in p:
                raise ConfigError(f"{key}: {p!r} must be a path from the repository root, like \"src/\"")
    if not tests.image:
        raise ConfigError("tests.image is missing: a Docker image that can run your tests without a network")
    _choice("tests.runner", tests.runner, ("pytest", "node", "custom"))
    if tests.runner == "custom" and not (tests.suite and "{test}" in tests.one and tests.passed and tests.failed):
        raise ConfigError("tests.runner = \"custom\" needs suite, one (with {test}), passed and failed")
    _choice("agent.preset", agent.preset, (*PRESETS, "custom"))
    named = agent.model                                    # yours: then your code goes to that model and to no other
    if agent.login:
        if agent.preset != "codex" or agent.command or agent.env:
            raise ConfigError("agent.login works with the codex preset and its own command")
        agent.env, agent.hosts = [login.NAME], agent.hosts or list(login.HOSTS)
    if agent.preset in PRESETS:
        base = PRESETS[agent.preset]
        for f in ("model", "command", "install", "env", "hosts"):
            if not getattr(agent, f):
                setattr(agent, f, getattr(base, f))
    elif not agent.command:
        raise ConfigError("agent.preset = \"custom\" needs agent.command")
    if agent.login:
        agent.command = login.INSTALL + agent.command
    if review.model and (review.command or MODEL not in agent.command):
        raise ConfigError("review.model works with a preset's own command; otherwise name the model in review.command")
    review.command = review.command or _with_model(agent.command, review.model or named or REVIEW_MODELS.get(agent.preset, ""))
    agent.command = _with_model(agent.command, agent.model)
    if review.when == "always" and made["limits"].agent_runs_per_day < 2:
        raise ConfigError("limits.agent_runs_per_day must be at least 2: one run for the fix and one for its review")
    for h in agent.hosts:
        if not re.fullmatch(r"[a-z0-9.-]+", h):
            raise ConfigError(f"agent.hosts: {h!r} must be a plain host name")
    _choice("review.when", review.when, ("always", "never"))
    _choice("ship.mode", made["ship"].mode, ("pr", "auto"))
    if made["ship"].mode == "auto" and review.when == "never":
        raise ConfigError("ship.mode = \"auto\" needs a review: set review.when to \"always\"")
    if not sources:
        raise ConfigError("no [[sources]]: add at least one log to read")
    names = set()
    for s in sources:
        _choice("sources.type", s.type, ("file", "journal", "docker"))
        need = {"file": "path", "journal": "unit", "docker": "container"}[s.type]
        if not getattr(s, need):
            raise ConfigError(f"a {s.type} source needs {need}")
        if getattr(s, need).startswith("-"):
            raise ConfigError(f"sources.{need} may not start with a dash")
        s.name = s.name or Path(getattr(s, need)).stem
        if s.name in names:
            raise ConfigError(f"two sources are named {s.name!r}")
        names.add(s.name)
    for where, pats in [("tests.passed", [tests.passed]), ("tests.failed", [tests.failed]),
                        *((f"sources {s.name}", s.errors + s.ignore) for s in sources)]:
        for p in pats:
            try:
                re.compile(p)
            except re.error as e:
                raise ConfigError(f"{where}: {p!r} is not a valid regular expression ({e})") from None
    return Config(home=home, sources=sources, **made)


def load(path: str | Path) -> Config:
    path = Path(path).expanduser().resolve()
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"no settings file at {path} (create one with: nightwatchman init)") from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise ConfigError(f"{path} is not valid TOML: {e}") from None
    return parse(raw, path.parent)
