# Cutting Actions storage

Moving jobs to a runner you own cuts minutes. It does not, by itself, cut storage: `actions/upload-artifact`
sends the files to GitHub, wherever the job ran. This page covers how to keep less there, and how to keep
big build outputs on your own host instead.

Checked against GitHub's documentation on 2026-11-30. Sources are linked in each section.

## What GitHub bills as storage

- **Artifacts and GitHub Packages** share one storage allowance. Usage accrues every hour and the month's
  bill is the total in GB-hours (1 GB kept for 1 hour). The included amount depends on the plan; the rest is
  billed per GB-month.
- **Caches** (the Actions cache used by `actions/cache`) are a separate allowance of 10 GB per
  repository. You are only charged for cache storage if someone raised the repository's cache limit above
  10 GB; at the default limit GitHub evicts old entries instead. Entries not used for 7 days are removed.
- **Logs and job summaries** do not count toward artifact storage.
- GitHub's billing page describes storage charges for **private** repositories. It names no exception for
  artifacts uploaded from a self-hosted runner, but it does not state outright that they are billed either.
  The artifact is stored on GitHub in both cases. To see what your
  account is charged, look for storage rows in your own billing report: `scripts/actions-usage.sh` counts
  them under the minutes table.

Sources: [GitHub Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions),
[Dependency caching reference](https://docs.github.com/en/actions/reference/workflows-and-actions/dependency-caching#usage-limits-and-eviction-policy).

## 1. Set `retention-days` on each upload

Every upload can set its own lifetime. Preview builds rarely need more than a few days; release outputs
can keep the default or live elsewhere (a release asset, your own host).

```yaml
- uses: actions/upload-artifact@v4
  with:
    name: preview
    path: dist/
    retention-days: 2
```

The value cannot be higher than the retention limit of the repository, organization or enterprise.

Source: [Store and share data with workflow artifacts](https://docs.github.com/en/actions/tutorials/store-and-share-data#configuring-a-custom-artifact-retention-period).

## 2. Lower the repository default

Settings, Actions, General, **Check, workflow run, status, artifact and log retention**. The default is 90
days. A public repository accepts 1 to 90 days, a private one 1 to 400; an organization or enterprise can
set a lower maximum. The new value applies only to artifacts and logs created afterwards.

This setting is broader than artifacts. GitHub's page says that from 2026-10-01 it also expires checks,
workflow runs and commit statuses, including those from third-party integrations. A short default
therefore also shortens your run history. Setting `retention-days` per upload (step 1) is the narrower
tool; lower the default only if you are fine losing that history.

With the API, as a repository administrator:

```sh
gh api repos/OWNER/REPO/actions/permissions/artifact-and-log-retention            # current days and maximum_allowed_days
gh api -X PUT repos/OWNER/REPO/actions/permissions/artifact-and-log-retention -F days=14
```

`days` is an integer (`-F`, not `-f`). A fine-grained token needs the "Administration" repository
permission (write for the `PUT`, read for the `GET`); a classic token needs the `repo` scope. The
organization version is `/orgs/{org}/actions/permissions/artifact-and-log-retention`.

Sources: [Managing GitHub Actions settings for a repository](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/enabling-features-for-your-repository/managing-github-actions-settings-for-a-repository#configuring-the-retention-period-for-checks-workflow-runs-commit-statuses-artifacts-and-logs-in-your-repository),
[REST: GitHub Actions permissions](https://docs.github.com/en/rest/actions/permissions#set-artifact-and-log-retention-settings-for-a-repository),
[Permissions required for fine-grained personal access tokens](https://docs.github.com/en/rest/authentication/permissions-required-for-fine-grained-personal-access-tokens#repository-permissions-for-administration).

## 3. Upload big outputs only when someone needs them

Build on every push to `main`, every pull request update and every tag; upload only on a tag, a manual run
or a pull request label:

```yaml
on:
  push:
    branches: [main]
    tags: ["v*"]
  pull_request:
    types: [opened, synchronize, reopened, labeled]
  workflow_dispatch:

jobs:
  build:
    runs-on: [self-hosted, linux]
    steps:
      - uses: actions/checkout@v4
      - run: make dist
      - uses: actions/upload-artifact@v4
        if: >-
          github.ref_type == 'tag' ||
          github.event_name == 'workflow_dispatch' ||
          contains(github.event.pull_request.labels.*.name, 'upload-build')
        with:
          name: dist
          path: dist/
          retention-days: 3
```

A `pull_request` workflow runs by default only on `opened`, `synchronize` and `reopened`. Add `labeled` to
`types`, as above, if adding the label should start a run with the upload.

Sources: [Events that trigger workflows](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#pull_request),
[Contexts reference](https://docs.github.com/en/actions/reference/workflows-and-actions/contexts#github-context),
[Expressions](https://docs.github.com/en/actions/reference/workflows-and-actions/expressions#contains).

## 4. Keep build outputs on your own host

On a self-hosted runner the files are already on your hardware. Keep the last few builds in a directory
there instead of uploading them:

```yaml
- name: Keep this build on the runner host (last 5)
  shell: sh
  env:
    KEEP: 5
  run: |
    dest="$HOME/builds/${GITHUB_REPOSITORY#*/}"
    mkdir -p "$dest/$GITHUB_RUN_ID"
    cp -R dist/. "$dest/$GITHUB_RUN_ID/"
    ls -1t "$dest" | tail -n +"$((KEEP + 1))" | while IFS= read -r old; do
      rm -rf "${dest:?}/$old"
    done
```

Each run gets its own directory named after `GITHUB_RUN_ID` (a re-run keeps the same id and overwrites
it). The newest `KEEP` directories by modification time stay; older ones are deleted.

`$HOME` is the home of the user the runner runs as. On a Linux host set up as in [`hosts.md`](hosts.md)
that is `ci-runner`, which has no ssh keys, so fetch as your own user through `sudo`:

```sh
ssh build-box 'sudo -u ci-runner ls -1t ~ci-runner/builds/app'                      # newest first
ssh build-box 'sudo -u ci-runner tar -C ~ci-runner/builds/app -cf - RUN_ID' | tar -xf -
```

The `tar` line streams through a pipe, so `sudo` cannot ask for a password there: allow your user to run
commands as `ci-runner` without one, or copy the build somewhere readable first.

On the phone the runner lives inside proot, so `$HOME` in the job is the proot user's home, while sshd runs
in Termux outside it. Going through `proot-distro` should work (not yet tried on a device):

```sh
ssh phone-runner "proot-distro login ubuntu -- sh -c 'cd \"\$HOME/builds/app\" && tar -cf - RUN_ID'" | tar -xf -
```

The board does not serve files: `board/server.py` answers only its page, its icons and `/api/state`.
Use ssh, or put a file server of your own in front of the directory if you need links.

Things to weigh before you switch: the outputs are only as safe as the host's disk, nobody without ssh
access can download them, and a job on a GitHub-hosted runner cannot reach them.

Source: [Variables reference](https://docs.github.com/en/actions/reference/workflows-and-actions/variables#default-environment-variables).

## 5. See what is stored, and what deleting does

```sh
scripts/actions-usage.sh org:NAME 2026-10 OWNER/REPO ...
```

The artifact table lists, per repository, the count and bytes of artifacts that have not expired yet
(see [`leaving-hosted.md`](leaving-hosted.md)). `gh api repos/OWNER/REPO/actions/artifacts` shows each
artifact's `size_in_bytes` and `expires_at`.

Deleting an artifact, or the workflow run that holds it, lowers current storage at once and stops further
hourly charges. It does not refund what has already accrued this billing cycle: the GB-hours the artifact
used until then stay on the bill. GitHub also notes that artifact storage usage takes 6 to 12 hours to update.
Shorter retention cuts the bill going forward, not backwards.

Sources: [GitHub Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions#understanding-current-vs-accrued-storage),
[Removing workflow artifacts](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/remove-workflow-artifacts),
[REST: Artifacts](https://docs.github.com/en/rest/actions/artifacts).
