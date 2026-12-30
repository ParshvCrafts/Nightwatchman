import pytest

from nightwatchman import cli, config

OK = {"repo": {"url": "x", "editable": ["src/"]}, "tests": {"image": "i"}, "sources": [{"path": "/a.log"}]}


def test_defaults_are_the_careful_ones(tmp_path):
    c = config.parse(OK, tmp_path)
    assert (c.ship.mode, c.review.when, c.agent.hosts) == ("pr", "always", ["api.anthropic.com"])
    assert c.sources[0].name == "a"


@pytest.mark.parametrize("change, says", [
    ({"repo": {"url": "x"}}, "editable"), ({"repo": {"url": "x", "editabel": ["a/"]}}, "editabel"),
    ({"repo": {"url": "x", "editable": ["../"]}}, "repository root"), ({"repo": {"url": "x", "editable": "src/"}}, "list"),
    ({"tests": {}}, "tests.image"), ({"tests": {"image": "i", "runner": "custom"}}, "custom"), ({"sources": []}, "sources"),
    ({"sources": [{"path": "a", "errors": ["("]}]}, "regular expression"), ({"sources": [{"type": "docker", "path": "a"}]}, "container"),
    ({"sources": [{"path": "a.log"}, {"path": "b/a.log"}]}, "two sources"), ({"agent": {"preset": "custom"}}, "agent.command"),
    ({"agent": {"hosts": ["https://x.com"]}}, "host name"), ({"ship": {"mode": "yolo"}}, "ship.mode"),
    ({"ship": {"mode": "auto"}, "review": {"when": "never"}}, "needs a review"), ({"limits": {"attempts": 0}}, "more than 0"),
    ({"limits": {"attempts": True}}, "int"), ({"shipping": {}}, "unknown section")])
def test_a_mistake_is_named(tmp_path, change, says):
    with pytest.raises(config.ConfigError, match=says):
        config.parse({**OK, **change}, tmp_path)


def test_the_template_is_valid_once_filled_in(tmp_path, capsys):
    path = tmp_path / "nightwatchman.toml"
    assert cli.main(["--config", str(path), "init"]) == 0
    assert cli.main(["--config", str(path), "init"]) == 1
    assert cli.main(["--config", str(path), "status"]) == 1 and "repo.url" in capsys.readouterr().err
    path.write_text(path.read_text(encoding="utf-8").replace('url = ""', 'url = "x"').replace('image = ""', 'image = "i"'), encoding="utf-8")
    assert cli.main(["--config", str(path), "status"]) == 0
    assert cli.main(["--config", str(path), "health"]) == 1       # it has never run
    assert cli.main(["--config", str(path), "report", "ERROR from a person"]) == 0
    assert cli.main(["--config", str(path), "show", "1"]) == 0 and "from a person" in capsys.readouterr().out


@pytest.mark.parametrize("preset, model, says", [
    ("claude", "", "claude -p --dangerously-skip-permissions"),
    ("claude", "sonnet", "claude -p --dangerously-skip-permissions --model sonnet"),
    ("codex", "x; rm -rf /", "codex exec --skip-git-repo-check --sandbox danger-full-access --model 'x; rm -rf /' -"),
    ("opencode", "", "opencode run --auto --print-logs --log-level ERROR --model opencode/big-pickle")])
def test_a_model_can_be_named_for_every_preset(tmp_path, preset, model, says):
    raw = {"repo": {"url": "x", "editable": ["src/"]}, "tests": {"image": "i"}, "sources": [{"path": "a.log"}],
           "agent": {"preset": preset, "model": model}}
    assert config.parse(raw, tmp_path).agent.command == says


@pytest.mark.parametrize("agent, review, says", [
    ({"preset": "claude", "model": "sonnet"}, {}, "claude -p --dangerously-skip-permissions --model sonnet"),
    ({"preset": "claude", "model": "sonnet"}, {"model": "opus"}, "claude -p --dangerously-skip-permissions --model opus"),
    ({"preset": "opencode"}, {}, "opencode run --auto --print-logs --log-level ERROR --model opencode/deepseek-v4.1-flash-free"),
    ({"preset": "claude"}, {"command": "my-reviewer"}, "my-reviewer"),
    ({"preset": "custom", "command": "a"}, {}, "a"),
    ({"preset": "custom", "command": "a"}, {"model": "x"}, None),
    ({"preset": "claude"}, {"command": "b", "model": "x"}, None)])
def test_the_reviewer_can_be_another_model(tmp_path, agent, review, says):
    raw = {**OK, "agent": agent, "review": review}
    if says is None:
        with pytest.raises(config.ConfigError, match="review.model"):
            config.parse(raw, tmp_path)
    else:
        assert config.parse(raw, tmp_path).review.command == says


def test_code_goes_only_to_the_model_you_named(tmp_path):
    raw = {**OK, "agent": {"preset": "opencode", "model": "opencode/mine"}}
    assert config.parse(raw, tmp_path).review.command.endswith("--model opencode/mine")


def test_a_limit_that_leaves_no_room_for_a_review_is_refused(tmp_path):
    with pytest.raises(config.ConfigError, match="at least 2"):
        config.parse({**OK, "limits": {"agent_runs_per_day": 1}}, tmp_path)
    config.parse({**OK, "limits": {"agent_runs_per_day": 1}, "review": {"when": "never"}}, tmp_path)
