# Contributing

```bash
python -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest -n 8 -m "not docker"     # the logic, without Docker
.venv/bin/pytest -n 4 -m docker           # the sandbox and the whole path, with Docker
.venv/bin/ruff check .
```

- A bug fix comes with a test that fails without it.
- A change to `gates.py` comes with a bad patch in `tests/patches.py` that only the new check refuses.
- A change to `sandbox.py`, `proxy.py` or `agent.py` needs a test in `tests/test_sandbox.py` with the attack it stops.
- No dependencies. The program that guards your credentials should be one you can read in an evening.
- No keys or personal paths in the repository. CI scans for keys.
