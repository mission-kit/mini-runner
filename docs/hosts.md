# Hosts

The same three pieces work on different hardware: the forge's official runner, the repository check
(`scripts/check-repo.sh`) and the board. What changes is how the runner is kept alive.

## Android phone

Covered by the README walkthrough: Termux + proot-distro, the control scripts in `scripts/` and the boot
script. Proven on one device. Known limits: one job at a time, no container jobs, short test timeouts fail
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
5. **Disk.** Runner work directories grow. Add a scheduled cleanup or a job that prunes old builds.
6. **A VPS is on the internet.** Keep ssh key-only, do not open a port for the runner (it only makes
   outbound connections) and do not open the board's port (below).

## The board, anywhere

The board is plain Python 3.10+ with no dependencies. It reads the forges with read-only tokens, so it
shows every runner and pipeline those tokens can see, wherever the runners live: a phone, a VPS, hosted.

```sh
python3 board/server.py        # http://127.0.0.1:8378/
```

- It listens on `127.0.0.1` only. To look at a board that runs on a VPS, tunnel:
  `ssh -L 8378:127.0.0.1:8378 USER@HOST`.
- Battery and temperature come from Termux and stay blank on other hosts. CPU (the whole system, read from `/proc/stat`) and memory are shown.
- One board can sit on the phone as the wall display while the heavier runners live on a VPS.
