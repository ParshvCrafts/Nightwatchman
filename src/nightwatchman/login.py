"""Use the Codex sign-in on this computer (a ChatGPT plan) instead of an API key.

Only the short-lived access token goes into the sandbox. The refresh token stays here: Codex swaps it for a new one each time
it is used, so a copy that renews itself would sign you out, and a leaked one would work for much longer.
"""
from __future__ import annotations

import base64
import json
import os
import time
from pathlib import Path

NAME = "CODEX_LOGIN"                     # the variable that carries it into the container
INSTALL = f"mkdir -p ~/.codex && printenv {NAME} > ~/.codex/auth.json && "
HOSTS = ["chatgpt.com"]                  # and not the address that renews tokens
LEFT_S = 3600                            # a run may take most of an hour
NONE = "no Codex sign-in with a ChatGPT plan found on this computer: run `codex login`"


class NoLogin(Exception):
    pass


def read() -> dict:
    path = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "auth.json"
    try:
        found = json.loads(path.read_text(encoding="utf-8"))["tokens"]
        out = {k: found[k] for k in ("access_token", "id_token", "account_id")}
        if all(isinstance(v, str) for v in out.values()):
            return out
    except (OSError, ValueError, KeyError, TypeError):
        pass
    raise NoLogin(NONE)


def masks() -> list[str]:
    """What may never be shown: today's sign-in and the one a run was given, which can be older. Expired or not."""
    out = []
    try:
        out += read().values()
    except NoLogin:
        pass
    if sent := os.environ.get(NAME):
        out += [sent, *json.loads(sent)["tokens"].values()]
    return out


def prepare() -> None:
    """Put today's sign-in where the sandbox picks it up. Called before every run, because Codex renews it now and then."""
    found = read()
    try:
        part = found["access_token"].split(".")[1]
        left = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["exp"] - time.time()
    except (ValueError, KeyError, TypeError, IndexError):
        raise NoLogin(NONE) from None
    if left < LEFT_S:
        raise NoLogin("the Codex sign-in on this computer has run out, or will within the hour: run `codex login` again")
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    os.environ[NAME] = json.dumps({"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "last_refresh": now,
                                   "tokens": found | {"refresh_token": ""}})
