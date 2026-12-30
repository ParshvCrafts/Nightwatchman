"""The wall. Everything a model wrote, and the model itself, runs in here; everything that decides stays outside.

Each run is one throwaway container. No folder of yours is shared with it: the work goes in as a copy, and the only
things that come back are the files in /work/out, read as bytes from a stream. So there is no path from inside to the
incident database, the settings, the trusted clone or your git credentials. They are not hidden; they are not there.

Tests get no network at all. An agent gets an internal network whose only other member is a proxy that opens
connections to the hosts you listed.
"""
from __future__ import annotations

import io
import os
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

UID = 10001                              # not root, and nobody on your machine
OUT_LIMIT = 100_000_000                  # bytes read back per file
OUT_SECONDS = 120
QUIET_SECONDS = 120                      # silence that makes a hopeless last line final
LOG_LIMIT = 400_000                      # bytes of output kept (the end of it)
PROXY_IMAGE = "python:3.12-alpine"
LABEL = "nightwatchman"


class SandboxError(Exception):
    """Docker itself failed. Never the fault of the code being tested."""


class TooBig(Exception):
    """What came out is larger than allowed. The work of the code inside, so its fault."""


@dataclass
class Result:
    code: int
    output: str
    files: dict[str, bytes] = field(default_factory=dict)
    timed_out: bool = False


def docker(*args: str, input: bytes | None = None, timeout: int = 300, check: bool = True, env=None) -> bytes:
    try:
        p = subprocess.run(["docker", *args], input=input, capture_output=True, timeout=timeout, env=env)
    except FileNotFoundError:
        raise SandboxError("docker is not installed or not on PATH") from None
    except subprocess.TimeoutExpired:
        raise SandboxError(f"docker {args[0]} did not finish in {timeout} s") from None
    if check and p.returncode != 0:
        raise SandboxError(f"docker {args[0]} failed: {p.stderr.decode('utf-8', 'replace').strip()[-300:]}")
    return p.stdout


class Bundle:
    """The files that go into a container, as a tar stream owned by the sandbox user."""

    def __init__(self):
        self.tmp = tempfile.TemporaryFile()
        self.tar = tarfile.open(fileobj=self.tmp, mode="w")
        for d in ("work", "work/out", "work/home", "work/repo"):
            self._dir(d)

    def _dir(self, name: str) -> None:
        info = tarfile.TarInfo(name)
        info.type, info.mode, info.uid, info.gid = tarfile.DIRTYPE, 0o755, UID, UID
        self.tar.addfile(info)

    def add(self, name: str, data: bytes) -> Bundle:
        info = tarfile.TarInfo(f"work/{name}")
        info.size, info.mode, info.uid, info.gid = len(data), 0o644, UID, UID
        self.tar.addfile(info, io.BytesIO(data))
        return self

    def add_tree(self, archive: bytes, replace: dict[str, bytes | None] | None = None) -> Bundle:
        """A `git archive` under work/repo, with `replace` files put over it (None leaves a file out)."""
        with tarfile.open(fileobj=io.BytesIO(archive)) as src:
            for m in src:
                if m.name in (replace or {}):
                    continue
                data = src.extractfile(m) if m.isreg() else None
                m.name, m.uid, m.gid, m.uname, m.gname = f"work/repo/{m.name}", UID, UID, "", ""
                m.pax_headers = {}
                self.tar.addfile(m, data)
        made = set()
        for name, data in (replace or {}).items():
            if data is None:
                continue
            for parent in reversed([str(p) for p in Path(name).parents if str(p) != "."]):
                if parent not in made:
                    made.add(parent)
                    self._dir(f"work/repo/{Path(parent).as_posix()}")
            self.add(f"repo/{name}", data)
        return self

    def send(self, container: str) -> None:
        self.tar.close()
        self.tmp.seek(0)
        p = subprocess.run(["docker", "cp", "-", f"{container}:/"], stdin=self.tmp, capture_output=True, timeout=600)
        self.tmp.close()
        if p.returncode != 0:
            raise SandboxError(f"docker cp failed: {p.stderr.decode('utf-8', 'replace').strip()[-300:]}")


def run(image: str, argv: list[str], files: Bundle, *, timeout: int, hosts: list[str] | None = None,
        secrets: list[str] | None = None, cwd: str = "/work/repo", collect: tuple[str, ...] = (), owner: str = "",
        hopeless: Callable[[str], bool] | None = None) -> Result:
    """Run argv in a fresh container. `hosts` opens the proxy to those hosts; `secrets` are names of environment
    variables passed through (by name, so their values never appear on a command line); `owner` marks the container
    so that sweep() finds it if this process dies; `collect` names the files to bring back from /work/out; `hopeless` looks
    at the end of the output once it has gone quiet, and True stops the run early, as if its time were up."""
    name = f"nightwatchman-{uuid.uuid4().hex[:12]}"
    created = []                                            # what to clean up, newest last
    try:
        network, extra = "none", []
        if hosts:
            network = f"{name}-net"
            _open_proxy(name, network, hosts, created, f"{LABEL}={owner}")
            extra = [f"--env={k}=http://{name}-proxy:3128" for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")]
        extra += [f"--env={s}" for s in secrets or [] if os.environ.get(s)]
        created.append(("rm", "-f", "-v", name))
        docker("create", "--name", name, "--label", f"{LABEL}={owner}", "--network", network, "--user", f"{UID}:{UID}",
               "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "512", "--memory", "3g",
               "--memory-swap", "3g", "--cpus", str(min(2, os.cpu_count() or 1)), "--ulimit", "core=0", "--ulimit", "fsize=500000000", "--init",
               "--log-driver", "none", "--workdir", cwd, "--env", "HOME=/work/home", "--env", "LANG=C.UTF-8",
               "--env", "PYTHONDONTWRITEBYTECODE=1", *extra, "--entrypoint", argv[0], image, *argv[1:])
        files.send(name)
        code, output, timed_out = _start(name, timeout, hopeless)
        return Result(code, output, {f: data for f in collect if (data := _read_out(name, f)) is not None}, timed_out)
    finally:
        for args in reversed(created):
            docker(*args, check=False)


def _open_proxy(name: str, network: str, hosts: list[str], created: list, label: str) -> None:
    created.append(("network", "rm", network))
    # "internal" alone still gives the host an address in this network, and with it a way to every service on the host.
    docker("network", "create", "--internal", "-o", "com.docker.network.bridge.inhibit_ipv4=true", "--label", label, network)
    created.append(("rm", "-f", "-v", f"{name}-proxy"))
    docker("create", "--name", f"{name}-proxy", "--label", label, "--network", "bridge", "--cap-drop", "ALL",
           "--security-opt", "no-new-privileges", "--memory", "256m", "--pids-limit", "64", "--user", f"{UID}:{UID}",
           PROXY_IMAGE, "python", "/proxy.py", *hosts, timeout=600)
    buf = io.BytesIO()
    code = Path(__file__).with_name("proxy.py").read_bytes()
    with tarfile.open(fileobj=buf, mode="w") as t:
        info = tarfile.TarInfo("proxy.py")
        info.size, info.mode = len(code), 0o644
        t.addfile(info, io.BytesIO(code))
    docker("cp", "-", f"{name}-proxy:/", input=buf.getvalue())
    docker("network", "connect", network, f"{name}-proxy")
    docker("start", f"{name}-proxy")
    for _ in range(50):
        if b"ready" in docker("logs", f"{name}-proxy"):
            return
        time.sleep(0.2)
    raise SandboxError("the network proxy did not start")


def _start(name: str, timeout: int, hopeless: Callable[[str], bool] | None = None) -> tuple[int, str, bool]:
    p = subprocess.Popen(["docker", "start", "--attach", name], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT)
    chunks: deque[bytes] = deque()
    size, last = 0, time.monotonic()

    def pump():                                             # keep the tail: endless output must not fill the memory
        nonlocal size, last
        while data := p.stdout.read1(65536):
            last = time.monotonic()
            chunks.append(data)
            size += len(data)
            while size - len(chunks[0]) > LOG_LIMIT:
                size -= len(chunks.popleft())

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    timed_out, end = False, time.monotonic() + timeout
    while not timed_out:
        try:
            p.wait(max(0.1, min(5, end - time.monotonic())))
            break
        except subprocess.TimeoutExpired:
            now = time.monotonic()
            quiet = hopeless and now - last > QUIET_SECONDS
            timed_out = now >= end or bool(quiet and hopeless(b"".join(list(chunks)[-3:]).decode("utf-8", "replace")))
    if timed_out:
        docker("kill", name, check=False)
        p.wait(60)
    reader.join(30)
    state = docker("inspect", "--format", "{{.State.ExitCode}} {{.State.OOMKilled}} {{.State.Error}}", name).decode().split(" ", 2)
    if state[2].strip():
        raise SandboxError(f"the container could not start: {state[2].strip()[:300]}")
    output = b"".join(chunks).decode("utf-8", "replace")
    if state[1] == "true":
        output += "\n[the container ran out of memory]"
    return int(state[0]), output, timed_out


def _read_out(name: str, file: str) -> bytes | None:
    """One regular file from /work/out, or None. Links are not followed, and a folder of that name is not read."""
    p = subprocess.Popen(["docker", "cp", f"{name}:/work/out/{file}", "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    deadline = threading.Timer(OUT_SECONDS, p.kill)         # the agent decides what lies there, so it may be made to stall
    deadline.start()
    try:
        with tarfile.open(fileobj=p.stdout, mode="r|") as tar:
            m = tar.next()
            if m is None or not m.isreg():
                return None
            if m.size > OUT_LIMIT:
                raise TooBig(f"{file} is larger than allowed")
            return tar.extractfile(m).read()
    except tarfile.TarError:
        return None                                         # no such file
    finally:
        deadline.cancel()
        p.kill()
        p.stdout.close()
        p.wait(30)


def image_id(image: str) -> str:
    """Changes when the image is built again. Empty when it cannot be looked up."""
    return docker("image", "inspect", "--format", "{{.Id}}", image, check=False).decode().strip()


def sweep(owner: str) -> None:
    """Remove what a killed run of the same watchman left behind."""
    for kind, ls in (("rm", ("ps", "-aq")), ("network", ("network", "ls", "-q"))):
        ids = docker(*ls, "--filter", f"label={LABEL}={owner}", check=False).decode().split()
        if ids:
            docker(*(("rm", "-f", "-v") if kind == "rm" else ("network", "rm")), *ids, check=False)
