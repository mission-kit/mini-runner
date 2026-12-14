# Board configuration

The board reads one JSON file, by default `~/.config/mini-runner/config.json`. It lives outside any repo,
holds **read-only** tokens only, and must be `chmod 600`:

```sh
mkdir -p ~/.config/mini-runner
cp board/config.example.json ~/.config/mini-runner/config.json
chmod 600 ~/.config/mini-runner/config.json
```

Without the file, the board shows sample data and says so in the footer ("Sample data: config.json not
found"). The file is read again on every poll, so edits apply without a restart. Keys not listed here are
ignored.

## Keys

| Key | Type | Default | Required | Meaning |
|---|---|---|---|---|
| `gitlab` | array of objects | `[]` | no | GitLab instances to poll. A failing instance is one error line; a broken entry is skipped with one error line (`config: gitlab[N] ...`) and the rest of the board still shows. |
| `gitlab[].url` | string | none | **yes** | Base URL, e.g. `https://gitlab.example.com`. `/api/v4` is appended. Must be `https://`: the token goes with every request. Plain `http://` is accepted only for `127.0.0.1`, `localhost` or `[::1]`; any other entry is skipped with a `config: gitlab[N]` error line. |
| `gitlab[].token` | string (secret) | none | **yes** | Personal or project access token with scope `read_api`. Prefer a non-admin user (see Runners below). |
| `gitlab[].name` | string | `"gitlab"` | no | Label shown on the board and in error lines. Part of each pipeline's key, so keep it stable. |
| `gitlab[].projects` | array of `"group/project"` | none | no | Explicit project list; skips discovery. |
| `gitlab[].all` | boolean | `false` | no | `true`: every project the token can see, paginated (up to 50 pages of 100). With an admin token that is the whole instance, at 2-3 requests per project per poll. |
| `gitlab[].limit` | integer | `8` | no | Without `projects` or `all`: the N most recently active projects the token's user is a member of. |
| `github` | object | absent | no | When present, GitHub repos are polled through the API. When absent, the board falls back to `gh_runner_logs`. |
| `github.token` | string (secret) | none | no | Fine-grained token, read-only. Without it only public repos work, at 60 requests per hour. Rate limit: each repo in `github.repos` costs about 3 to 5 requests per poll (3 when idle), so 360 to 600 an hour at the default 30 s `MINIRUNNER_POLL`. Without a token (60 an hour) one repo runs out within about 10 minutes; with one (5,000 an hour, shared by everything that uses the same account) budget for about 8 repos, 13 at most, or raise `MINIRUNNER_POLL`. |
| `github.repos` | array of `"owner/repo"` | `[]` | yes, when `github` is set | Repos to poll. A broken repo is one error line. |
| `gh_runner_logs` | object `{"owner/repo": "path"}` | `{}` | no | The log of each local actions-runner, no token needed. `~` is expanded. Always read for the 24 h history of jobs this device ran (exact start and end). When `github` is absent, the last job of each also shows as a card. Example: `{"acme/web-app": "~/mini-runner/run/gh-web-app.log"}`. |
| `runner_name` | string | `"phone-runner"` | no | Name of this device's runner: shown next to the local runner metrics and used as the runner of jobs read from `gh_runner_logs`. |
| `runner_metrics` | string (URL) | absent (off) | no | The gitlab-runner Prometheus endpoint, e.g. `http://127.0.0.1:9252/metrics`. When set, the Runners column shows a line for this device: jobs running, idle, or "runner metrics unreachable". Needs `listen_address = "127.0.0.1:9252"` in the runner's `config.toml`. Also feeds the 24 h history of jobs this device ran, as busy spans accurate to the poll interval (`MINIRUNNER_POLL`). When absent, nothing is polled and nothing is shown. |

## Token permissions

- **GitLab:** scope `read_api`. The board never writes to a forge.
- **GitHub:** a fine-grained token limited to the repos you list, with read-only **Actions** (runs and jobs)
  and, optionally, read-only **Administration** (the self-hosted runner list; without it the board skips the
  list on 401/403 and shows runners only when they appear in job data). The board does not read
  deployments, so no Deployments permission is needed.

## Runners column and admin tokens

GitLab lists every runner of an instance only to admins (`GET /runners/all`). With a non-admin token the
board falls back to `GET /runners`: the project and group runners the token's user can see. Which role that
needs on each project (Maintainer is the usual requirement) is **to be confirmed** against your GitLab
version; if the fallback also answers 403, the column shows GitLab runners only while they run jobs, and a
dead GitLab runner never turns red (watch the stalled-queue alert instead).

## Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `MINIRUNNER_CONFIG` | `~/.config/mini-runner/config.json` | Path of the config file. |
| `MINIRUNNER_PORT` | `8378` | Port of the board on `127.0.0.1`. The bind address is fixed to loopback on purpose. |
| `MINIRUNNER_POLL` | `30` | Seconds between forge polls. The page itself refreshes every 10 s. |
| `MINIRUNNER_STATE` | `~/.local/state/mini-runner/board-state.json` | Failures already alarmed, 24 h of device samples (battery, temperature, CPU, memory) and 24 h of the jobs this device ran. |
| `MINIRUNNER_LOG` | `~/.local/state/mini-runner/board.log` (`board-ctl.sh` sets `$MINIRUNNER_RUN/board.log`) | The server's log: source errors when they change, tracebacks. Rotates at 256 KB, one backup. |
| `MINIRUNNER_LOGO` | `assets/logo.svg` in this repo | The image at the top left of the board (see the README, Trademark). |
| `MINIRUNNER_HOME` | `~/mini-runner` | Where the scripts expect this repo and `mini-runner.env` (control scripts and boot script). |
| `MINIRUNNER_RUN` | `$MINIRUNNER_HOME/run` | Pidfiles, locks and logs of the control scripts. |
| `MINIRUNNER_PYTHON` | `python3` | Interpreter `board-ctl.sh` starts the server with. |

The control scripts also read `PROOT_DISTRO`, `GITLAB_RUNNER_BIN`, `GITLAB_RUNNER_CONFIG`,
`GITLAB_RUNNER_WORKDIR`, `GH_RUNNER_ROOT`, `GH_RUNNER_IDS`, `BOOT_NET_WAIT` and `OVERLAY_IP_PREFIX` from
`$MINIRUNNER_HOME/mini-runner.env`; see `scripts/mini-runner.env.example`.

`scripts/clean-workdirs.sh` reads `GH_RUNNER_ROOT`, `GITLAB_RUNNER_WORKDIR` and `PROOT_DISTRO` the same way,
plus `CLEAN_WORKDIRS_DAYS` (default `7`, the same as `--days`) and `MINIRUNNER_ROOTFS` (the proot-distro
rootfs on a phone, found on its own; empty on a Linux or macOS host, where the paths are the host's own).

## Fixed behaviour

| What | Value | Where |
|---|---|---|
| Protected branches (pinned red card, vibration, extra query by ref) | `main`, `staging` | `server.py` `ALARM_BRANCHES` |
| Alarm window | 36 h | `server.py` `ALARM_MAX_AGE` |
| Footer error lines | 5, then "+N more errors" | `server.py` `MAX_ERRORS` |
| History dots, median floor, "slow" factor | 20, 5 runs, 2x the median | `logic.py` |
| Device sample interval, history window | 5 min, 24 h | `store.py` |
| Jobs kept in this device's run history | 24 h, at most 200; an open job not confirmed for 5 min (or 3 polls, if longer) ends at its last confirmation | `store.py` `WINDOW`, `RUNS_CAP`, `STALE` |
| Stalled-queue alert | jobs ready for over 3 min while every online runner is idle | `index.html` |
| Temperature warning, alert | 40°, 45° | `index.html` |
