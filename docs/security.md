# Security model

A coding agent that reads production logs has two problems. Strangers write part of what it reads, since an error message
often quotes a request. And it is a program with a shell. So nothing here relies on the agent behaving well.

## What is enforced

| Rule | Why |
|---|---|
| No folder of the host is mounted into a container; files go in and out as a stream | what is not there cannot be changed |
| The checks, the database, the settings and the git credentials stay in the process outside | the judged must not hold the pen |
| The agent's commit is read as data, checked by git, and rebuilt as one commit with our own author and a cleaned one-line title | hooks, settings and hidden history stay behind |
| Tests run without a network | a test cannot call out or depend on the outside |
| The agent reaches only the hosts you list, through a proxy in a separate container, and not the machine it runs on | it cannot send your code elsewhere directly, or knock on your other services |
| Containers run as an unprivileged user, without capabilities, with limits on memory, processes and time | a runaway job ends |
| A fix can change only listed folders, never test settings, dependencies, CI or agent instructions | those decide what "passes" means |
| Log text is stripped of terminal codes, common key shapes are masked, and it is fenced in the prompt | helps; not relied on |
| Log text and agent text appear in a pull request only as code, without keys; the title has no mentions, issue numbers, links or marks that skip CI | it was written by strangers, or by a model that read them |

## What it does not protect against

- **A hole in Docker or the kernel.** A container is a weaker wall than another machine. For code or logs you consider hostile,
  run Nightwatchman on a virtual machine of its own, which needs only read access to the log and permission to push a branch.
- **The model's provider sees your code** and the masked log lines.
- **The agent can read its own API key**, or with `login = true` a token that acts as you for some days, and everything in your repository's history. It can send both to the listed hosts. Use a key
  with a spending limit, and do not keep secrets in the repository.
- **A test that lies.** The agent writes the new test, so it could write one that prints what the checks want to see. Red and green are
  a check of quality, not a wall. The same goes for the program itself and for a
  new test file: either could behave differently when it notices a test, or meddle with another one. The reviewer reads the test, and so should you before you merge.
- **Two agents that make the same mistake.** The reviewer is a model too.
- **A key in an unusual shape.** Masking and the diff scan match patterns. With gitleaks installed the diff is scanned with its rules as well.
- **A full disk.** Memory, processes, time and the size of one file are limited, the total written is not. The container and what it wrote
  are removed after the run.
- **In auto mode, your deploy command runs code an agent wrote**, with the rights you gave it. That is the point of auto mode, and
  the reason it is off.

The user that runs Nightwatchman can use Docker, which on Linux amounts to root on that machine. Give it a user of its own.

## Reporting a problem

Please use GitHub's private reporting (Security > Report a vulnerability) rather than a public issue.
