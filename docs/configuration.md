# Configuration

One TOML file, `nightwatchman.toml`, in a folder outside the repository it watches. Its state lives next to it in `state/`.
A misspelt setting stops the start with a message that names it. Commands use the file in the current folder, the one given with
`--config`, or the one in `NIGHTWATCHMAN_CONFIG`.

## `[repo]`

| Setting | Default | |
|---|---|---|
| `url` | required | what you would give to `git clone`. The user running this needs permission to push a branch |
| `branch` | `"main"` | |
| `editable` | required | the only folders a fix may change, like `["src/", "tests/"]` |
| `protected` | `[]` | exceptions inside them, like `["src/billing/"]` |

A GitHub address needs the [GitHub CLI](https://cli.github.com), signed in, to open pull requests. For any other remote a branch
is pushed, and you are told its name.

## `[tests]`

| Setting | Default | |
|---|---|---|
| `image` | required | a Docker image, based on Debian or Ubuntu, that can run your tests without a network |
| `runner` | `"pytest"` | `pytest`, `node` (the built-in `node --test`) or `custom` |
| `paths` | `["tests/"]` | where tests live. With pytest and node, a fix may not touch a test anywhere else |
| `timeout_s` | `1200` | for one run |

The image holds dependencies, not your code; the code is copied in for each run to `/work/repo`. For a Python project this is often enough:

```dockerfile
FROM python:3.12-slim
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt pytest
```

Rebuild it when your dependencies change, and run `nightwatchman check` afterwards.

For another runner:

```toml
[tests]
image = "shop-tests"
runner = "custom"
suite = "go test ./... -v"
one = "go test ./... -v -run {test}"
passed = "^--- PASS"         # shows that at least one test passed
failed = "^--- FAIL"         # shows that a test failed, not that it could not be built
```

If `passed` captures a number, as in `(\d+) passed`, a fix after which fewer tests run is refused. Only the pytest runner
can tell which tests fail, so with the others the suite has to be green on main.

## `[[sources]]`, one block per log

| Setting | |
|---|---|
| `type` | `file` (default) with `path`, `journal` with `unit`, or `docker` with `container` |
| `name` | shown in reports; the default is the container, or the file or unit without its ending |
| `errors` | patterns that make a line an error, default `['\b(ERROR|CRITICAL|FATAL)\b']`. Python tracebacks are found too, plain or with the same prefix on every line |
| `ignore` | patterns that never count |

A file does not say when a line was written, so its lines count from the moment of the last look. Reading starts at the end of the log: errors from before the first run are history.

## `[agent]` and `[review]`

`agent.preset`, `login`, `model`, `command`, `install`, `env` and `hosts` are described in [agents.md](agents.md). `agent.timeout_s` is 2700.

`review.when` is `"always"` or `"never"`, which works for pull requests only and is noted in them.
`review.timeout_s` is 1200. The reviewer is the same agent and model as the writer, in a fresh container, unless you set
`review.model` (presets) or `review.command`. A different model catches different mistakes. Only the `opencode` preset without
a model of yours uses two by itself.

## `[limits]`

| Setting | Default | |
|---|---|---|
| `agent_runs_per_day` | `10` | fixes and reviews together, for all incidents, counted when they start. The first six a day that the provider refuses at once are not counted. At least 2 with a review |
| `attempts` | `3` | per incident, then it waits for you. Three crashes in a row count as one |
| `retry_after_min` | `30` | |
| `files`, `lines` | `15`, `800` | the largest change that is accepted |

## `[ship]`

`mode`, `deploy`, `deploy_timeout_s` (900), `watch_hours` (24) and `grace_s` (180, errors this soon after a deploy are the
restart). See [auto-mode.md](auto-mode.md). `watch_hours` and `grace_s` also count from the
moment you merge a pull request, so set `grace_s` to more than the time from your merge to your deploy.

## `[notify]`

`command` gets each message on standard input. Without it, messages are printed.

```toml
[notify]
command = "curl -fsS --data-binary @- https://ntfy.sh/your-private-topic"
```

## Run it as a service

```ini
# /etc/systemd/system/nightwatchman.service
[Unit]
After=network-online.target docker.service

[Service]
User=nightwatchman
SupplementaryGroups=docker systemd-journal
EnvironmentFile=/etc/nightwatchman.env
ExecStart=/opt/nightwatchman/.venv/bin/nightwatchman --config /var/lib/nightwatchman/nightwatchman.toml run --every 5
Restart=always

[Install]
WantedBy=multi-user.target
```

`/etc/nightwatchman.env` holds the agent's key and should be readable by root only.

Then have something on *another* machine run `nightwatchman health`, or have a cron job ping a monitor when it succeeds. A watchman
that has stopped looks exactly like a night without errors.
