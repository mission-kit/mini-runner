#!/data/data/com.termux/files/usr/bin/sh
# clean-workdirs.sh [--days N] [--apply]: prune GitHub Actions (_work) and GitLab (builds) work directories
# that nothing was written to in N days (default 7).
#
# Dry run is the default: prints each candidate directory path and size without deleting anything unless
# --apply is given. Refuses to run while a runner started by runner-ctl.sh or gh-runners-ctl.sh is up, or
# while one of their locks is held. It cannot see runners started any other way (a systemd or launchd
# service on a Linux or macOS host): stop those first. Exits 1 when a directory could not be removed.
set -u

MINIRUNNER_HOME=${MINIRUNNER_HOME:-$HOME/mini-runner}
# shellcheck disable=SC1091
[ -f "$MINIRUNNER_HOME/mini-runner.env" ] && . "$MINIRUNNER_HOME/mini-runner.env"
RUN=${MINIRUNNER_RUN:-$MINIRUNNER_HOME/run}
PROOT_DISTRO=${PROOT_DISTRO:-ubuntu}
GITLAB_RUNNER_WORKDIR=${GITLAB_RUNNER_WORKDIR:-/root}
GH_RUNNER_ROOT=${GH_RUNNER_ROOT:-/root}

if [ -z "${MINIRUNNER_ROOTFS+x}" ]; then
  if [ -n "${PREFIX:-}" ] && [ -d "$PREFIX/var/lib/proot-distro/installed-rootfs/$PROOT_DISTRO" ]; then
    MINIRUNNER_ROOTFS=$PREFIX/var/lib/proot-distro/installed-rootfs/$PROOT_DISTRO
  else
    MINIRUNNER_ROOTFS=
  fi
fi

DAYS=${CLEAN_WORKDIRS_DAYS:-7}
APPLY=0

usage() {
  echo "usage: $0 [--days N] [--apply]" >&2
  exit 2
}

if [ "${1:-}" = "--_recheck" ]; then
  RECHECK_ONLY=1
  shift
else
  RECHECK_ONLY=0
fi

while [ $# -gt 0 ]; do
  case "$1" in
    --apply)
      APPLY=1
      shift
      ;;
    --days)
      [ $# -ge 2 ] || usage
      DAYS=$2
      shift 2
      ;;
    --days=*)
      DAYS=${1#*=}
      shift
      ;;
    -h | --help)
      usage
      ;;
    *)
      usage
      ;;
  esac
done

case $DAYS in
  '' | *[!0-9]*)
    echo "clean_workdirs: --days must be a non-negative integer" >&2
    exit 2
    ;;
esac

pid_alive() {
  pid_file=$1
  [ -f "$pid_file" ] && p=$(cat "$pid_file" 2>/dev/null) && [ -n "$p" ] || return 1
  case $p in '' | *[!0-9]*) return 1 ;; esac
  if [ -r "/proc/$p/cmdline" ]; then
    alive_c=$(tr '\0' ' ' <"/proc/$p/cmdline" 2>/dev/null)
    case $alive_c in
      *proot* | *Runner.Worker*) return 0 ;;
      *[!\ ]*) return 1 ;;
    esac
  fi
  kill -0 "$p" 2>/dev/null
}

LOCK_ORPHAN_MIN=10

proc_start() {
  lock_s=$(cat "/proc/$1/stat" 2>/dev/null) || return 0
  lock_s=${lock_s##*) }
  # shellcheck disable=SC2086
  set -- $lock_s
  [ "$1" = Z ] || [ $# -lt 20 ] || echo "${20}"
}

lock_held() {
  lock_dir=$1
  [ -d "$lock_dir" ] || return 1
  lock_pid=; lock_start=
  { read -r lock_pid lock_start <"$lock_dir/pid"; } 2>/dev/null
  case $lock_pid in
    '' | *[!0-9]*)
      [ -z "$(find "$lock_dir" -maxdepth 0 -mmin +"$LOCK_ORPHAN_MIN" 2>/dev/null)" ]
      return
      ;;
  esac
  kill -0 "$lock_pid" 2>/dev/null || [ -d "/proc/$lock_pid" ] || return 1
  if [ -n "$lock_start" ] && [ -r "/proc/$lock_pid/stat" ]; then
    [ "$(proc_start "$lock_pid")" = "$lock_start" ]
    return
  fi
  return 0
}

check_no_job_running() {
  for pf in "$RUN/runner.pid" "$RUN"/gh-*.pid; do
    if pid_alive "$pf"; then
      echo "clean_workdirs: refusing to run while a runner is up ($pf); stop the runners first" >&2
      exit 1
    fi
  done
  for lk in "$RUN/runner.lock" "$RUN/gh-runners.lock"; do
    if lock_held "$lk"; then
      echo "clean_workdirs: refusing to run while lock is held ($lk)" >&2
      exit 1
    fi
  done
}

check_no_job_running
if [ "$RECHECK_ONLY" -eq 1 ]; then
  exit 0
fi

roots=""
for base in "$MINIRUNNER_ROOTFS$GH_RUNNER_ROOT"/actions-runner*/_work "$MINIRUNNER_ROOTFS$GITLAB_RUNNER_WORKDIR/builds"; do
  [ -d "$base" ] && roots="$roots
$base"
done

if [ -z "$roots" ]; then
  echo "clean_workdirs: no runner work directories found"
  exit 0
fi

marker_file=$(mktemp 2>/dev/null || printf '%s/clean-workdirs.%s' "${TMPDIR:-/tmp}" "$$")
rm -f "$marker_file" "$marker_file.failed"

export APPLY DAYS RUN MINIRUNNER_HOME MINIRUNNER_ROOTFS GH_RUNNER_ROOT GITLAB_RUNNER_WORKDIR PROOT_DISTRO

IFS='
'
for base in $roots; do
  find "$base" -mindepth 1 -maxdepth 1 -type d ! -name '_*' -mtime +"$DAYS" -exec sh -c '
    set -u
    marker=$1
    self_script=$2
    shift 2
    for entry in "$@"; do
      # A runner writes inside its work dir (_work/REPO/REPO), so the top directory keeps an old mtime while
      # the repository is built every day: skip any directory with something modified in the last N days.
      if [ "$DAYS" -gt 0 ] && [ -n "$(find "$entry" -mtime -"$DAYS" -print 2>/dev/null | head -n 1)" ]; then
        continue
      fi
      : > "$marker"
      if ! sh "$self_script" --_recheck; then
        exit 1
      fi
      size=$(du -sh "$entry" 2>/dev/null | awk "{print \$1}")
      size=${size:-0}
      if [ "$APPLY" -eq 1 ]; then
        # rm -rf fails inside a read-only subdirectory (a Go module cache, for example): report it once.
        if rm -rf -- "$entry" 2>/dev/null && [ ! -e "$entry" ]; then
          echo "removed $size $entry"
        else
          echo "clean_workdirs: could not remove $entry; what is left stays in place" >&2
          : > "$marker.failed"
        fi
      else
        echo "would remove $size $entry"
      fi
    done
  ' sh "$marker_file" "$0" {} + || {
    rc=$?
    rm -f "$marker_file" "$marker_file.failed"
    exit "$rc"
  }
done
unset IFS

if [ ! -f "$marker_file" ]; then
  echo "clean_workdirs: no work dir left untouched for $DAYS days"
fi
rc=0
[ -f "$marker_file.failed" ] && rc=1
rm -f "$marker_file" "$marker_file.failed"
exit "$rc"