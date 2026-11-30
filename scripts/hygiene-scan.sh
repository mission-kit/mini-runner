#!/usr/bin/env bash
# hygiene-scan.sh [DIR]: fails when the tree holds something a public repo must not ship.
# hygiene-scan.sh --history [DIR]: runs the secret rule over every commit reachable from any ref.
#
# Rules (text files only, .git skipped, whether it is a directory or a worktree's .git file):
#   secret   GitHub, GitLab, Tailscale, Slack and AWS token shapes and private key headers. GitLab: the
#            documented token prefixes (personal/project/group, OAuth app secret, deploy, runner, CI/CD job,
#            trigger, feed, incoming mail, agent, workspace, SCIM, feature flags client) and the legacy
#            runner registration token prefix. Tailscale: every key type (auth, api, client, scim, webhook).
#   email    e-mail addresses, except example.com/.org/.net and noreply addresses
#   ipv4     IPv4 addresses, except 127.0.0.1, 0.0.0.0, the documentation ranges 192.0.2.0/24,
#            198.51.100.0/24, 203.0.113.0/24 and 100.64.x.x examples
#   path     personal home paths (/home/<name>, /Users/<name>)
#   deny     every line of the file named by HYGIENE_DENYLIST (case-insensitive, literal), so you can
#            check for your real host, account and project names without committing them
#
# Findings print as path:line [rule]; the matched text is never printed, so a leaked token does not end
# up in a CI log. Exit status: 0 clean, 1 findings, 2 usage or git error.
#
# --history reads the lines each commit adds (git rev-list --all: every branch, tag and remote-tracking
# ref, so a fetch-depth: 0 clone covers everything that was pushed). Merge commits are read as a combined
# diff, so only content the merge itself introduced is checked again. It prints <commit> [secret] <count>
# per commit with findings: never the match and never the file content. A secret added in one commit and
# deleted in the next is still reported, because it stays in history until the history is rewritten.
set -uo pipefail

SECRET_RE='(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}|(glpat|glrtr?|glptt|gldt|glcbt|glft|gloas|glimt|glagent|glsoat|glffct|glwt)-[A-Za-z0-9_-]{20,}|GR1348941[A-Za-z0-9_-]{20,}|tskey-[A-Za-z0-9-]{16,}|xox[abposr]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|-----BEGIN[A-Z ]*PRIVATE KEY'

history=0
if [ "${1:-}" = "--history" ]; then
  history=1
  shift
fi
ROOT=${1:-$(cd "$(dirname "$0")/.." && pwd)}
found=0

report() { # rule, then "path:line:match" lines on stdin, filtered by an optional allow regex on the match
  local rule=$1 allow=${2:-} line m
  while IFS= read -r line; do
    m=${line#*:*:}
    if [ -n "$allow" ] && printf '%s\n' "$m" | grep -qE "$allow"; then continue; fi
    printf '%s [%s]\n' "${line%%:*}:$(printf '%s' "${line#*:}" | cut -d: -f1)" "$rule"
    found=1
  done
}

scan() { # rule, extended regex, optional allow regex
  report "$1" "${3:-}" < <(grep -rnIoE --exclude-dir=.git --exclude=.git -e "$2" "$ROOT" 2>/dev/null)
}

scan_history() { # secret rule over the lines every commit adds; prints <commit> [secret] <count>
  local git_dir shallow shas sha n
  if ! git_dir=$(git -C "$ROOT" rev-parse --git-dir 2>/dev/null) || [ -z "$git_dir" ]; then
    echo "hygiene-scan: --history needs a git repository, $ROOT is not one" >&2
    exit 2
  fi
  shallow=$(git -C "$ROOT" rev-parse --is-shallow-repository 2>/dev/null) || shallow=unknown
  if [ "$shallow" != false ]; then
    echo "hygiene-scan: --history needs the full history (shallow clone; use fetch-depth: 0)" >&2
    exit 2
  fi
  if ! shas=$(git -C "$ROOT" rev-list --all); then
    echo "hygiene-scan: git rev-list failed" >&2
    exit 2
  fi
  hist_diff=$(mktemp)
  trap 'rm -f "$hist_diff"' EXIT
  for sha in $shas; do
    if ! git -C "$ROOT" show --format= --cc -p -U0 --no-color --no-ext-diff --no-textconv "$sha" > "$hist_diff"; then
      echo "hygiene-scan: git show failed for $sha" >&2
      exit 2
    fi
    # Added lines carry a + in the prefix columns (one column, or one per parent in a merge's combined
    # diff). grep -a: a stray byte must not turn the diff into "binary" and hide it.
    n=$(tr -d '\000' < "$hist_diff" | LC_ALL=C grep -aE '^[ +]*\+' | LC_ALL=C grep -acE -e "$SECRET_RE")
    case "$n" in
      ''|*[!0-9]*) echo "hygiene-scan: grep failed on $sha" >&2; exit 2 ;;
      0) ;;
      *) printf '%s [secret] %s\n' "$sha" "$n"; found=1 ;;
    esac
  done
}

if [ "$history" -eq 1 ]; then
  scan_history
  if [ "$found" -ne 0 ]; then
    echo "hygiene-scan: secrets in history above; rotate them, then rewrite the history" >&2
    exit 1
  fi
  echo "hygiene-scan: history clean"
  exit 0
fi

scan secret "$SECRET_RE"
scan email '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}' \
  '(@([A-Za-z0-9-]+\.)*example\.(com|org|net)$|noreply)'
# ipv4: take every whole run of dotted numbers, then let through the allowed addresses and anything that
# can't be an address (more than four parts, or a part longer than three digits, e.g. version strings).
scan ipv4 '[0-9]+(\.[0-9]+){3,}' \
  '^(127\.0\.0\.1|0\.0\.0\.0|192\.0\.2\.[0-9]{1,3}|198\.51\.100\.[0-9]{1,3}|203\.0\.113\.[0-9]{1,3}|100\.64\.[0-9]{1,3}\.[0-9]{1,3})$|^[0-9]+(\.[0-9]+){4,}$|[0-9]{4,}'
scan path '(^|[^A-Za-z0-9._/-])/(home|Users)/[A-Za-z0-9._-]+'

if [ -n "${HYGIENE_DENYLIST:-}" ]; then
  if [ ! -r "$HYGIENE_DENYLIST" ]; then
    echo "hygiene-scan: HYGIENE_DENYLIST=$HYGIENE_DENYLIST is not readable" >&2
    exit 2
  fi
  terms=$(mktemp)
  trap 'rm -f "$terms"' EXIT
  grep -v '^[[:space:]]*$' "$HYGIENE_DENYLIST" > "$terms" || true
  if [ -s "$terms" ]; then
    report deny < <(grep -rnIiF --exclude-dir=.git --exclude=.git -f "$terms" "$ROOT" 2>/dev/null)
  fi
fi

if [ "$found" -ne 0 ]; then
  echo "hygiene-scan: findings above; fix them before pushing" >&2
  exit 1
fi
echo "hygiene-scan: clean"
