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


class NoLogin(Exception):
    pass


def tokens() -> dict:
    path = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "auth.json"
    try:
        found = json.loads(path.read_text(encoding="utf-8"))["tokens"]
        out = {k: found[k] for k in ("access_token", "id_token", "account_id")}
        part = out["access_token"].split(".")[1]
        until = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["exp"]
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
        raise NoLogin("no Codex sign-in with a ChatGPT plan found on this computer: run `codex login`") from None
    if until < time.time() + LEFT_S:
        raise NoLogin("the Codex sign-in on this computer has run out: use Codex once here and it renews itself")
    return out


def prepare() -> None:
    """Put today's sign-in where the sandbox picks it up. Called before every run, because Codex renews it now and then."""
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    os.environ[NAME] = json.dumps({"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "last_refresh": now,
                                   "tokens": tokens() | {"refresh_token": ""}})
