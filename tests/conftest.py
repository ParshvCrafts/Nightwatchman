import io
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

import pytest

from nightwatchman import demo, gates, sandbox
from nightwatchman import git as g
from nightwatchman.engine import Watchman


def pytest_collection_modifyitems(items):
    if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        for item in items:
            if "docker" in item.keywords:
                item.add_marker(pytest.mark.skip(reason="Docker is not running"))


class Shop:
    """The example shop as a remote, a log, and a watchman whose settings the test may change."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.bare = demo.make_repo(folder)
        self.work = folder / "shop-work"
        self.log = folder / "shop.log"
        self.log.touch()
        self.cfg = demo.settings(folder, self.bare, "scripted", self.log)
        self.w = Watchman(self.cfg)
        self.told = []
        self.w.tell = self.told.append

    def crash(self):
        demo.serve(self.work, self.log, [*demo.TEAS, demo.MATCHA])

    def commit(self, files: dict, base: str = "main", message: str = "change") -> str:
        """A commit on top of `base`, made in a clone of its own; returns its sha, which the trusted clone knows too."""
        clone = Path(tempfile.mkdtemp(dir=self.folder))
        g.git(self.folder, "clone", "-q", str(self.bare), str(clone))
        g.git(clone, "checkout", "-q", "--detach", base if base != "main" else "origin/main")
        for name, text in files.items():
            path = clone / name
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(text if isinstance(text, bytes) else text.encode())
        g.git(clone, "add", "-A", "-f")
        g.git(clone, "commit", "-q", "-m", message)
        sha = g.git(clone, "rev-parse", "HEAD").strip()
        g.git(clone, "push", "-q", "--force", "origin", f"{sha}:refs/heads/scratch-{sha[:8]}")
        g.refresh(self.w.repo, self.cfg.repo.url, "main")
        return sha

    def push_main(self, files: dict) -> str:
        sha = self.commit(files, message="someone else's work")
        g.git(self.bare, "update-ref", "refs/heads/main", sha)
        return sha

    def main(self) -> str:
        return g.git(self.bare, "rev-parse", "main").strip()

    def read(self, path: str, ref: str = "main") -> str:
        return g.git(self.bare, "show", f"{ref}:{path}")

    def incident(self) -> dict:
        return self.w.store.all()[0]


@pytest.fixture
def shop(tmp_path, request, monkeypatch):
    if "images" not in request.fixturenames:
        monkeypatch.setattr(sandbox, "sweep", lambda owner: None)            # the logic tests must not need Docker
        monkeypatch.setattr(sandbox, "image_id", lambda image: "one")
    s = Shop(tmp_path)
    s.w.tick()                                    # the first look at a log only remembers where it ends
    yield s
    s.w.store.close()


@pytest.fixture
def local(monkeypatch):
    """Run the shop's tests in a temporary folder instead of a container: the logic tests need no Docker."""
    def run_tests(cfg, tree, argv, replace=None):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            with tarfile.open(fileobj=io.BytesIO(tree)) as t:
                t.extractall(d, filter="data")
            for name, data in (replace or {}).items():
                (Path(d) / name).unlink() if data is None else (Path(d) / name).write_bytes(data)
            p = subprocess.run([sys.executable if a == "python" else a for a in argv], cwd=d, capture_output=True, text=True)
            return sandbox.Result(p.returncode, p.stdout + p.stderr)
    monkeypatch.setattr(gates, "run_tests", run_tests)
    monkeypatch.setattr(shutil, "which", lambda name, _w=shutil.which: None if name == "gitleaks" else _w(name))


@pytest.fixture(scope="session")
def built():
    """The demo's real images, built once per worker."""
    folder = Path(tempfile.mkdtemp())
    cfg = demo.settings(folder, folder / "x.git", "scripted", folder / "x.log")
    demo.build_images(cfg)
    yield cfg.agent_image
    sandbox.docker("rmi", cfg.agent_image)


@pytest.fixture
def images(shop, built):
    sandbox.docker("tag", built, shop.cfg.agent_image)
    yield
    sandbox.docker("rmi", shop.cfg.agent_image)
