# Hosts

The same three pieces work on different hardware: the forge's official runner, the repository check
(`scripts/check-repo.sh`) and the board. What changes is how the runner is kept alive.

## Android phone

Covered by the README walkthrough: Termux + proot-distro, the control scripts in `scripts/` and the boot
script. Proven on one device. Known limits: one job at a time per runner, no container jobs, short test timeouts fail
under proot, and Android may kill processes.

## Linux computer or VPS

No scripts are shipped for this host: the runners install themselves as system services, which is the
right supervisor there. This is a guided procedure, not a tested installer.

1. **A dedicated user.** `sudo useradd --create-home --shell /bin/bash ci-runner`. Do not run the runner
   as root or as your own user, and do not give that user `sudo` or your ssh keys.
2. **Check the repositories** from a computer with `gh` or `glab` logged in:
   `sh scripts/check-repo.sh OWNER/REPO`. For a public repository, read `docs/public-repos.md` first.
3. **GitHub Actions.** As the dedicated user, download the runner for the host's architecture from the
   repository's Settings, Actions, Runners page, verify the checksum shown there, then:

   ```sh
   ./config.sh --url https://github.com/OWNER/REPO --no-default-labels --labels LABEL
   sudo ./svc.sh install ci-runner && sudo ./svc.sh start
   ```
4. **GitLab.** Install `gitlab-runner` from GitLab's package repository, then:

   ```sh
   sudo gitlab-runner register --url https://GITLAB_HOST --executor shell
   ```

   Tag `LABEL`, untagged jobs off, and `concurrent = 1` in `/etc/gitlab-runner/config.toml` unless the
   host has room for more.
5. **Disk.** Runner work directories grow. `scripts/clean-workdirs.sh` deletes the ones nothing was written
   to in 7 days (`--days N`), as a dry run unless you pass `--apply`. Its guard only sees runners started
   by this repo's control scripts, so on this host stop the services first (`sudo ./svc.sh stop`,
   `sudo gitlab-runner stop`), then run it once per runner, as the user that owns the directories:

   ```sh
   # in `sudo -iu ci-runner`, with a copy of this repo it can read:
   GH_RUNNER_ROOT=$HOME GITLAB_RUNNER_WORKDIR=/nonexistent sh mini-runner/scripts/clean-workdirs.sh
   # in `sudo -iu gitlab-runner`:
   GH_RUNNER_ROOT=/nonexistent GITLAB_RUNNER_WORKDIR=$HOME sh mini-runner/scripts/clean-workdirs.sh
   ```

   Add `--apply` once the list looks right, then start the services again.
6. **A VPS is on the internet.** Keep ssh key-only, do not open a port for the runner (it only makes
   outbound connections) and do not open the board's port (below).

## macOS computer

No scripts are shipped for this host either. Both runners install themselves as a launchd **LaunchAgent**
of the runner's user, and a LaunchAgent runs only while that user is logged in: it starts at login and is
stopped at logout. Plan for that before anything else. This is a guided procedure assembled from GitHub's,
GitLab's and Apple's documentation. A first attempt on an Intel MacBook Pro (macOS 15.7 through OpenCore
Legacy Patcher) stopped at step 1 and led to step 0. The same Mac has since run a GitHub runner that passed
iOS release jobs (first on 2026-12-05), with the notes in steps 3 and 6 below; that setup was not recorded
step by step against this guide, so steps 1 to 11 are still unproven as written.

Do the admin steps (the user, Xcode, `pmset`, the `gitlab-runner` binary) from an administrator account, and
the runner steps logged in as the runner's user at the Mac or over Screen Sharing, not over ssh: GitLab
documents that its `launchctl` calls fail from an ssh session. The admin steps and the first login as the
runner's user belong to the operator, at the Mac or over Screen Sharing. An agent working on the Mac without
passwordless `sudo` stops there (`sudo -n true` answers "a password is required"): it prints the commands and
waits.

0. **Can this Mac run the job?** Answer before creating users or downloading anything:
   - **Xcode version.** Find the Xcode version the jobs need (the project's CI configuration or its
     maintainers), then look up the macOS it requires in Apple's
     [Xcode system requirements](https://developer.apple.com/xcode/system-requirements/) table. At the time
     of writing: Xcode 26.0 to 26.3 need macOS Sequoia 15.6 or later, Xcode 26.4 to 26.6 need macOS Tahoe
     26.2 or later, and Xcode 27 needs macOS Tahoe 26.6 or later.
   - **Intel or Apple silicon** (`uname -m`: `x86_64` or `arm64`). Xcode 27 installs and runs only on Apple
     silicon ([Xcode 27 release notes](https://developer.apple.com/documentation/xcode-release-notes/xcode-27-release-notes)),
     and macOS Tahoe 26 is the last release for Intel Macs. An Intel Mac tops out at the Xcode 26 releases its
     macOS can run, so it is a dead end as soon as a job needs a newer Xcode.
   - **A patched host.** A Mac that runs a macOS release it does not officially support, through OpenCore
     Legacy Patcher, adds risk on top: graphics acceleration and Wi-Fi depend on root patches, and a macOS
     update that the installed patcher version does not support can leave the host without graphics, Wi-Fi
     or a working boot. Do not let the host update itself; update macOS only after the patcher supports
     that release.
   - **Free disk.** Xcode plus one simulator runtime take roughly 15 to 25 GB, before build output and
     DerivedData (step 9). `df -h /`.

   If the Mac cannot run the Xcode the jobs need, stop here.
1. **A dedicated standard user.** System Settings, Users & Groups, Add User, account type **Standard** (for
   example `ci-runner`). Not an administrator, and no Apple ID, ssh keys or signing certificates of yours.
   From Terminal instead, as the administrator (`-password -` prompts for the password, so it stays out of
   the shell history):

   ```sh
   sudo sysadminctl -addUser ci-runner -fullName "CI Runner" -password -
   ```

   Without `-admin` the account is Standard. Log in once as `ci-runner` at the Mac or over Screen Sharing to
   finish the account setup.
2. **Logged in after a reboot.** For the runner to come back on its own, turn on "Automatically log in as"
   `ci-runner` in Users & Groups, and lock the screen. Apple's trade-off: automatic login is unavailable
   while FileVault is on, and an administrator should never log in automatically. The other choice is
   FileVault on and you log `ci-runner` in by hand after each restart; the runner is down until you do. A
   LaunchDaemon that starts at boot without a login is not offered by either forge (GitLab does not
   support one; GitHub only says you can write your own launchd service from the runner's plist template).
   That path is yours to own and test.
3. **Xcode.** For iOS or macOS app builds install Xcode itself (it includes the command line tools;
   `xcodebuild` and `simctl` ship only with Xcode). For jobs that only need `git`, `clang` and `make`, the
   command line tools are enough: `xcode-select --install`. With Xcode, as the administrator:

   ```sh
   sudo xcode-select -s /Applications/Xcode.app
   sudo xcodebuild -license        # read it, then type: agree
   xcodebuild -runFirstLaunch
   ```

   Then, as `ci-runner`: `xcode-select -p`, `xcodebuild -version` and `xcodebuild -checkFirstLaunchStatus`
   (exit 0 means nothing is left to install).

   Two notes from the Intel Mac that runs iOS jobs. The job can choose the Xcode itself, without `sudo`, by
   setting `DEVELOPER_DIR=/Applications/Xcode-VERSION.app/Contents/Developer`; that also lets several Xcode
   versions sit side by side. And the iOS platform is a separate download: run
   `xcodebuild -downloadPlatform iOS` once, or the build stops on a missing platform.
4. **Check the repositories** from a computer with `gh` or `glab` logged in:
   `sh scripts/check-repo.sh OWNER/REPO`. For a public repository, read `docs/public-repos.md` first.
5. **GitHub Actions.** As `ci-runner`, download the macOS runner for the Mac's architecture from the
   repository's Settings, Actions, Runners page, verify the checksum shown there, then:

   ```sh
   ./config.sh --url https://github.com/OWNER/REPO --no-default-labels --labels LABEL
   ./svc.sh install && ./svc.sh start
   ./svc.sh status
   ```

   No `sudo` and no user name, unlike Linux: the script refuses to run as root and installs the service for
   the user running it, at `~/Library/LaunchAgents/actions.runner.*.plist`, with logs under
   `~/Library/Logs/`.
6. **GitLab.** As the administrator, install GitLab's official binary (GitLab does not maintain the
   Homebrew formula). Pick the binary for the Mac's architecture (`uname -m`): `gitlab-runner-darwin-arm64`
   on Apple silicon (`arm64`), `gitlab-runner-darwin-amd64` on an Intel Mac (`x86_64`). The checksums are in
   `release.sha256` in the same `latest/` folder.

   ```sh
   # Apple silicon (uname -m prints arm64)
   sudo curl --output /usr/local/bin/gitlab-runner \
     "https://s3.dualstack.us-east-1.amazonaws.com/gitlab-runner-downloads/latest/binaries/gitlab-runner-darwin-arm64"
   # Intel (uname -m prints x86_64)
   sudo curl --output /usr/local/bin/gitlab-runner \
     "https://s3.dualstack.us-east-1.amazonaws.com/gitlab-runner-downloads/latest/binaries/gitlab-runner-darwin-amd64"

   sudo chmod +x /usr/local/bin/gitlab-runner
   ```

   Run only the `curl` line for your architecture.

   Jobs that need Linux containers (`image:`, `services:`) cannot use the shell executor on a Mac. The Intel
   Mac above runs a second GitLab runner for them: GitLab's `gitlab-runner` container with the docker
   executor, inside a [Colima](https://github.com/abiosoft/colima) VM (2 CPU, 4 GiB, 20 GiB, not privileged,
   the home folder not mounted). That runner is not covered step by step here.

   Then as `ci-runner`, in a Terminal on the Mac:

   ```sh
   gitlab-runner register --url https://GITLAB_HOST --executor shell
   cd ~ && gitlab-runner install && gitlab-runner start
   ```

   Tag `LABEL`, untagged jobs off. The configuration is `~/.gitlab-runner/config.toml` (not `/etc`), the
   service is `~/Library/LaunchAgents/gitlab-runner.plist`, and GitLab says to reboot after the install.
7. **One job at a time.** An 8 GB Mac is tight for an iOS build and a Gradle build side by side. Set
   `concurrent = 1` in `config.toml` (it caps every runner in that file), and keep one GitHub runner
   registration per Mac. One runner directory per repository, or both forges on the same Mac, means jobs
   can run at the same time.
8. **Keep it awake.** As the administrator, first list what this Mac supports, then set only settings that
   appear in that list:

   ```sh
   pmset -g cap                    # capabilities of this Mac; not every Mac lists autorestart
   sudo pmset -c sleep 0           # never sleep while on the charger
   sudo pmset -a autorestart 1     # restart after a power loss; only if pmset -g cap lists autorestart
   pmset -g                        # settings in use
   ```

   Where `pmset -g cap` does not list `autorestart`, skip that line. `-c` is the charger (wall power) only,
   so a laptop on battery still sleeps on its battery settings: keep it plugged in. Display sleep can stay
   on.
9. **Disk.** Xcode keeps derived data in `~/Library/Developer/Xcode/DerivedData` of the user that builds,
   simulator runtimes are large, and the runners' work directories grow (`_work` in the GitHub runner's
   directory, `builds` under the gitlab-runner working directory). Clear DerivedData as `ci-runner` when no
   job is running (`rm -rf ~/Library/Developer/Xcode/DerivedData`; Xcode recreates it), or have jobs pass
   `-derivedDataPath` inside their workspace. Remove runtimes you no longer test against in Xcode Settings,
   Components.
10. **Signing keys stay out of the runner's keychain.** Only jobs that sign get a certificate, and they
    create a temporary keychain, import into it and delete it in a final step that always runs: GitHub's
    "Installing an Apple certificate on macOS runners for Xcode development" shows the steps and warns that
    on a self-hosted runner the keychain and provisioning profile can otherwise stay behind. On GitLab, run
    signing jobs on a protected runner (see `docs/public-repos.md`).
11. **A public repository** gets the same rules as any other host: the approval gate for fork pull
    requests, fork pull requests on GitHub-hosted runners, and a poor runner user (`docs/public-repos.md`).
    A shell job runs as `ci-runner` and can read whatever that user can.

Sources: [GitHub, runner as a service](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/configure-the-application)
(macOS tab), [GitHub, Apple certificate](https://docs.github.com/en/actions/how-tos/deploy/deploy-to-third-party-platforms/sign-xcode-applications),
[GitLab Runner on macOS](https://docs.gitlab.com/runner/install/osx/),
[GitLab `concurrent`](https://docs.gitlab.com/runner/configuration/advanced-configuration/),
[Apple, Xcode system requirements](https://developer.apple.com/xcode/system-requirements/),
[Apple, Xcode 27 release notes](https://developer.apple.com/documentation/xcode-release-notes/xcode-27-release-notes),
[Apple, command line tools](https://developer.apple.com/documentation/xcode/installing-the-command-line-tools),
[Apple, launchd agents](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html),
[Apple, automatic login](https://support.apple.com/guide/mac-help/mchlp1158/mac) and `man pmset`.

## The board, anywhere

The board is plain Python 3.10+ with no dependencies. It reads the forges with read-only tokens, so it
shows every runner and pipeline those tokens can see, wherever the runners live: a phone, a VPS, hosted.

```sh
python3 board/server.py        # http://127.0.0.1:8378/
```

- It listens on `127.0.0.1` only. To look at a board that runs on a VPS, tunnel:
  `ssh -L 8378:127.0.0.1:8378 USER@HOST`.
- Battery and temperature come from Termux and stay blank on other hosts. CPU (the whole system, read from `/proc/stat`) and memory are shown.
  macOS has no `/proc`, so on a Mac memory stays blank and the CPU figure is not a real reading (untested).
- One board can sit on the phone as the wall display while the heavier runners live on a VPS.
