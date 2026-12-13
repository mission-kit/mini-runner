# AGENTS.md: installing Mini Runner with a coding agent

You are a coding agent helping an operator put CI runners on hardware they own. Follow this file in order.
Lines marked **OPERATOR** are done by the human, never by you: ask, wait, then verify what you can.

## Rules

- Never ask for a token, password or registration token in chat, and never write one into a file in this
  repository, a shell history or a log. The operator types secrets on the host, at the prompt that asks.
- Never change a repository setting, register a runner or change a CI file without the operator's yes for
  that step. Print the command or the screen path and let the operator act, unless they tell you to run it.
- Run `scripts/check-repo.sh` before any runner is registered for a repository, and stop on `UNSAFE` or
  `UNVERIFIED`. Do not work around a refusal of the control scripts.
- Everything in `README.md` marked "to be confirmed" is unproven: say so when you reach it.
- One step at a time. After each step, say what you ran, what you saw and what comes next.

## 0. Ask first

Ask the operator, and write the answers down for the later steps:

1. Which host: Android phone (no root), Linux computer, or VPS? How do you reach it (USB, ssh)?
2. Which forge and which repositories or projects will use this runner?
3. Which jobs should go to it? Start with lint, docs and small test suites.

## 1. Check every repository

For each repository, on a computer where `gh` (GitHub) or `glab` (GitLab) is logged in with admin or
Maintainer read access:

```sh
sh scripts/check-repo.sh OWNER/REPO
GITLAB_HOST=gitlab.example.com sh scripts/check-repo.sh gitlab:GROUP/PROJECT
```

- `ok ...: private`: continue.
- `ok ...: public, every fork pull request needs approval`: continue.
- `UNSAFE`: the output carries the fix. **OPERATOR** changes the setting (or tells you to run the printed
  command), then you run the check again. Explain why: on a public repository a fork can otherwise run its
  own commands on the operator's hardware.
- `UNVERIFIED`: the check could not read the repository. Fix the login or the access, do not continue.
- GitLab note about an instance runner: tell the operator that such a runner serves every project on that
  server, and ask whether only trusted people can create projects there. If not, use a project or group
  runner.

Details and the reasoning: `docs/public-repos.md`.

## 2. Prepare the host

- **Android phone:** follow `README.md`, Quick start, steps 1 to 6 (Termux from one source, battery and
  background settings, proot-distro Ubuntu, the runner binaries with checksum verification). **OPERATOR**
  does every tap on the device; you may run `adb` or `ssh` commands once the operator has connected it.
- **Linux computer, VPS or macOS computer:** follow `docs/hosts.md`. Use a dedicated unprivileged user for the runner.

## 3. Register the runners

**OPERATOR** creates the runner in the forge and types the registration token at the prompt on the host.
You give the exact command and the answers that are not secret:

- GitHub: `./config.sh --url https://github.com/OWNER/REPO --no-default-labels --labels LABEL`, one runner
  directory per repository.
- GitLab: `gitlab-runner register --url https://GITLAB_HOST --executor shell`, tag `LABEL`, untagged jobs
  off, `concurrent = 1` in `config.toml`. Prefer a project or group runner over an instance runner.

On the phone the label is `android-arm64`. On other hosts pick a label that names the host.

## 4. Wire the control scripts (Android)

Copy `scripts/mini-runner.env.example` to `~/mini-runner/mini-runner.env` on the phone and set
`GH_RUNNER_IDS`, `GH_RUNNER_REPOS` (`id=owner/repo` pairs), `GITLAB_RUNNER_PROJECTS` and `GITLAB_HOST`.
With the repositories named there, `scripts/gh-runners-ctl.sh start` and `scripts/runner-ctl.sh start`
check each one and refuse an unsafe repository. Install the boot script as the README describes.

That check runs on the phone and needs its own read-only token there (README, "Device token for the start
check"). Never run `gh auth login` or `glab auth login` on the phone, and never suggest it: a default
`gh auth login` stores a token with the `repo` scope, write access to every repository of the account, and
a `glab` login acts as the whole account. Name the token to create instead:

- GitHub: fine-grained personal access token, only the repositories in `GH_RUNNER_REPOS` (one owner per
  token), Administration read-only.
- GitLab: project access token, Maintainer role, scope `read_api` (a personal access token with `read_api`
  only when it must cover several projects, or on GitLab.com Free).

**OPERATOR** creates the token and types it into `~/.config/mini-runner/check-repo` on the phone, mode 600,
from the template in the README; you never see it. You set
`MINIRUNNER_CHECK_REPO="$HOME/.config/mini-runner/check-repo"` in `mini-runner.env`, then run
`sh ~/.config/mini-runner/check-repo OWNER/REPO` on the phone and expect `ok`.

## 5. Route jobs

**OPERATOR** approves the CI change, since it changes CI for everyone on the repository. Propose a diff:

- GitHub private repository: `runs-on: [self-hosted, LABEL]` on the chosen jobs, or, so the operator can
  move a job back without a commit, `runs-on: ${{ fromJSON(vars.CI_RUNNER || '"ubuntu-latest"') }}` with
  the repository variable `CI_RUNNER` set to `["self-hosted","LABEL"]` (`docs/leaving-hosted.md`).
- GitHub public repository: keep fork pull requests on GitHub-hosted runners (they are free there):
  `runs-on: ${{ github.event.pull_request.head.repo.fork && 'ubuntu-latest' || fromJSON('["self-hosted","LABEL"]') }}`
- GitLab: `tags: [LABEL]` on the chosen jobs.

Leave container jobs and suites with tight timeouts on hosted runners when the host is a phone.

## 6. The board

On the host (or any computer): create `~/.config/mini-runner/config.json` from `board/config.example.json`
with mode 600. **OPERATOR** creates the read-only tokens and pastes them into that file on the host; you
never see them. Start it (`board/board-ctl.sh start` on the phone, `python3 board/server.py` elsewhere) and
open `http://127.0.0.1:8378/`. Every key: `docs/config.md`.

## 7. Verify and hand over

1. Run one small job routed to the new runner and show the operator the result on the board.
2. Run `scripts/check-repo.sh` once more for every repository.
3. Tell the operator what is not done: the 24 h soak on a phone (README, step 12), and that a public runner
   has no per-job clean environment yet.

With Mission Kit installed, the same procedure is a plan with gates: `plan-template.md`.
