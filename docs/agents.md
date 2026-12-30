# Agents

An agent is any command that reads a task on standard input, edits the folder it is in, and writes one JSON file. It runs
inside a container made from your test image, so it can run your tests.

| Preset | Runs | Key, from the environment | May reach |
|---|---|---|---|
| `claude` | Claude Code | `ANTHROPIC_API_KEY`, or `CLAUDE_CODE_OAUTH_TOKEN` from `claude setup-token` | `api.anthropic.com` |
| `codex` | Codex CLI | `CODEX_API_KEY` | `api.openai.com` |
| `opencode` | OpenCode with a free model | none | `opencode.ai` |

The agents' own permission prompts are switched off. Nobody is there to answer them, and the container is the wall.

The key is passed by name, so it never appears in a command line or in the settings file. The agent itself can read it. Use a
key made for this, with a spending limit.

**About free models.** The provider may keep what it reads and use it for training, and there is a daily limit. That is fine for
the demo or for a repository that is public anyway. When the limit is reached, nothing is lost: the incident keeps its
place and the next try is an hour later. The limit is per model, so the reviewer uses another one
than the writer unless you name a model, and you can name both: `--model` and `--review-model` for the demo, `agent.model` and `review.model` in the
settings. `opencode models` lists the free ones.

## Change a part of a preset

Anything you set wins over the preset. A cheaper model, for example:

```toml
[agent]
preset = "claude"
model = "sonnet"
```

## Plug in another one

```toml
[agent]
preset = "custom"
install = "pip install --no-cache-dir my-agent==1.4"   # one Dockerfile RUN line, as root
command = "my-agent --yes --read-task -"               # the task arrives on standard input
env = ["MY_AGENT_KEY"]                                 # names of variables to pass in
hosts = ["api.example.com"]                            # HTTPS hosts it may reach
```

Then run `nightwatchman check`, which builds the image.

What the command finds and what it has to leave behind:

- It starts in a clone of your repository, on a branch called `fix`. Changes it leaves uncommitted are committed for it.
- For a fix it writes `/work/out/report.json`:

  ```json
  {"status": "fixed", "cause": "why it happened", "summary": "one line", "test": "tests/test_orders.py::test_empty_order"}
  ```

  The other statuses are `not_a_bug`, `needs_human` and `cannot_fix`.
- For a review it writes `/work/out/review.json`: `{"verdict": "approve", "problems": []}`.

The task text explains all of this to the model, so a general coding agent needs no extra prompt. A command that fails
without an answer counts as an outage: the incident keeps its attempts, you hear about it once a day, and it is tried again
every hour. Three failures in a row on the same incident cost it an attempt.

`src/nightwatchman/example/scripted_agent.py` is a complete agent in a few lines, without a model.
