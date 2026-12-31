# Nightwatchman

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Reads your server's logs, hands a new error to a coding agent in a locked room, and opens a pull request only when the
fix has survived checks the agent cannot reach.

```text
$ nightwatchman demo --agent codex --login

Someone adds Matcha, which nobody has reviewed yet. The page is empty, and the log says:
    ZeroDivisionError: division by zero

Nightwatchman reads the log. The agent (codex) is working on it...
  ok  scope    3 files, 19 lines, all in allowed folders
  ok  tests    none deleted, skipped or switched off
  ok  secrets  none in the diff
  ok  red      the new test fails on today's code
  ok  green    the same test passes with the fix
  ok  suite    everything that passed before still passes
  ok  review   a second agent read the change and approved it

The page with that branch merged:
    Sencha: 4.5 stars
    Earl Grey: 3.0 stars
    Matcha: New
```

Coding agents are good at finding a bug like this one. They are also good at saying "fixed" when it is not. So here the
agent's word counts for nothing: it works on a copy, and a separate program decides.

## Try it

You need Python 3.11 or newer, git and a running Docker. The demo works in one temporary folder and pushes nothing anywhere.

```bash
git clone https://github.com/ParshvCrafts/Nightwatchman
cd Nightwatchman
python -m venv .venv
.venv/bin/pip install .                        # Windows: .venv\Scripts\pip install .
.venv/bin/nightwatchman demo --scripted        # a stand-in for the agent: no model, no key, under a minute
.venv/bin/nightwatchman agents                 # which real agents you can use, and which are ready on this computer
.venv/bin/nightwatchman demo --agent claude    # or codex, or opencode
```

The first run builds two Docker images, which takes a few minutes.

### Which agent?

You bring the coding agent, and a better one fixes more.

| Agent | What it needs | Good for |
|---|---|---|
| Claude Code | a Claude plan (`claude setup-token`) or an API key | real work |
| Codex | a ChatGPT plan (`codex login`, then `--login`) or an API key | real work |
| OpenCode, free model | nothing | a first look. Its limit is small and can stop a fix halfway, and its provider may keep your code |
| any other | a command that reads a task and edits a folder | your own setup |

If you already pay for one of the first two, use that one. [docs/agents.md](docs/agents.md) has the steps for each.

## How it works

```mermaid
flowchart LR
  log[Your log] --> inc[Incident]
  inc --> base{"Do the tests<br/>run on main?"}
  base -->|no| you[You]
  base -->|yes| agent
  subgraph room [Container, only the model's address reachable]
    agent[Coding agent]
  end
  agent -->|one commit| checks{"Checks,<br/>outside"}
  checks -->|refused, with the reason| agent
  checks -->|passed| review
  subgraph room2 [Another container]
    review[Second agent]
  end
  review -->|rejected| agent
  review -->|approved| pr[Pull request]
  pr --> you
```

1. **Read.** Every few minutes, and before and after an agent runs, it reads what is new in a log file, a systemd journal or a Docker container's output. The same
   error with other numbers in it is one incident, not a hundred.
2. **Fix.** The worst open incident goes to the agent with the error, the lines before it and a clone of your repository.
   The agent must write a test that shows the bug, then fix it.
3. **Check.** One commit and a short report come out. The report is a claim; the checks below run on the commit.
4. **Review.** A second agent that never saw the first one reads the change.
5. **Pull request.** You merge or close it. After a merge it keeps reading the log for a day, and tells you if the error returns.

A refused fix goes back with the reason, three attempts at most. Then the incident waits for you with everything that
was tried.

### The checks

| Check | What it refuses |
|---|---|
| scope | a change outside the folders you listed, or to test settings, dependencies, CI or agent instructions; a test outside your test folders; one that is too big |
| tests | an existing test that was deleted, skipped or edited; a fix may only add tests |
| secrets | something in the diff that looks like a key |
| red | a new test that already passes without the fix, so it shows nothing |
| green | a new test that fails with the fix |
| suite | any test that passed before and now fails. The old tests run once exactly as they are on main |
| review | what tests cannot see: a symptom hidden, a cause left in place, a change nobody asked for |

The suite also runs on your main branch *before* an agent is started. With pytest, tests that already
fail there are set aside, so no fix is blamed for them; with other runners the suite has to be green. If it cannot judge
anything, no agent is started and you hear about the setup.

### The locked room

No folder of yours is shared with a container. The work goes in as a copy, and only the files in one output folder come
back, read as bytes. The incident database, the settings, the git credentials and the clone the checks use are not
hidden from the agent. They are not in there.

Tests run with no network. The agent gets a network whose only exit is a small proxy that opens connections to the
hosts you listed, usually just the model's.

What this does not protect against is written down in [docs/security.md](docs/security.md). Read it before you point it at
something that matters.

## Use it on your own project

```bash
mkdir watchman && cd watchman     # outside the repository it will watch
nightwatchman init                # writes nightwatchman.toml
nightwatchman check               # tries the setup and says what to fix
nightwatchman run --every 5       # a pass every five minutes
```

A complete settings file:

```toml
[repo]
url = "https://github.com/you/shop.git"
editable = ["src/", "tests/"]        # the only folders a fix may change

[tests]
image = "shop-tests"                 # a Docker image with your dependencies installed
runner = "pytest"                    # or node, or custom with your own commands

[[sources]]
type = "journal"
unit = "shop.service"

[agent]
preset = "claude"                    # claude, codex, opencode, or custom for any command that reads a task
```

Your project needs a test suite that runs without a network, and an image that can run it. That is the real price of
admission: the checks are only as good as your tests. [docs/configuration.md](docs/configuration.md) has every setting, a
small Dockerfile to start from, and how to run it as a service. [docs/agents.md](docs/agents.md) covers the agents and how to
plug in another.

Other commands: `status`, `show 12` for the whole story of one incident, `retry`, `ignore`, `report "the total is wrong"`
for a bug no log shows, `pause`, and `health`, which fails when the watchman itself is stuck.

### Without you

`ship.mode = "auto"` merges, runs your deploy command, watches for the error and undoes its own commit if it comes back. It is off by default.
[docs/auto-mode.md](docs/auto-mode.md) says what to have in place first.

## Status

Version 0.1, a young project. What has been checked:

- The test suite passes on Windows 11 with Python 3.13 and in Linux containers with Python 3.11, including the sandbox
  tests against a real Docker. Twenty-four kinds of bad patch are each refused by the check that is meant to refuse them.
- From a clean clone, Codex on a ChatGPT plan found and fixed the demo's bug, and a second Codex reviewed and approved it.
  Given a bad fix that passes every other check, that reviewer refused it, three times out of three.
- OpenCode with a free model found and fixed the same bug, but its limit ran out before the review.
- Real pull requests on GitHub: opened, squash-merged, noticed, and the alarm when the error came back.
- The three kinds of log and the pytest and node runners, each against the real thing.

Not checked yet: the Claude Code preset and Codex with an API key have never run for real, there is no macOS run, and auto mode has only been
exercised against local repositories.

## Licence

[MIT](LICENSE)
