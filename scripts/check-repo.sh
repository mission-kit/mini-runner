#!/bin/sh
# check-repo.sh TARGET [TARGET ...]: is it safe to attach a self-hosted runner to this repository?
#
#   OWNER/REPO               a GitHub repository
#   gitlab:GROUP/PROJECT     a GitLab project on GITLAB_HOST (default gitlab.com); subgroups allowed
#
# GitHub: a private repository passes. A public one passes only when GitHub requires approval before any
# fork pull request workflow runs ("Require approval for all external contributors"); otherwise a fork can
# point a job at the runner and run its own commands on the device.
#
# GitLab: a merge request from a fork runs its pipeline in the fork, with the fork's runners, unless a
# member of the parent project starts it there. A private project passes. A public or internal one passes
# when that member-started path is off, and passes with a note when it is on (a member decides each time).
# An instance runner enabled on the project is reported: it serves every project on that GitLab.
#
# Reads only: it never changes a setting. GitHub needs repository admin read, through `gh` (MINIRUNNER_GH
# overrides the binary) or GH_TOKEN with curl. GitLab needs Maintainer read, through `glab`
# (MINIRUNNER_GLAB) or GITLAB_TOKEN with curl. GITLAB_TOKEN is sent only to a host named in GITLAB_HOST,
# gitlab.com included: with the token and no GITLAB_HOST, a GitLab target is UNVERIFIED and nothing is sent.
# Exit: 0 every repository is safe, 1 at least one is unsafe, 2 usage, 3 could not verify.
set -u
GH=${MINIRUNNER_GH:-gh}
PY=${MINIRUNNER_PYTHON:-python3}

api() {
  if command -v "$GH" >/dev/null 2>&1; then
    "$GH" api "$1" 2>/dev/null
  elif [ -n "${GH_TOKEN:-}" ] && command -v curl >/dev/null 2>&1; then
    curl -fsS -H "Authorization: Bearer $GH_TOKEN" -H "Accept: application/vnd.github+json" \
      "https://api.github.com/$1" 2>/dev/null
  else
    return 3
  fi
}

GLAB=${MINIRUNNER_GLAB:-glab}
GITLAB_HOST_GIVEN=${GITLAB_HOST:-}
GITLAB_HOST=${GITLAB_HOST:-gitlab.com}

gl_api() {
  if command -v "$GLAB" >/dev/null 2>&1; then
    "$GLAB" api --hostname "$GITLAB_HOST" "$1" 2>/dev/null
  elif [ -n "${GITLAB_TOKEN:-}" ] && [ -n "$GITLAB_HOST_GIVEN" ] && command -v curl >/dev/null 2>&1; then
    curl -fsS -H "PRIVATE-TOKEN: $GITLAB_TOKEN" "https://$GITLAB_HOST/api/v4/$1" 2>/dev/null
  else
    return 3
  fi
}

# a project's runner list on stdin -> "instance" when an instance runner is enabled, "unknown" when unreadable
instance_runner() { "$PY" -c 'import json,sys
try:
    rows = json.load(sys.stdin)
    print("instance" if any(r.get("runner_type") == "instance_type" or r.get("is_shared") for r in rows) else "")
except Exception: print("unknown")'; }

check_gitlab() {
  project=$1
  id=$(printf %s "$project" | sed 's|/|%2F|g')
  if ! command -v "$GLAB" >/dev/null 2>&1 && [ -n "${GITLAB_TOKEN:-}" ] && [ -z "$GITLAB_HOST_GIVEN" ]; then
    echo "UNVERIFIED gitlab:$project: GITLAB_TOKEN is sent only to the host named in GITLAB_HOST, and it is not set (for gitlab.com, set GITLAB_HOST=gitlab.com)"
    worse 3; return
  fi
  body=$(gl_api "projects/$id")
  visibility=$(printf %s "$body" | field visibility)
  if [ -z "$visibility" ]; then
    echo "UNVERIFIED gitlab:$project: could not read the project (no glab login or GITLAB_TOKEN, no network, or no access)"
    worse 3; return
  fi
  note=
  case $(gl_api "projects/$id/runners?per_page=100" | instance_runner) in
    instance) note="; an instance runner is enabled here: it serves every project on $GITLAB_HOST, so make sure only people you trust can create projects there" ;;
    unknown) note="; the project's runners are not readable with this access (needs Maintainer)" ;;
  esac
  if [ "$visibility" = private ]; then echo "ok gitlab:$project: private$note"; return; fi
  parent=$(printf %s "$body" | "$PY" -c 'import json,sys
try: print(json.load(sys.stdin).get("ci_allow_fork_pipelines_to_run_in_parent_project"))
except Exception: print("")')
  case $parent in
    False) echo "ok gitlab:$project: $visibility, fork merge requests never run in this project$note" ;;
    True)
      echo "ok gitlab:$project: $visibility, a fork merge request runs here only when a project member starts it$note"
      echo "  stricter (project Maintainer): glab api --hostname $GITLAB_HOST -X PUT projects/$id -f ci_allow_fork_pipelines_to_run_in_parent_project=false" ;;
    *)
      echo "UNVERIFIED gitlab:$project: $visibility, and the fork pipeline setting is not readable (needs Maintainer)"
      worse 3 ;;
  esac
}

field() { "$PY" -c 'import json,sys
try: print(json.load(sys.stdin).get(sys.argv[1]) or "")
except Exception: pass' "$1"; }

if [ "$#" -eq 0 ]; then echo "usage: $0 OWNER/REPO | gitlab:GROUP/PROJECT ..." >&2; exit 2; fi
rc=0
worse() { if [ "$1" -eq 1 ] || [ "$rc" -eq 0 ]; then rc=$1; fi; }
for repo in "$@"; do
  case $repo in
    gitlab:*)
      project=${repo#gitlab:}
      case $project in
        /* | */ | *//* | *[!A-Za-z0-9._/-]*) echo "check-repo: not gitlab:GROUP/PROJECT: $repo" >&2; exit 2 ;;
        */*) check_gitlab "$project"; continue ;;
        *) echo "check-repo: not gitlab:GROUP/PROJECT: $repo" >&2; exit 2 ;;
      esac ;;
  esac
  case $repo in
    */*/* | /* | */ | *[!A-Za-z0-9._/-]*) echo "check-repo: not OWNER/REPO: $repo" >&2; exit 2 ;;
    */*) ;;
    *) echo "check-repo: not OWNER/REPO: $repo" >&2; exit 2 ;;
  esac
  visibility=$(api "repos/$repo" | field visibility)
  if [ -z "$visibility" ]; then
    echo "UNVERIFIED $repo: could not read the repository (no gh login or GH_TOKEN, no network, or no access)"
    worse 3; continue
  fi
  if [ "$visibility" != public ]; then echo "ok $repo: $visibility"; continue; fi
  policy=$(api "repos/$repo/actions/permissions/fork-pr-contributor-approval" | field approval_policy)
  if [ -z "$policy" ]; then
    echo "UNVERIFIED $repo: public, and the fork approval policy is not readable (needs repository admin read)"
    worse 3; continue
  fi
  if [ "$policy" = all_external_contributors ]; then
    echo "ok $repo: public, every fork pull request needs approval before its workflows run"
    continue
  fi
  echo "UNSAFE $repo: public, and fork pull requests can run without approval (policy: $policy)"
  echo "  fix (repository admin): Settings > Actions > General > Approval for running fork pull request"
  echo "  workflows from contributors > Require approval for all external contributors, or:"
  echo "  gh api -X PUT repos/$repo/actions/permissions/fork-pr-contributor-approval -f approval_policy=all_external_contributors"
  worse 1
done
exit "$rc"
