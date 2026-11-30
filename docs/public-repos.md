# Public repositories

A self-hosted runner runs whatever a workflow tells it to. On a private repository only people you gave
access to can change a workflow. On a public one, anyone can open a pull request from a fork, so the
question is whether a stranger's change can reach your hardware without you saying yes.

## GitHub

On a `pull_request` event GitHub reads the workflow file from the pull request itself. A fork can therefore
set `runs-on` to your runner's labels and add its own commands.

1. **Require approval for every fork pull request.** Settings, Actions, General, "Approval for running fork
   pull request workflows from contributors", **Require approval for all external contributors**. Or, as a
   repository admin:

   ```sh
   gh api -X PUT repos/OWNER/REPO/actions/permissions/fork-pr-contributor-approval \
     -f approval_policy=all_external_contributors
   ```

   The weaker settings approve a contributor once and then let their later pull requests run on their own.
2. **Read the workflow diff before you approve a run.** The gate is a human decision; it protects you only
   if the person clicking looked at what will run.
3. **Route fork pull requests to GitHub-hosted runners**, which are free for public repositories:

   ```yaml
   runs-on: ${{ github.event.pull_request.head.repo.fork && 'ubuntu-latest' || fromJSON('["self-hosted","android-arm64"]') }}
   ```

   A fork can edit that line, so this keeps honest traffic off your hardware; step 1 is the protection.
4. **Do not use `pull_request_target` with a checkout of the pull request's code** on a self-hosted runner.
   That event runs with the base repository's trust.
5. **Keep the runner poor.** No other runner's credentials, no board tokens and no ssh keys readable from
   the runner's environment. On the phone, proot isolates by path and is not a security boundary: give the
   public runner its own rootfs. Repository secrets are withheld from fork pull requests by default.

## GitLab

A merge request from a fork runs its pipeline in the fork project, with the fork's runners. It runs in your
project only when one of your members starts it there (the "Run pipeline" action on the merge request,
which warns before running). So the default already has a human gate.

1. **Decide whether you want that member-started path at all.** To turn it off (project Maintainer):

   ```sh
   glab api -X PUT projects/GROUP%2FPROJECT -f ci_allow_fork_pipelines_to_run_in_parent_project=false
   ```
2. **Prefer a project or group runner.** An instance runner serves every project on the server. That is
   fine on a GitLab only you and people you trust can create projects on, and wrong on a shared one.
3. **Tags only.** Register with "Run untagged jobs" off, so only jobs that ask for the runner's tag reach it.
4. **Protected runner for deploys.** A runner marked protected only takes jobs from protected branches and
   tags; use one for anything that holds deploy credentials.

## The check

```sh
sh scripts/check-repo.sh OWNER/REPO
GITLAB_HOST=gitlab.example.com sh scripts/check-repo.sh gitlab:GROUP/PROJECT
```

| Answer | Meaning | Exit |
|---|---|---|
| `ok` | Private, or public with the gate described above | 0 |
| `UNSAFE` | Public GitHub repository whose fork pull requests can run without approval; the fix is printed | 1 |
| `UNVERIFIED` | Could not read the repository or the setting (login, access, network) | 3 |

It only reads. It needs `gh` or `GH_TOKEN` with repository admin read for GitHub, and `glab` or
`GITLAB_TOKEN` with Maintainer read for GitLab. On the device, give it the narrow tokens in the README,
[Device token for the start check](../README.md#device-token-for-the-start-check), never a `gh` or `glab`
login. `GITLAB_TOKEN` is sent only to the host named in `GITLAB_HOST`, so set it for gitlab.com
too (`GITLAB_HOST=gitlab.com`).

Name the repositories in `mini-runner.env` (`GH_RUNNER_REPOS="id=owner/repo ..."`,
`GITLAB_RUNNER_PROJECTS="group/project ..."`) and the control scripts run the check on every start. An
`UNSAFE` repository is refused. When the check cannot run (no network at boot), a repository that passed
before starts and one that never passed does not.

## What is not covered yet

- A clean environment per job (ephemeral registration). Today a job can leave files behind for the next one.
- A sandbox. A job runs as the runner's user and can read what that user can read.
- The check does not look at your workflow files; using `pull_request_target` safely is on you.
