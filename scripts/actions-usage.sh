#!/bin/sh
# actions-usage.sh ACCOUNT [YYYY-MM] [OWNER/REPO ...]: what GitHub-hosted Actions cost you in one month.
#
#   ACCOUNT      user:NAME for a personal account, org:NAME for an organization
#   YYYY-MM      the month to report (default: the current month, which is still accruing)
#   OWNER/REPO   extra repositories for the artifact table (those in the usage report are always listed)
#
# Minutes: GitHub's billing usage report (GET /users/NAME/settings/billing/usage or
# GET /organizations/NAME/settings/billing/usage, with year and month), Actions rows counted in minutes,
# summed per repository and SKU. RATE is GitHub's price per minute; X_LINUX is that rate divided by the
# standard Linux rate found in the same report (MINIRUNNER_LINUX_RATE when the report has no such row).
# GROSS is the list price of the minutes, DISCOUNT the part your plan's included usage covered, NET what is
# billed. A line is BILLED when NET is above zero and "included" when the discount covers the gross.
# Rows of other units (artifact and cache storage) are counted but not shown.
#
# Artifacts: unexpired artifacts right now (count and bytes) per repository, from
# GET /repos/OWNER/REPO/actions/artifacts, 100 per page. This is current storage, not the month's bill.
#
# Reads only. Through `gh` (MINIRUNNER_GH overrides the binary) or GH_TOKEN with curl. Fine-grained token:
# "Plan" user permission (read) for user:, "Administration" organization permission (read) and an org
# admin for org:, and "Actions" repository permission (read) on each repository for the artifacts.
# Exit: 0 nothing billed, 1 at least one billed line, 2 usage, 3 could not read something.
set -u
GH=${MINIRUNNER_GH:-gh}
PY=${MINIRUNNER_PYTHON:-python3}
MAX_PAGES=${MINIRUNNER_MAX_PAGES:-100}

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

usage() { echo "usage: $0 user:NAME | org:NAME [YYYY-MM] [OWNER/REPO ...]   (--help for details)" >&2; exit 2; }

# billing usage JSON on stdin -> OK, then one tab-separated line per item:
#   M repo sku quantity pricePerUnit grossAmount discountAmount netAmount   (Actions, in minutes)
#   O                                                                        (any other Actions row)
# prints ERR instead when the body is not a usage report
usage_rows() { "$PY" -c 'import json,sys
try:
    items = json.load(sys.stdin)["usageItems"]
except Exception:
    print("ERR"); sys.exit(0)
print("OK")
for i in items:
    if str(i.get("product", "")).lower() != "actions":
        continue
    if not str(i.get("unitType", "")).lower().startswith("minute"):
        print("O"); continue
    repo = i.get("repositoryName") or "(no repository)"
    sku = str(i.get("sku", "")).strip().lower().replace(" ", "_") or "(no sku)"
    nums = [float(i.get(k) or 0) for k in ("quantity", "pricePerUnit", "grossAmount", "discountAmount", "netAmount")]
    print("\t".join(["M", repo, sku] + [repr(n) for n in nums]))'; }

# one page of the artifact list on stdin -> the number of artifacts on the page, then the size in bytes of
# each unexpired one; nothing when the body is not an artifact list
artifact_rows() { "$PY" -c 'import json,sys
try:
    rows = json.load(sys.stdin)["artifacts"]
except Exception:
    sys.exit(0)
print(len(rows))
for a in rows:
    if not a.get("expired"):
        print(int(a.get("size_in_bytes") or 0))'; }

# OWNER/REPO -> "COUNT BYTES" of its unexpired artifacts; fails when a page cannot be read
artifacts() {
  page=1 sizes=
  while :; do
    out=$(api "repos/$1/actions/artifacts?per_page=100&page=$page" | artifact_rows)
    n=$(printf '%s\n' "$out" | sed -n 1p)
    [ -n "$n" ] || return 1
    sizes="$sizes$(printf '%s\n' "$out" | sed 1d)
"
    [ "$n" -lt 100 ] && break
    [ "$page" -ge "$MAX_PAGES" ] && break
    page=$((page + 1))
  done
  printf '%s' "$sizes" | awk 'NF { c++; s += $1 } END { printf "%d %.0f\n", c, s }'
}

valid_repo() {
  case $1 in
    */*/* | /* | */ | *[!A-Za-z0-9._/-]*) return 1 ;;
    */*) return 0 ;;
    *) return 1 ;;
  esac
}

case ${1:-} in
  -h | --help) sed -n '2,/^set -u/p' "$0" | sed '$d; s/^# \{0,1\}//'; exit 0 ;;
  user:?*) kind=user name=${1#user:} path=users ;;
  org:?*) kind=org name=${1#org:} path=organizations ;;
  *) usage ;;
esac
case $name in *[!A-Za-z0-9-]*) echo "actions-usage: not a GitHub account name: $name" >&2; exit 2 ;; esac
shift
month=$(date +%Y-%m)
case ${1:-} in
  [0-9][0-9][0-9][0-9]-[0-9][0-9]) month=$1; shift ;;
esac
year=${month%-*}
mon=${month#*-}
mon=${mon#0}
case $mon in [1-9] | 1[0-2]) ;; *) echo "actions-usage: not a month: $month" >&2; exit 2 ;; esac
extra=
for repo in "$@"; do
  valid_repo "$repo" || { echo "actions-usage: not OWNER/REPO: $repo" >&2; exit 2; }
  extra="$extra $repo"
done

rc=0
worse() { if [ "$1" -eq 1 ] || [ "$rc" -eq 0 ]; then rc=$1; fi; }

rows=$(api "$path/$name/settings/billing/usage?year=$year&month=$mon" | usage_rows)
echo "Actions minutes, $kind:$name, $month (USD, from GitHub's billing usage report)"
if [ "$(printf '%s\n' "$rows" | sed -n 1p)" != OK ]; then
  echo "UNVERIFIED $kind:$name: could not read the billing usage report (no gh login or GH_TOKEN, no network,"
  echo "  a token without the billing permission, or an account without the enhanced billing platform)"
  worse 3
  rows=
fi

if [ -n "$rows" ]; then
  # repo sku minutes rate gross discount net, one line per repository and SKU
  groups=$(printf '%s\n' "$rows" | awk -F '\t' '
    $1 == "M" { k = $2 FS $3; q[k] += $4; r[k] = $5; g[k] += $6; d[k] += $7; n[k] += $8 }
    END { for (k in q) printf "%s\t%.0f\t%.6f\t%.6f\t%.6f\t%.6f\n", k, q[k], r[k], g[k], d[k], n[k] }' | sort)
  others=$(printf '%s\n' "$rows" | awk '$1 == "O"' | wc -l | tr -d ' ')
  base=$(printf '%s\n' "$groups" | awk -F '\t' '$2 == "actions_linux" && $4 > 0 { print $4; exit }')
  [ -n "$base" ] || base=${MINIRUNNER_LINUX_RATE:-}
  if [ -z "$groups" ]; then
    echo "No Actions minutes in this report."
  else
    printf '%s\n' "$groups" | awk -F '\t' -v base="$base" '
      function os(s) { return s ~ /macos/ ? "macOS" : s ~ /windows/ ? "Windows" : s ~ /linux/ ? "Linux" : "other" }
      BEGIN { e = 0.000001
        printf "%-32s %-22s %-7s %8s %7s %7s %10s %10s %10s  %s\n", "REPOSITORY", "SKU", "OS", "MINUTES",
          "RATE", "X_LINUX", "GROSS", "DISCOUNT", "NET", "STATUS" }
      { x = (base + 0 > 0) ? sprintf("%.1fx", $4 / base) : "-"
        if ($7 > e) { st = ($6 > e) ? "BILLED (part included)" : "BILLED"; nb++; tn += $7 }
        else if ($5 > e) { st = "included"; ni++ }
        else st = "no charge"
        tm += $3; tg += $5; td += $6
        printf "%-32s %-22s %-7s %8d %7.3f %7s %10.3f %10.3f %10.3f  %s\n", $1, $2, os($2), $3, $4, x, $5,
          $6, $7, st }
      END {
        printf "%-32s %-22s %-7s %8d %7s %7s %10.3f %10.3f %10.3f\n", "TOTAL", "", "", tm, "", "", tg, td, tn
        printf "Billed lines (NET above zero): %d, %.3f USD. Included lines (discount covers gross): %d.\n", nb, tn, ni }'
    if printf '%s\n' "$groups" | awk -F '\t' '$7 > 0.000001 { f = 1 } END { exit !f }'; then worse 1; fi
  fi
  [ "$others" -gt 0 ] && echo "Other Actions rows in the report (not minutes, e.g. storage): $others, not in this table."
fi

repos=$( { printf '%s\n' "$rows" | awk -F '\t' '$1 == "M" && $2 ~ /\// { print $2 }'; for r in $extra; do echo "$r"; done; } | sort -u)
echo
echo "Artifact storage now, unexpired artifacts per repository"
printf '%-32s %9s %15s %11s\n' REPOSITORY ARTIFACTS BYTES SIZE
for repo in $repos; do
  valid_repo "$repo" || continue
  if res=$(artifacts "$repo"); then
    printf '%s\n' "$res" | awk -v r="$repo" '{ b = $2; u = "B"; v = b
      if (b >= 1073741824) { v = b / 1073741824; u = "GiB" } else if (b >= 1048576) { v = b / 1048576; u = "MiB" }
      else if (b >= 1024) { v = b / 1024; u = "KiB" }
      printf "%-32s %9d %15.0f %7.1f %s\n", r, $1, b, v, u }'
  else
    echo "UNVERIFIED $repo: could not list its artifacts (needs Actions read on the repository)"
    worse 3
  fi
done
[ -n "$repos" ] || echo "(no repositories: none in the usage report and none given)"
exit "$rc"
