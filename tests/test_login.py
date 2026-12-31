"""The Codex sign-in: what goes into the sandbox, and what must stay here."""
import base64
import json
import os
import time

import pytest

from nightwatchman import cli, config, login

RAW = {"repo": {"url": "x", "editable": ["src/"]}, "tests": {"image": "i"}, "sources": [{"path": "a.log"}]}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    for name in ("CODEX_API_KEY", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(login.NAME, "")                     # so that what prepare() sets is gone after the test

    def sign_in(hours=100.0, **more):
        body = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + hours * 3600}).encode()).decode().rstrip("=")
        tokens = {"access_token": f"head.{body}.sig", "id_token": "id-token-1", "account_id": "account-1", "refresh_token": "REFRESH-ME"}
        (tmp_path / "auth.json").write_text(json.dumps({"tokens": tokens | more}), encoding="utf-8")
        return tokens["access_token"]
    return sign_in


def agent(tmp_path, **more):
    return config.parse(RAW | {"agent": {"preset": "codex", "login": True} | more}, tmp_path)


def test_the_refresh_token_never_leaves_this_computer(home, tmp_path):
    token = home()
    assert agent(tmp_path).agent.missing() == ""
    sent = os.environ[login.NAME]
    assert token in sent and "REFRESH-ME" not in sent
    assert json.loads(sent)["tokens"]["refresh_token"] == ""


def test_with_a_sign_in_only_the_plans_address_is_open_and_no_key_is_passed(home, tmp_path):
    cfg = agent(tmp_path, model="m")
    assert (cfg.agent.hosts, cfg.agent.env) == (["chatgpt.com"], ["CODEX_LOGIN"])
    for command in (cfg.agent.command, cfg.review.command):
        assert command.startswith("mkdir -p ~/.codex && printenv CODEX_LOGIN > ~/.codex/auth.json && codex exec ")
        assert "--model m" in command
    assert config.PRESETS["codex"].env == ["CODEX_API_KEY"]


def test_each_token_is_masked_even_before_a_run(home, tmp_path):
    token = home()
    assert {token, "id-token-1", "account-1"} <= set(agent(tmp_path).agent.keys())


@pytest.mark.parametrize("break_it, says", [
    (lambda sign_in, folder: None, "codex login"),
    (lambda sign_in, folder: (folder / "auth.json").write_text("{"), "codex login"),
    (lambda sign_in, folder: (folder / "auth.json").write_text('{"tokens": null, "OPENAI_API_KEY": "k"}'), "codex login"),
    (lambda sign_in, folder: sign_in(access_token="not-a-token"), "codex login"),
    (lambda sign_in, folder: sign_in(account_id=None), "codex login"),
    (lambda sign_in, folder: sign_in(hours=0.5), "has run out")])
def test_a_sign_in_that_cannot_work_is_said_before_anything_runs(home, tmp_path, break_it, says):
    break_it(home, tmp_path)
    assert says in agent(tmp_path).agent.missing()


def test_a_token_that_was_sent_stays_masked_when_codex_renews_or_it_runs_out(home, tmp_path):
    sent, a = home(), agent(tmp_path).agent
    a.missing()
    late = home(hours=0.5, id_token="id-token-2")
    assert {sent, late, "id-token-1", "id-token-2", "account-1"} <= set(a.keys())
    (tmp_path / "auth.json").unlink()
    assert {sent, "account-1"} <= set(a.keys())


def test_a_reviewer_command_of_your_own_gets_the_sign_in_too(tmp_path):
    raw = RAW | {"agent": {"preset": "codex", "login": True}, "review": {"command": "codex exec -m other -"}}
    assert config.parse(raw, tmp_path).review.command == login.INSTALL + "codex exec -m other -"


@pytest.mark.parametrize("more", [{"preset": "claude"}, {"env": ["MY_KEY"]}, {"command": "mine"}])
def test_a_sign_in_is_for_the_codex_preset_only(tmp_path, more):
    with pytest.raises(config.ConfigError, match="agent.login"):
        agent(tmp_path, **more)


def test_the_chooser_names_what_is_ready_here(home, capsys, monkeypatch):
    assert cli.main(["agents"]) == 0
    assert capsys.readouterr().out.count("Ready on this computer: opencode (free)\n") == 1
    home()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k" * 20)
    cli.main(["agents"])
    ready = capsys.readouterr().out.split("Ready on this computer: ")[1].split("\n")[0]
    assert ready == "claude (key found), opencode (free), codex (sign-in found, with agent.login or `demo --agent codex --login`)"


def test_a_demo_without_a_key_shows_the_choices_and_starts_nothing(home, tmp_path, capsys):
    folder = tmp_path / "demo"
    assert cli.main(["demo", "--folder", str(folder)]) == 1
    out = capsys.readouterr().out
    assert "no key: set ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN" in out and "With a ChatGPT plan" in out
    assert cli.main(["demo", "--login", "--folder", str(folder)]) == 1
    assert not folder.exists()
