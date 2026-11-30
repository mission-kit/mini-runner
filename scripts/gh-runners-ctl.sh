#!/data/data/com.termux/files/usr/bin/sh
# gh-runners-ctl.sh start|stop|restart|status: GitHub Actions self-hosted runners (linux-arm64) in proot-distro.
#
# One actions-runner checkout and one process per repo, at $GH_RUNNER_ROOT/actions-runner-<id> inside proot.
# GH_RUNNER_IDS lists the ids (space-separated), set in $MINIRUNNER_HOME/mini-runner.env. An id may hold
# letters, digits, '.', '_' and '-' only: it ends up in file names and inside the single-quoted bash -c
# command of start, so any other character is refused before anything runs.
# --isolated: jobs must not see the Termux filesystem (see runner-ctl.sh). RUNNER_ALLOW_RUNASROOT=1 because
# the proot user is "root". Files, in MINIRUNNER_RUN (default $MINIRUNNER_HOME/run): gh-<id>.pid, gh-<id>.log.
#
# GH_RUNNER_REPOS ("id=owner/repo ...") names the repository each runner serves. start then asks
# check-repo.sh whether that repository is safe (private, or public with fork approval required) and
# refuses an unsafe one. The last good answer is kept in gh-<id>.checked, so a boot without network still
# starts a runner that passed before. An id without a repository is started unchecked, with a warning.
set -u
MINIRUNNER_HOME=${MINIRUNNER_HOME:-$HOME/mini-runner}
# shellcheck disable=SC1091
[ -f "$MINIRUNNER_HOME/mini-runner.env" ] && . "$MINIRUNNER_HOME/mini-runner.env"
RUN=${MINIRUNNER_RUN:-$MINIRUNNER_HOME/run}
PROOT_DISTRO=${PROOT_DISTRO:-ubuntu}
GH_RUNNER_ROOT=${GH_RUNNER_ROOT:-/root}
GH_RUNNER_IDS=${GH_RUNNER_IDS:-}
GH_RUNNER_REPOS=${GH_RUNNER_REPOS:-}
CHECK=${MINIRUNNER_CHECK_REPO:-$(dirname "$0")/check-repo.sh}
LOCK=$RUN/gh-runners.lock; CTL=gh-runners-ctl
mkdir -p "$RUN"

alive() {
  [ -f "$PID" ] && p=$(cat "$PID") && [ -n "$p" ] || return 1
  alive_n=0
  while kill -0 "$p" 2>/dev/null; do
    alive_c=$(tr '\0' ' ' <"/proc/$p/cmdline" 2>/dev/null) # read once: it changes under us at each exec
    case $alive_c in
      *proot*) return 0 ;;
      *[!\ ]*) return 1 ;;
    esac
    # An empty command line is a process in the middle of an exec (setsid execs nohup, which execs the
    # program; the kernel shows no arguments until the new program is mapped): look again, for up to a
    # second, before taking the pidfile for someone else's.
    [ "$alive_n" -lt 20 ] || return 1
    sleep 0.05 2>/dev/null || sleep 1
    alive_n=$((alive_n + 1))
  done
  return 1
}

# --- lock: the same text in scripts/gh-runners-ctl.sh, scripts/runner-ctl.sh and board/board-ctl.sh ---
# Serialises start/stop/restart (Termux:Boot and an SSH session at the same moment). The lock is the
# directory $LOCK with the file $LOCK/pid in it, "<pid> <start>" of the holder, <start> being field 22 of
# /proc/<pid>/stat (when that process started, in clock ticks since boot). A call holds the lock when it
# creates $LOCK and then creates $LOCK/pid itself under noclobber (set -C: the shell opens the file with
# O_EXCL, so of several calls exactly one creates it). The exit status of mkdir alone does not decide:
# uutils mkdir, the default mkdir on Ubuntu 26.04, also reports success to a call whose directory another
# call created a moment before. A call that loses leaves the directory alone: it is the winner's.
# The lock is stale only when its holder is gone: the pid is dead, or now belongs to a process with another
# start time (pids are reused, after a reboot above all, and the lock directory survives one). A restart
# holds it for as long as it takes.
# With no readable pid (the holder died between mkdir and writing it, or an older version of these
# scripts, which wrote none, holds it), the lock is stale once find -mmin +LOCK_ORPHAN_MIN matches it
# (GNU find counts whole minutes: from 11 minutes old; the old one-minute rule fired at 2). Those
# older versions held it for a whole restart: up to 30 s per runner to stop it, plus a check-repo.sh call
# per runner, which has no timeout of its own. Ten minutes covers a restart of several runners over a
# slow link; eleven is the longest such a leftover can block the scripts.
# A stale lock is removed only under a second lock, $LOCK.reclaim, taken the same way, after checking again
# inside it: two callers that both saw it stale would otherwise both remove it, the second one removing the
# lock the first had just taken. $LOCK.reclaim is held for milliseconds; one that find -mmin +1 matches was
# left by a call killed while reclaiming (empty when an older version left it), and is removed.
# Both are released file first, then directory, never recursively: a call that created its pid file in a
# directory being released keeps it, and the rmdir fails.
# Residual risks: two callers removing such a leftover $LOCK.reclaim in the same instant can both
# reclaim. After a reboot, a process that gets the old holder's pid and started in the same clock tick
# since boot passes for the holder; calls then fail with "another call holds" until $LOCK is removed.
LOCK_ORPHAN_MIN=10

# start time of process $1 (field 22 of /proc/$1/stat), empty when unknown or a zombie (dead, not reaped)
proc_start() {
  lock_s=$(cat "/proc/$1/stat" 2>/dev/null) || return 0
  lock_s=${lock_s##*) } # the command name (field 2) may hold spaces and parentheses
  # shellcheck disable=SC2086
  set -- $lock_s
  [ "$1" = Z ] || [ $# -lt 20 ] || echo "${20}"
}

# is $LOCK stale? Anything unclear counts as held: a wrong "held" costs one call, a wrong "stale" two
# copies of a runner.
lock_stale() {
  lock_pid=; lock_start=
  { read -r lock_pid lock_start <"$LOCK/pid"; } 2>/dev/null
  case $lock_pid in
    '' | *[!0-9]*) [ -n "$(find "$LOCK" -maxdepth 0 -mmin +"$LOCK_ORPHAN_MIN" 2>/dev/null)" ]; return ;;
  esac
  kill -0 "$lock_pid" 2>/dev/null || [ -d "/proc/$lock_pid" ] || return 0
  [ -n "$lock_start" ] && [ "$(proc_start "$lock_pid")" != "$lock_start" ]
}

# take directory $1: create it, then $1/pid under noclobber; true only for the call that created $1/pid
lock_make() {
  mkdir "$1" 2>/dev/null && (set -C; echo "$LOCK_ME" >"$1/pid") 2>/dev/null
}

# release directory $1: its pid file, then the directory itself, and only if it is still empty
lock_free() {
  rm -f "$1/pid" && rmdir "$1" 2>/dev/null
}

take_lock() {
  LOCK_ME="$$ $(proc_start $$)"
  i=0
  until lock_make "$LOCK"; do
    if lock_stale; then
      if lock_make "$LOCK.reclaim"; then
        # nobody else removes $LOCK while $LOCK.reclaim is ours, so this second look is final
        if lock_stale; then rm -rf "$LOCK"; fi
        lock_free "$LOCK.reclaim"
        [ -d "$LOCK" ] || continue
      elif [ -n "$(find "$LOCK.reclaim" -maxdepth 0 -mmin +1 2>/dev/null)" ]; then
        lock_free "$LOCK.reclaim" && continue
      fi
    fi
    i=$((i + 1))
    if [ "$i" -ge 30 ]; then echo "$CTL: another call holds $LOCK" >&2; exit 1; fi
    sleep 1
  done
  trap drop_lock EXIT
  trap 'exit 1' INT TERM HUP
}

# release $LOCK, only while it is still ours
drop_lock() {
  [ "$(cat "$LOCK/pid" 2>/dev/null)" = "$LOCK_ME" ] && lock_free "$LOCK"
}
# --- end lock ---

stop() {
  if alive; then
    kill -s TERM -- "-$p" 2>/dev/null
    i=0; while kill -0 "$p" 2>/dev/null && [ "$i" -lt 30 ]; do sleep 1; i=$((i + 1)); done
    kill -s KILL -- "-$p" 2>/dev/null
  fi
  rm -f "$PID"
}

repo_of() {
  for pair in $GH_RUNNER_REPOS; do
    case $pair in "$1="*) echo "${pair#*=}"; return 0 ;; esac
  done
  return 1
}

# safe to start gh-$d? 0 yes, 1 no (the reason is printed)
repo_safe() {
  if ! repo=$(repo_of "$d"); then
    echo "gh-$d: no repository in GH_RUNNER_REPOS, not checked (public repos need fork approval, see README)"
    return 0
  fi
  out=$(sh "$CHECK" "$repo" 2>&1); crc=$?
  case $crc in
    0) echo "$repo" >"$CHECKED"; return 0 ;;
    1) rm -f "$CHECKED"; echo "$out"; echo "gh-$d not started: $repo is not safe for a self-hosted runner"; return 1 ;;
    *)
      if [ -f "$CHECKED" ] && [ "$(cat "$CHECKED")" = "$repo" ]; then
        echo "gh-$d: could not re-check $repo now; it passed before, starting"; return 0
      fi
      echo "$out"; echo "gh-$d not started: $repo was never verified (run scripts/check-repo.sh $repo)"; return 1 ;;
  esac
}

# Wait (up to 5 s) until the process just started reads as ours to alive(), so the lock is still held
# then. Until the fork execs, its command line is still this script's, and a call taking the lock in that
# moment would find the new pidfile not ours and start a second copy. Returns early if the process died.
started_wait() {
  i=0
  while ! alive && kill -0 "$!" 2>/dev/null && [ "$i" -lt 50 ]; do
    sleep 0.1 2>/dev/null || sleep 1
    i=$((i + 1))
  done
}

start() {
  if alive; then echo "gh-$d already running (pid $p)"; return 0; fi
  if ! repo_safe; then rc=1; return 1; fi
  setsid nohup proot-distro login --isolated "$PROOT_DISTRO" -- /bin/bash -c \
    "cd '$GH_RUNNER_ROOT/actions-runner-$d' && RUNNER_ALLOW_RUNASROOT=1 exec ./run.sh" >"$LOG" 2>&1 </dev/null &
  echo $! >"$PID"
  started_wait
  echo "gh-$d started (pid $!)"
}

case "${1:-}" in
  start | stop | restart | status) ;;
  *) echo "usage: $0 start|stop|restart|status" >&2; exit 2 ;;
esac
if [ -z "$GH_RUNNER_IDS" ]; then
  echo "gh-runners-ctl: GH_RUNNER_IDS is empty (set it in $MINIRUNNER_HOME/mini-runner.env); nothing to do"
  exit 0
fi
# Ids (and GH_RUNNER_ROOT) are checked once, for every command, before the lock and before any runner is
# touched. set -f: the list is split on spaces, never expanded as a glob (an id "*" stays "*").
set -f
for d in $GH_RUNNER_IDS; do
  case $d in
    *[!ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-]*)
      printf '%s\n' "gh-runners-ctl: GH_RUNNER_IDS entry \"$d\" is not a valid id (letters, digits, '.', '_' and '-' only); nothing done" >&2
      exit 2 ;;
  esac
done
case $GH_RUNNER_ROOT in
  *\'*) printf '%s\n' "gh-runners-ctl: GH_RUNNER_ROOT must not contain a single quote; nothing done" >&2; exit 2 ;;
esac
[ "$1" = status ] || take_lock
rc=0
for d in $GH_RUNNER_IDS; do
  PID=$RUN/gh-$d.pid; LOG=$RUN/gh-$d.log; CHECKED=$RUN/gh-$d.checked
  case "$1" in
    start) start ;;
    stop) stop ;;
    restart) stop; start ;;
    status) if alive; then echo "gh-$d running (pid $p)"; else echo "gh-$d stopped"; rc=1; fi ;;
  esac
done
exit "$rc"
