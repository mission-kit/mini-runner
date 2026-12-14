# Leaving GitHub-hosted runners

Before you move a workflow to a runner you own, find out what it costs where it runs today. Some
repositories fit inside the compute your plan already includes, and moving them saves nothing. Others pay
for every minute, often on macOS. `scripts/actions-usage.sh` reads GitHub's billing report and shows
which is which, per repository and runner type.

## How GitHub bills Actions minutes

Checked against GitHub's documentation on 2026-11-30. Prices change, so read the linked pages rather than
the numbers here.

- Your plan includes a monthly amount of compute **in dollars**, not in minutes. Each runner type (a
  billing SKU such as `actions_linux`, `actions_windows`, `actions_macos`) has its own per-minute rate, and
  the cost of each job is taken from that included amount. Once it is used up, the rest is billed.
  Source: [GitHub Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions).
- The rates per SKU are on [Actions runner pricing](https://docs.github.com/en/billing/reference/actions-runner-pricing).
  On the date above, a standard 2-core Linux minute was $0.006, a Windows minute $0.010 and a macOS minute
  $0.062. Measured against Linux, that is about 1.7x for Windows and 10.3x for macOS. GitHub's old page on
  minute multipliers (1x, 2x, 10x) now redirects to the pricing page, so the report computes the ratio from
  the rates instead of assuming one.
- Standard GitHub-hosted runners in public repositories and self-hosted runners do not draw from the
  included amount (same billing page).
- Jobs are rounded up to the whole minute (pricing page).

## Running the report

```sh
scripts/actions-usage.sh user:NAME 2026-10                 # a personal account, one month
scripts/actions-usage.sh org:NAME 2026-10                  # an organization
scripts/actions-usage.sh org:NAME 2026-10 OWNER/REPO ...   # also list artifacts for these repositories
scripts/actions-usage.sh --help
```

Without a month it reports the current month, which is still accruing. It reads through `gh`, or through
`GH_TOKEN` with `curl` when `gh` is not installed. `gh` also honours `GH_TOKEN`, so the simplest way to
run it with a narrow token is `GH_TOKEN=... scripts/actions-usage.sh ...`.

Exit status: 0 nothing billed, 1 at least one billed line, 2 usage error, 3 something could not be read
(the report still prints what it could).

### The token it needs

It only reads. These are the permissions GitHub documents for each endpoint it calls:

| What | Endpoint | Fine-grained token permission |
|---|---|---|
| Minutes, personal account | `GET /users/{username}/settings/billing/usage` | "Plan" user permissions (read) |
| Minutes, organization | `GET /organizations/{org}/settings/billing/usage` | "Administration" organization permissions (read); you must be an administrator of the organization |
| Artifacts | `GET /repos/{owner}/{repo}/actions/artifacts` | "Actions" repository permissions (read) |

Sources: [Billing usage](https://docs.github.com/en/rest/billing/usage) and
[Artifacts](https://docs.github.com/en/rest/actions/artifacts) in the REST reference. Both billing
endpoints work only for accounts on GitHub's enhanced billing platform. The billing reference names no
scope for classic personal access tokens, so use a fine-grained token. For the artifact list, GitHub
documents that classic and OAuth tokens need the `repo` scope for a private repository.

## Reading the report

An invented example:

```text
Actions minutes, org:example-org, 2026-10 (USD, from GitHub's billing usage report)
REPOSITORY                       SKU                    OS       MINUTES    RATE X_LINUX      GROSS   DISCOUNT        NET  STATUS
example/api                      actions_linux          Linux       2400   0.006    1.0x     14.400     14.400      0.000  included
example/desktop                  actions_windows        Windows      300   0.010    1.7x      3.000      3.000      0.000  included
example/ios                      actions_macos          macOS        200   0.062   10.3x     12.400      0.600     11.800  BILLED (part included)
TOTAL                                                               2900                     29.800     18.000     11.800
Billed lines (NET above zero): 1, 11.800 USD. Included lines (discount covers gross): 2.
Other Actions rows in the report (not minutes, e.g. storage): 1, not in this table.

Artifact storage now, unexpired artifacts per repository
REPOSITORY                       ARTIFACTS           BYTES        SIZE
example/api                              0               0     0.0 B
example/desktop                          1          734003   716.8 KiB
example/ios                              1       157286400   150.0 MiB
```

Minutes table, one line per repository and SKU, summed over the days of the month:

| Column | Meaning |
|---|---|
| `REPOSITORY` | `repositoryName` from the report; rows without one are grouped as `(no repository)` |
| `SKU` | the billing SKU, lowercased with spaces as `_` (GitHub's API example writes `Actions Linux`, its pricing page `actions_linux`; both read the same here) |
| `OS` | Linux, Windows or macOS, read from the SKU |
| `MINUTES` | the `quantity` of minutes |
| `RATE` | `pricePerUnit`, USD per minute |
| `X_LINUX` | `RATE` divided by the `actions_linux` rate in the same report; `-` when the report has no such line (set `MINIRUNNER_LINUX_RATE` to the current Linux rate to fill it) |
| `GROSS` | `grossAmount`: the minutes at list price |
| `DISCOUNT` | `discountAmount`: the part your plan's included usage covered |
| `NET` | `netAmount`: what is billed |
| `STATUS` | see below |

`STATUS`:

- **BILLED**: `NET` is above zero and nothing was discounted. Every one of these minutes costs money, and `NET` is the
  most a runner of your own can save on this line each month.
- **BILLED (part included)**: the included amount ran out during the month. The line was partly covered
  and partly billed.
- **included**: the discount covers the gross, so this line costs nothing today. Moving it frees included
  amount for other lines, which only saves money if some other line is billed.
- **no charge**: the gross amount is zero.

A billed macOS line is usually where a runner of your own pays back first: at about ten times the Linux
rate, a few hundred macOS minutes cost more than thousands of Linux ones.

The report also contains Actions rows in other units, such as storage. They are counted under the table,
not added to the minutes.

The artifact table lists every repository from the minutes table plus any you name, with the count and size
of the artifacts that have not expired yet. It is a snapshot of current storage, not the month's storage
bill: GitHub bills artifact storage by the hour over the month, and deleting an artifact stops future charges
without removing what has already accrued (see
[GitHub Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions)).

Moving jobs to your own runner does not shrink that storage: artifacts are stored on GitHub wherever they were
built. [`storage.md`](storage.md) covers retention, conditional uploads and keeping build outputs on your own host.

## Moving jobs one at a time

Route each job through a repository variable that names the runner's labels, with the hosted runner as the
fallback:

```yaml
runs-on: ${{ github.event.pull_request.head.repo.fork && 'ubuntu-latest' || fromJSON(vars.CI_RUNNER || '"ubuntu-latest"') }}
```

- **One variable per kind of job** (`CI_RUNNER`, and for example `CI_RUNNER_MACOS` for an iOS job or
  `CI_RUNNER_SCAN` for a slow scan) lets you move one job, watch it, and move the next. Setting the variable
  moves the job; deleting it moves the job back. No commit is needed either way.
- **No automatic fallback.** With the variable set and your host off, the job waits in the queue; it does
  not fall back to the hosted runner. Delete the variable to send it back. Waking a host only when a job is
  queued is an open idea ([#28](https://github.com/mission-kit/mini-runner/issues/28)).
- **Check the result per job**, not per workflow: the `runner_name` of each job
  (`gh api repos/OWNER/REPO/actions/runs/RUN_ID/jobs --jq '.jobs[] | .name + " " + .runner_name'`) shows
  where it ran. Hosted jobs show `GitHub Actions N`.
- **Then the report.** Once every job of a private repository runs on your hosts, its `actions_*` lines
  drop out of the next month's report. On the author's private repositories that happened in early
  December 2026; the only Actions line left on the bill was artifact storage ([`storage.md`](storage.md)).
  A budget on Actions with "stop usage" turned on caps whatever is left.

## What stays on hosted runners

- **Fork pull requests on a public repository.** The line above sends them to `ubuntu-latest`, which is
  free for public repositories, so moving them would save nothing and would run a stranger's code on your
  host ([`public-repos.md`](public-repos.md)).
- **npm trusted publishing.** Publishing to npm with OIDC works only from cloud-hosted runners: "Self-hosted
  runners are not currently supported but are planned for future releases"
  ([npm, trusted publishers](https://docs.npmjs.com/trusted-publishers), checked on 2026-12-13). Keep the
  publish job on a hosted runner; it is free in a public repository.
- **What your hardware cannot run**: a container job on a phone, a macOS job without a Mac, an x86-only
  tool on arm64. See [`hosts.md`](hosts.md).

## What it does not tell you

- Which workflow or job used the minutes. The billing report goes down to repository and SKU, not further.
- Whether a job can run on your hardware. A job that needs macOS or Windows needs a host running that
  system; [`hosts.md`](hosts.md) covers the Android, Linux and macOS hosts.
