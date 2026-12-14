<p align="center">
  <img src="assets/readme-banner.png" alt="Mini Runner: stop paying for GitHub minutes, run CI on Android, Linux and Mac. The status board with pipelines running and passed, three runners online and the phone's battery, CPU and temperature over 24 hours." width="100%">
</p>

# Mini Runner

**A Mission Kit recipe.** Run your CI on hardware you already own: the Android phone in your drawer, a
spare computer, a VPS. Official GitLab and GitHub Actions runners, a check that each repository is safe
before a runner starts, and one departures-board status page for every runner and pipeline you have.

![The job strip sliding from job to job as the pipeline advances](docs/screenshots/queue-moving.gif)

`UPPER_SNAKE` names in this README are placeholders you fill in for your own setup. Every name in the
screenshots and examples (`acme/*`, `gitlab.example.com`, `phone-runner`, `build-box`) is fake.

## Where it runs

| Host | Runner | Board | Status |
|---|---|---|---|
| Android phone (no root) | Official runners inside Termux + proot-distro, started at boot by the scripts here | Yes, with battery and temperature | Proven on one device: up 14 days, about 130 jobs passed since 2026-12-04; the walkthrough below |
| Linux computer or VPS | Official runners installed as the forge's own service | Yes; battery and temperature stay blank | Guided in [`docs/hosts.md`](docs/hosts.md); no scripts shipped for it |
| macOS computer | Official runners installed as a LaunchAgent of a logged-in user | Untested on macOS | Guided in [`docs/hosts.md`](docs/hosts.md); a GitHub runner on one Intel Mac has passed iOS release jobs, but the guide has not been replayed end to end on a Mac |
| Any computer | none | Yes: watch runners and pipelines that live elsewhere | Works today (`python3 board/server.py`) |

Private and public repositories both work. For a public one, turn on the approval gate for fork pull
requests first; `scripts/check-repo.sh` tells you whether a repository is safe, and the control scripts
refuse to start a runner for one that is not. See [Public repositories](#public-repositories).

## Install with your agent

Paste this into a coding agent (Claude Code, Cursor, Codex) opened on a computer that can reach the host:

```text
Set up Mini Runner from https://github.com/mission-kit/mini-runner. Clone it, read AGENTS.md and follow
it step by step. Ask me which host (Android phone, Linux computer or VPS) and which repositories, check
each repository with scripts/check-repo.sh before anything is registered, and stop for me at every step
marked OPERATOR: tokens, taps on the device and repository settings are mine to do.
```

[`AGENTS.md`](AGENTS.md) is the script the agent follows: what it may run, what it must ask, and what only
you do. The manual walkthrough is under [Quick start](#quick-start).

## Problem

Hosted CI minutes cost money, and private repos burn through free tiers fast. Lint, unit tests and small
builds don't need a cloud VM. A recent phone has 8 ARM cores and 6-8 GB of RAM, and it sits idle in a drawer.
[`docs/leaving-hosted.md`](docs/leaving-hosted.md) shows what you pay today, how to move one job at a time,
and what has to stay on hosted runners.

Phones are hostile hosts, though. You usually can't root them. Android kills background processes. The
official runners are built for glibc Linux, not Android. And you can't see what the runner is doing without
a laptop.

Mini Runner covers that gap. It runs the official GitLab and GitHub runners on a phone without root, with
guards that keep CI jobs away from the phone's secrets, and a board on the phone that tells you what is
running, what is stuck and what broke.

## Proven setup

| | |
|---|---|
| Device | Samsung Galaxy A17 5G (Exynos 1330, 8 cores, about 7 GB RAM visible), arm64 |
| Android | Android 16 / One UI 8.5. The bootloader **cannot** be unlocked (One UI 8 removed OEM unlock): no root, no native Linux |
| Userland | [Termux](https://termux.dev) + Termux:Boot + Termux:API, all from F-Droid or all from the Termux GitHub releases, never mixed. The proven device uses the GitHub releases (Termux 0.118.3, Termux:API 0.53.0, Termux:Boot 0.8.1, arm64), sideloaded with `adb install`; the GitHub builds are debug-signed, which is what lets `adb shell run-as com.termux` bootstrap the device remotely. On Samsung, Play Protect blocked `adb install` until "Verify apps over USB" was turned off |
| Linux | `proot-distro` Ubuntu inside Termux |
| Access | Termux `sshd` on port 8022 (the Termux default), key-only, reachable only over a private overlay network (`OVERLAY_NET`: Tailscale, WireGuard, ZeroTier...) |
| Running since | 2026-11-25 |

**Why Termux + proot.** Without root you can't run a real Linux or containers. The official `gitlab-runner`
and GitHub `actions-runner` binaries are built for glibc Linux and won't start on Android's bionic linker
(the static gitlab-runner binary fails with `unexpected e_type: 2`). `proot-distro` runs a glibc Ubuntu
userland under ptrace, with no root, so both official runners work unchanged. The cost is ptrace overhead
on every syscall (see Known limits).

**What exactly was proven.** The device runs this public recipe, at commit `a10fa00` (2026-11-30); what
`main` added after it is docs and CI. Until 2026-11-28 it ran a private predecessor, which this version
renames to English and fixes in four places (listed under Board).

What the device has run, as of 2026-12-13:

- Since 2026-12-04 one private repository sends its plugin-scan job to the phone through a repository
  variable. Of the 142 runs started up to 2026-12-13, 131 passed, 1 failed and 10 were cancelled; all 12
  runs sampled across the period ran on the phone.
- The `hygiene` job of this repository and of one other public repository, since 2026-12-03.
- Before that, on 2026-11-26, two light jobs passed and three full builds failed (the one inspected stopped
  on vitest's 5 s per-test timeout, see Known limits).

The start check (`check-repo.sh` through `GH_RUNNER_REPOS` or `GITLAB_RUNNER_PROJECTS`) first ran on the
device on 2026-12-03 and passed for the three repositories its GitHub runners served then (two private, one
public with fork approval required).

Uptime, read on the device on 2026-12-13: up 14 days 19 h. The phone was powered off and on again on
2026-11-29, and Termux:Boot brought sshd, the runners and the board back without help. Since then the GitLab
runner process has run 14.8 days and the GitHub runners 10 days (restarted on 2026-12-03, when runners were
added), with no manual restart, while the jobs above ran. Temperature over that period was not recorded
beyond the board's 24 h window.

## What runs

| Component | Where | Details |
|---|---|---|
| sshd | Termux | Port 8022, public keys only, reachable over the overlay network only. `adb` over USB is for the first bootstrap only. |
| GitLab runner | proot Ubuntu, `shell` executor | Official arm64 binary. Tag `android-arm64` (`RUNNER_TAG`), `run_untagged = false`, `concurrent = 1`. Optional Prometheus metrics on `127.0.0.1:9252`, shown on the board. |
| GitHub Actions runner(s) | proot Ubuntu | Official `linux-arm64` actions-runner, one checkout and one process per repo, label `android-arm64` (`GH_RUNNER_LABELS`), `RUNNER_ALLOW_RUNASROOT=1` (the proot user is "root"). |
| Board | Termux (not proot) | `board/server.py`, Python stdlib only, plus one `index.html`. Listens on `127.0.0.1:8378` only. Polls the forges with read-only tokens and reads device health from Termux:API. Open it in the phone's browser and add it to the home screen (fullscreen, landscape). |
| Boot | Termux:Boot | `scripts/termux-boot/00-mini-runner`: `termux-wake-lock`, then sshd, the runners and the board; restarts sshd once the overlay address is up. |
| Control scripts | Termux | `scripts/runner-ctl.sh`, `scripts/gh-runners-ctl.sh`, `board/board-ctl.sh`: `start` / `stop` / `restart` / `status` with pidfiles. Each refuses to start a second copy, serialises concurrent calls with a lock, and stops the whole process group. |

## Guards

- **Jobs can't see the phone's secrets.** Runners start with `proot-distro login --isolated`. A CI job sees
  only the Ubuntu rootfs plus `/dev`, `/proc` and `/sys`, not the Termux home. Tested on the proven device: in
  isolated mode a job could not read the board config, `~/.ssh/authorized_keys` or the sshd host keys.
  Without `--isolated` it could read all three, including through `/proc/<pid>/root`. A CI job that proves
  this on every install is not written yet (see Gaps).
- **proot isolates by path; it is not a security boundary.** Jobs run with the same Android uid as Termux.
  Only run code you trust, from repos you control.
- **Public repos: only with fork approval on.** A fork's pull request can change the workflow and run its
  own code on your phone. Turn on the approval gate first (see [Public repositories](#public-repositories)).
- **Jobs reach the phone only when asked.** GitLab: `run_untagged = false`, so only jobs tagged
  `android-arm64` run here. GitHub: only workflows with `runs-on: [self-hosted, android-arm64]`.
- **Read-only board tokens.** GitLab `read_api`; GitHub fine-grained, read-only Actions (and optionally
  Administration for the runner list). The config file is `chmod 600` and lives outside any repo. The board
  can't change anything on a forge.
- **Key-only SSH over a private overlay.** The board binds to loopback and is never exposed.
- **Registration tokens are typed at a prompt.** Never in argv (shell history), never in a file in a repo,
  never pasted into an agent chat.

## Known limits

- **ptrace overhead.** Syscall-heavy work is slower under proot. Node suites with tight per-test timeouts
  fail: vitest's default 5 s timeout ran out on the phone where it passes on a laptop. Raise test timeouts
  for this runner, or route only light jobs (lint, docs, small Python) to it.
- **No container jobs.** No Docker, no dind, no `services:`, no `image:`. GitLab uses the `shell` executor,
  and GitHub `container:` jobs don't work.
- **One job at a time per runner.** `concurrent = 1` caps the GitLab runner. Each GitHub runner is its own
  process and takes one job, so a phone with several runners can run several jobs at once; together they
  share the same CPU, RAM and heat.
- **arm64 only.** Build steps that download x86-only tools fail.
- **Android may kill processes.** The phantom process killer (Android 12+), battery optimization and OEM
  task killers can stop runners at any time. A setup counts as working only after a **24 h soak** with no
  manual restarts.
- **Disk grows.** `actions-runner-*/_work` and the GitLab build dirs are never cleaned on their own. Stop the
  runners, then run `sh scripts/clean-workdirs.sh` (a dry run that lists the work dirs nothing was written to
  in 7 days) and `sh scripts/clean-workdirs.sh --apply` to delete them. It refuses while a runner is up.
- **Not a sandbox.** proot isolates by path, not by user. On a public repo, a fork's pull request runs on
  the phone only after you approve it. See [Public repositories](#public-repositories).

## How it fails (and how to see it)

| Symptom | Where you see it | Usual cause and fix |
|---|---|---|
| A runner shows **offline** (red) | Board, Runners column | Process killed by Android, or the phone rebooted without Termux:Boot. `scripts/runner-ctl.sh restart` or `scripts/gh-runners-ctl.sh restart`. If it keeps happening, check the phantom process killer and battery optimization (below). The board learns runner status from the forges: GitHub needs the Administration read permission; GitLab shows offline runners only for runners the token can list (see `docs/config.md`). |
| **"N queued, no runner picking up for X min"** (red) | Board, stats line | Jobs have waited over 3 min while every online runner is idle. Usually a tag or label mismatch, or a runner paused on the forge. |
| `phone-runner (this device): runner metrics unreachable` | Board, Runners column | `runner_metrics` is set but the gitlab-runner metrics endpoint is down: the runner is not running, or `listen_address` is missing from its `config.toml`. |
| Error lines in the footer | Board footer (up to 5, then "+N more errors") | A forge, project or repo failed to poll (bad token, 5xx, renamed project), or a broken `config.json` entry (`config: gitlab[N] ...`). A GitLab token that is expired, revoked or wrong is one line per instance (`token rejected (HTTP 401)`), and a personal access token within 14 days of expiry adds `token expires in N days`. A listed GitLab project that no longer exists, or that the token can't see, is `project not found`; one with CI turned off shows nothing. The full list goes to `board.log`. |
| "The board server is not responding" | Board footer | `server.py` is down. `board/board-ctl.sh restart`; read `board.out` for crashes before logging started. |
| "Sample data: config.json not found" | Board footer | No config file; the board shows demo data. |
| Jobs die mid-run, or processes vanish after a while | `runner.log`, `gh-<id>.log` | **Phantom process killer.** On Android 14+ turn on Developer options, "Disable child process restrictions". On 12-13 the usual workaround is `adb shell device_config put activity_manager max_phantom_processes 2147483647` plus `adb shell device_config set_sync_disabled_for_tests persistent`. On the proven Android 16 device these were applied over adb: global setting `settings_enable_monitor_phantom_procs=false`, `max_phantom_processes` at its maximum (`activity_manager` device_config), `deviceidle whitelist +com.termux`, appops `RUN_ANY_IN_BACKGROUND` allowed for Termux and Termux:Boot, `stay_on_while_plugged_in=7`, plus `termux-wake-lock`. The exact command lines were not recorded and are **to be confirmed**. Also set Termux battery usage to "Unrestricted". |
| Battery or temperature trending badly | Board chart (24 h) and stats (amber at 40°, red at 45°) | Charging heat under sustained load. Use the phone's battery-protection charge limit (e.g. 80%) and keep it ventilated. |

Logs and pidfiles live in `MINIRUNNER_RUN` (default `~/mini-runner/run`): `board.log` (rotates at 256 KB, one
backup), `board.out` (raw stdout/stderr, truncated on each start), `runner.log`, `gh-<id>.log`.

## Quick start

**See the board first, on any computer** (Python 3.10+, nothing to install). Without a config file it shows
sample data:

```sh
git clone https://github.com/mission-kit/mini-runner.git
cd mini-runner
python3 board/server.py        # then open http://127.0.0.1:8378/
python3 -m unittest discover -s board/tests -t board
```

**Then the phone.** The steps below are a guided procedure, not shipped scripts: there is no installer,
`doctor` or runner config template in this repo yet. Stop at each **HITL** step; it needs a human decision
or a secret. The same steps, as a Mission Kit plan, are in [`plan-template.md`](plan-template.md).

1. **Device check (HITL 1: device and no-root fallback).** Confirm arm64, the Android version and free
   storage. If the bootloader can be unlocked and you want native Linux, this recipe isn't for you.
   Otherwise continue with Termux + proot.
2. **Termux apps.** Install Termux, Termux:Boot and Termux:API from one source (F-Droid or the Termux GitHub
   releases, never mixed). Open Termux:Boot once so Android lets it run at boot.
3. **Android survival.** Termux battery usage "Unrestricted"; phantom process killer off (see How it
   fails); optional charge limit.
4. **Base packages.** `pkg install git openssh python termux-api proot-distro`, then
   `proot-distro install ubuntu`.
5. **SSH over the overlay.** Join the phone to your overlay network. Put your public key in
   `~/.ssh/authorized_keys` and set `PasswordAuthentication no` in `$PREFIX/etc/ssh/sshd_config`. To keep
   sshd off the Wi-Fi LAN, the proven setup pins `ListenAddress` to loopback and the overlay address (e.g.
   `100.64.0.5`), and the boot script restarts sshd once that address exists. A pinned address breaks if the
   overlay hands out a new one; a setup that needs no pinned address is **to be confirmed**.
6. **Runners inside proot.** In `proot-distro login ubuntu`, download the official arm64 `gitlab-runner` to
   `/usr/local/bin/gitlab-runner`, and the `linux-arm64` actions-runner into `/root/actions-runner-<id>`, one
   copy per repo. Verify each download against the checksum its project publishes.
7. **Register the runners (HITL 2: one operator-issued token per forge).** Confirm first that no repo you
   attach is public. GitLab: create the runner in the project or group settings with tag `android-arm64` and
   "Run untagged jobs" off, then run `gitlab-runner register --url https://GITLAB_HOST --executor shell`
   inside proot and paste the token at the prompt. In `/etc/gitlab-runner/config.toml` set `concurrent = 1`,
   and `listen_address = "127.0.0.1:9252"` if you want the board's runner line. GitHub: in each
   `/root/actions-runner-<id>`, run `./config.sh --url https://github.com/OWNER/REPO --labels android-arm64`
   and paste the registration token at the prompt. The exact registration commands and prompts for current
   runner versions are **to be confirmed**; follow each forge's runner docs where they differ. Proven outcome: gitlab-runner 19.6.1 linux-arm64 as an instance runner (shell executor, tag `android-arm64`, untagged off, `concurrent = 1`, metrics on `127.0.0.1:9252`, builds under `/root/builds` in proot) and actions-runner 2.338.2 linux-arm64 with `--no-default-labels --labels android-arm64`, `RUNNER_ALLOW_RUNASROOT=1`, one directory per repo; both downloads checked against their published sha256.
8. **Route jobs (HITL 3: which jobs and repos go to the phone).** GitLab: add `tags: [android-arm64]` to the
   chosen jobs. GitHub: `runs-on: [self-hosted, android-arm64]`. Start with lint and unit tests, not
   tight-timeout or container jobs. This changes CI for everyone on those repos, so agree on it first.
9. **Control scripts and boot.** `git clone https://github.com/mission-kit/mini-runner.git
   ~/mini-runner`, copy `scripts/mini-runner.env.example` to `~/mini-runner/mini-runner.env` and set
   `GH_RUNNER_IDS` (and `OVERLAY_IP_PREFIX` if you pinned an overlay address), then copy
   `scripts/termux-boot/00-mini-runner` to `~/.termux/boot/` and make it executable. With
   `GH_RUNNER_REPOS` or `GITLAB_RUNNER_PROJECTS` set, start checks each repository on the phone and needs a
   read-only token there: see [Device token for the start check](#device-token-for-the-start-check).
10. **Board config (HITL 4: read-only tokens, installed by the operator).** Create
    `~/.config/mini-runner/config.json` from `board/config.example.json`, `chmod 600`, with a GitLab
    `read_api` token and a GitHub fine-grained read-only token. Every key is documented in
    [`docs/config.md`](docs/config.md).
11. **Start and look.** `~/mini-runner/board/board-ctl.sh start`, open `http://127.0.0.1:8378/` on the phone
    and add it to the home screen.
12. **Accept (HITL 5: 24 h soak).** Leave it plugged in for 24 h with real jobs routed to it. Suggested
    acceptance (criteria **to be confirmed**): without touching it, the runners stayed online, jobs passed,
    the temperature stayed under 45° and a reboot brought everything back. Until then the phone is not part
    of your fleet. Measured on the proven device (see Proven setup): runners up 10 to 14 days without a
    restart while about 130 jobs passed, and a power cycle brought everything back. Temperature over the
    whole period was not recorded.

### Device token for the start check

The board's tokens ([`docs/config.md`](docs/config.md)) serve the board only. The start check is separate:
with `GH_RUNNER_REPOS` or `GITLAB_RUNNER_PROJECTS` set, the control scripts run `scripts/check-repo.sh` on
the device at every start, and a runner whose repository was never verified there is refused. Give that
check the narrowest token that answers it:

- **GitHub:** a fine-grained personal access token limited to the repositories in `GH_RUNNER_REPOS`, with
  the repository permission **Administration: read-only** (Metadata: read-only comes with every
  fine-grained token). The check reads `GET /repos/{owner}/{repo}` (Metadata) and, for a public repository,
  `GET /repos/{owner}/{repo}/actions/permissions/fork-pr-contributor-approval` (Administration). A
  fine-grained token belongs to one owner (a user or an organization), and the check takes one `GH_TOKEN`
  per call. With repositories under two owners, make one token per owner and let the wrapper below pick the
  token from the repository it is called with: the control scripts call the check once per repository.
- **GitLab:** a project access token with the **Maintainer** role and scope **`read_api`**; Maintainer is
  what the fork pipeline setting and the project's runner list need. A project token covers one project:
  with several in `GITLAB_RUNNER_PROJECTS`, or on GitLab.com Free (project access tokens need Premium or
  Ultimate there), use a personal access token with `read_api` only, from a user with Maintainer on them.
- **Not `gh auth login` or `glab auth login` on the device.** A default `gh auth login` stores an OAuth
  token with the `repo` scope, write access to every repository the account can reach; a `glab` login acts
  as your whole account. Either would sit in the Termux home, next to jobs that run under the same
  Android uid.

Keep the tokens out of `mini-runner.env`: it lives in the repository checkout, and what it exports is
inherited by every process the boot and control scripts start, the board included. Write a wrapper outside the proot rootfs that only the check runs,
`~/.config/mini-runner/check-repo`, `chmod 700`. Keep each token in its own file next to it (`chmod 600`),
written without printing it, for example `pbpaste | ssh phone 'umask 077; cat > ~/.config/mini-runner/token-OWNER'`
from the computer that holds the clipboard. A wrapper for two GitHub owners:

```sh
#!/bin/sh
d=$HOME/.config/mini-runner
case "${1:-}" in
  OWNER_ONE/*) f=$d/token-OWNER_ONE ;;
  OWNER_TWO/*) f=$d/token-OWNER_TWO ;;
  *)           f= ;;
esac
if [ -n "$f" ] && [ -r "$f" ]; then GH_TOKEN=$(cat "$f"); export GH_TOKEN; fi
# GitLab: export GITLAB_TOKEN=... and GITLAB_HOST=gitlab.com (the token's server, the only one it is sent to)
exec sh "${MINIRUNNER_HOME:-$HOME/mini-runner}/scripts/check-repo.sh" "$@"
```

Then set `MINIRUNNER_CHECK_REPO="$HOME/.config/mini-runner/check-repo"` in `mini-runner.env`, and re-check
by hand with `sh ~/.config/mini-runner/check-repo OWNER/REPO`. The device needs neither `gh` nor `glab`:
without them the check calls the API with `curl`, and with them these variables take precedence over a
stored login.


## Public repositories

The phone can run CI for a public repo. The risk is specific: on a `pull_request` event GitHub uses the
workflow file from the pull request, so a fork can point a job at your runner and run its own commands.
Close that door before you register the runner:

1. **Require approval for fork pull requests.** Repository Settings, Actions, General, "Approval for running fork pull request
   workflows from contributors": choose **Require approval for all external contributors**. No
   workflow from a fork starts until a maintainer approves that run. Read the workflow diff before you
   approve.
2. **Send fork pull requests to GitHub-hosted runners.** They are free for public repos. Keep the phone for
   pushes to your own branches, schedules and manual runs:

   ```yaml
   runs-on: ${{ github.event.pull_request.head.repo.fork && 'ubuntu-latest' || fromJSON('["self-hosted","android-arm64"]') }}
   ```

   This is routing, not protection: a fork can edit that line, which is why step 1 comes first.
3. **Keep secrets away from the public runner.** Give it its own proot rootfs, with no other runner's
   credentials and no board tokens readable from it, and do not rely on repository secrets in jobs a fork
   can reach (GitHub withholds them from fork pull requests by default).

4. **Check, then register.** `sh scripts/check-repo.sh OWNER/REPO` reads the repository through the API
   and answers `ok`, `UNSAFE` (with the exact fix) or `UNVERIFIED`. Name each runner's repository in
   `GH_RUNNER_REPOS` (and GitLab projects in `GITLAB_RUNNER_PROJECTS`) in `mini-runner.env`, and the
   control scripts run the same check on every start and refuse an unsafe repository.

GitLab is different: a merge request from a fork runs its pipeline in the fork, with the fork's runners,
unless a member of your project starts it in yours. `sh scripts/check-repo.sh gitlab:GROUP/PROJECT` reports
that setting, and whether an instance runner (one that serves every project on the server) is enabled.

The full procedure for both forges is in [`docs/public-repos.md`](docs/public-repos.md).

Not shipped yet: ephemeral registration (a clean rootfs per job). Until then, treat a public runner as a
machine that has run code you reviewed, not code you trust blindly.

## Migrating from hand-rolled control scripts

Older control scripts often stop only the shell they started, leaving the proot processes alive. Before the
first `start` with this recipe, kill the old process groups (`kill -s TERM -- -<pgid>`, found with
`ps -o pid,pgid,cmd`). Otherwise the new GitLab runner exits and each GitHub runner loops on
"A session for this runner already exists" until the old listener dies (about a minute after it does).

## Board

![Running: a job on the phone, another on a build box](docs/screenshots/board-running-1920x1080.png)

- **Departures board.** Each pipeline is a train: name, branch, split-flap status and the last 20 runs as
  dots. The top line says what is happening now (RUNNING, WAITING, ON HOLD or IDLE), the elapsed time and how
  many other pipelines are live.
- **Job strip.** A live pipeline shows its jobs on one line, stages as separators; the strip slides to the
  current job as the pipeline advances.
- **State from the jobs, not the pipeline.** RUNNING only while a job runs, WAITING while jobs wait for a
  runner, ON HOLD when only a manual job is left.
- **The real queue.** The queue counts only jobs a runner could take **now** (GitLab `pending`, GitHub
  `queued`), aged from when they became ready. Jobs behind an earlier stage, a `needs` or a lock show as
  "pending" but don't count.
- **Stalled-queue alert, pinned failures.** Jobs ready for over 3 min while every online runner is idle turn
  the stats line red. Each repository shows its newest run plus the newest of main and staging (on GitHub,
  one per workflow), so a newer run on another branch or from another workflow never hides a red main. A
  red main or staging from the last 36 h stays pinned; when the board overflows, the oldest cards leave and
  a last line says "+N more · X failed".
- **Runners column.** Every runner the forges report, plus any seen in job data, and a line for this
  device's gitlab-runner when `runner_metrics` is set.
- **Phone health.** Battery, plugged state, temperature, CPU (Termux's own processes on a phone, the whole system on a Linux host) and memory, plus a 24 h
  chart: battery, CPU and memory on a 0-100% scale, temperature on its own scale, and a band for each job
  this device ran (a red tick on top for a failed one, dashed edges for a GitLab busy span, which is only
  known to the poll interval). A host without a battery gets the same chart as "This host", without battery
  and temperature. A new failure on main or staging vibrates the phone once.

| Waiting, stalled queue | On hold (manual) |
|---|---|
| ![Waiting](docs/screenshots/board-waiting-915x412-2x.png) | ![On hold](docs/screenshots/board-on-hold-915x412-2x.png) |
| **Failure, runner offline, "+N more"** | **Idle** |
| ![Failure](docs/screenshots/board-failure-915x412-2x.png) | ![Idle](docs/screenshots/board-idle-915x412-2x.png) |

Screenshots use fake data and are regenerated with `python3 docs/screenshots/make_screenshots.py` (needs
Chromium; ffmpeg for the GIF).

**Fixed in the public version** (each with a test in `board/tests/test_fixes.py` or `test_ctl.py`):

- The local runner metrics (`runner_metrics`) were fetched but never shown. They are now opt-in and shown in
  the Runners column.
- A `gitlab[]` entry without `url` blanked the whole board. A broken entry is now skipped with one error
  line, and the rest of the board still shows.
- GitLab runners needed an admin token to appear. Without admin, the board now falls back to the runners the
  token's user can see.
- The board control script had no double-start guard and killed one pid. It now uses a lock, checks the
  pidfile, and stops the whole process group, like the runner scripts.

## How Mission Kit fits

Mission Kit is the agent harness this recipe was built with; the recipe itself runs without it. To let an
agent walk you through the setup with the HITL stops above:

```sh
npx @dadado/agent-kit-cli@6.31.1 install     # in the repo where you keep your infra notes
npx @dadado/agent-kit-cli@6.31.1 dashboard   # Mission Control guides readiness and onboarding
```

Then run `/start-project` with [`plan-template.md`](plan-template.md) as the payload. The kit version is
pinned on purpose; nothing from the kit is vendored or forked here. Mission Kit is installed under its own
license and is not redistributed by this repo. If the recipe hits a gap in the kit, file it as a kit Backlog
item instead of patching the kit. This recipe predates Mission Kit's recurring-plan contract: it runs no
scheduled plan, and its only automatic start is the Termux:Boot script you install yourself.

## Trademark

- The **code** in this repo is MIT-licensed (see `LICENSE`): use it, fork it, ship it.
- The **Mission Kit** name and the **Mission Kit logo** (`assets/logo.svg`) are marks of Mission Kit and are
  not covered by the MIT license. Forks and redistributions must not use them in a way that suggests
  endorsement.
- The mark in `assets/logo.svg` is the Mission Kit mark (a white stroke on the dark board), not the older Agent Kit / Startup Kit logo.
- **To use your own image:** replace `assets/logo.svg` with any SVG (square works best), or point
  `MINIRUNNER_LOGO` at another file. `board/server.py` serves it at `/logo.svg`, and `board/index.html`
  shows it at the top left of the board (the `MK_LOGO` constant, `<img class="mk" src="/logo.svg">`). The
  home-screen icon is `board/icon.svg` (served at `/icon.svg`, referenced by the web manifest). The page
  title (`<title>` in `index.html`) and the manifest `name` (`/manifest.json` in `server.py`) hold the
  product name.

## Repository layout

```
board/           the board: server.py, logic.py, store.py, index.html, board-ctl.sh, tests/
scripts/         check-repo.sh, runner-ctl.sh, gh-runners-ctl.sh, clean-workdirs.sh, mini-runner.env.example, termux-boot/, hygiene-scan.sh
docs/            public-repos.md, hosts.md, config.md (every config key and variable), leaving-hosted.md, storage.md, screenshots/
AGENTS.md        the script a coding agent follows to install the recipe with you
assets/logo.svg  the Mission Kit logo (see Trademark)
plan-template.md the setup as a Mission Kit plan for /start-project
```

## Gaps

Not in this repo yet: an installer and uninstaller, a `doctor`, runner `config.toml` and `sshd_config`
templates, checksum automation, a CI job that proves `--isolated` on each install, and a scheduled disk
cleanup (`scripts/clean-workdirs.sh` runs by hand). Items marked **to be confirmed** above have not been
verified on a second device.

## Contributing and security

Before you push, run `bash scripts/hygiene-scan.sh`. To also check for your own host, account and project
names without committing them, list them in a file outside the repo and run
`HYGIENE_DENYLIST=/path/to/denylist.txt bash scripts/hygiene-scan.sh`. `bash scripts/hygiene-scan.sh --history`
runs the secret rule over every commit of every ref, so a token added and then deleted still fails; it prints
only the commit and a count, never the match. CI runs both. See `SECURITY.md` for how to report a problem.

## License

MIT, see `LICENSE`. The Mission Kit name and logo are excluded (see Trademark).
