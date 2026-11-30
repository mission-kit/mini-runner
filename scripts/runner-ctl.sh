#!/data/data/com.termux/files/usr/bin/sh
# runner-ctl.sh start|stop|restart|status: the GitLab runner (shell executor) inside proot-distro.
#
# --isolated: CI jobs must not see the Termux filesystem (board tokens, sshd host keys, authorized_keys).
# Jobs run with the same Android uid as Termux, so the isolation is by path, not by permission:
# proot is not a security boundary. Only run code you trust, from private repos you control.
#
# Settings come from $MINIRUNNER_HOME/mini-runner.env (see mini-runner.env.example). Files, in MINIRUNNER_RUN
# (default $MINIRUNNER_HOME/run): runner.pid, runner.log.
set -u
MINIRUNNER_HOME=${MINIRUNNER_HOME:-$HOME/mini-runner}
# shellcheck disable=SC1091
[ -f "$MINIRUNNER_HOME/mini-runner.env" ] && . "$MINIRUNNER_HOME/mini-runner.env"
# a GITLAB_HOST set there without export must still reach check-repo.sh, which otherwise asks gitlab.com
[ -n "${GITLAB_HOST:-}" ] && export GITLAB_HOST
RUN=${MINIRUNNER_RUN:-$MINIRUNNER_HOME/run}
PROOT_DISTRO=${PROOT_DISTRO:-ubuntu}
GITLAB_RUNNER_BIN=${GITLAB_RUNNER_BIN:-/usr/local/bin/gitlab-runner}
GITLAB_RUNNER_CONFIG=${GITLAB_RUNNER_CONFIG:-/etc/gitlab-runner/config.toml}
GITLAB_RUNNER_WORKDIR=${GITLAB_RUNNER_WORKDIR:-/root}
PID=$RUN/runner.pid; LOG=$RUN/runner.log; LOCK=$RUN/runner.lock; CTL=runner-ctl
# GITLAB_RUNNER_PROJECTS ("group/project ...") names the projects this runner serves. start then asks
# check-repo.sh about each one and refuses when one is unsafe. The last good answer is kept in
# runner.checked, so a boot without network still starts a runner that passed before.
GITLAB_RUNNER_PROJECTS=${GITLAB_RUNNER_PROJECTS:-}
CHECK=${MINIRUNNER_CHECK_REPO:-$(dirname "$0")/check-repo.sh}
CHECKED=$RUN/runner.checked

# safe to start? 0 yes, 1 no (the reason is printed)
projects_safe() {
  if [ -z "$GITLAB_RUNNER_PROJECTS" ]; then
    echo "runner: no projects in GITLAB_RUNNER_PROJECTS, not checked (see README, Public repositories)"
    return 0
  fi
  targets=
  for pr in $GITLAB_RUNNER_PROJECTS; do targets="$targets gitlab:$pr"; done
  # shellcheck disable=SC2086
  out=$(sh "$CHECK" $targets 2>&1); crc=$?
  case $crc in
    0) echo "$GITLAB_RUNNER_PROJECTS" >"$CHECKED"; return 0 ;;
    1) rm -f "$CHECKED"; echo "$out"; echo "runner not started: a project is not safe for a self-hosted runner"; return 1 ;;
    *)
      if [ -f "$CHECKED" ] && [ "$(cat "$CHECKED")" = "$GITLAB_RUNNER_PROJECTS" ]; then
        echo "runner: could not re-check the projects now; they passed before, starting"; return 0
      fi
      echo "$out"; echo "runner not started: the projects were never verified (run scripts/check-repo.sh$targets)"; return 1 ;;
  esac
}
mkdir -p "$RUN"

# alive only if the pid is still our proot (a stale pidfile after a reboot may point elsewhere)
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

# setsid makes proot a group leader: signal the whole group, wait, then force
stop() {
  if alive; then
    kill -s TERM -- "-$p" 2>/dev/null
    i=0; while kill -0 "$p" 2>/dev/null && [ "$i" -lt 30 ]; do sleep 1; i=$((i + 1)); done
    kill -s KILL -- "-$p" 2>/dev/null
  fi
  rm -f "$PID"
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
  if alive; then echo "runner already running (pid $p)"; return 0; fi
  if ! projects_safe; then return 1; fi
  setsid nohup proot-distro login --isolated "$PROOT_DISTRO" -- "$GITLAB_RUNNER_BIN" run \
    --config "$GITLAB_RUNNER_CONFIG" --working-directory "$GITLAB_RUNNER_WORKDIR" \
    >"$LOG" 2>&1 </dev/null &
  echo $! >"$PID"
  started_wait
  echo "runner started (pid $!)"
}

case "${1:-}" in
  start) take_lock; start ;;
  stop) take_lock; stop ;;
  restart) take_lock; stop; start ;;
  status) if alive; then echo "runner running (pid $p)"; else echo "runner stopped"; exit 1; fi ;;
  *) echo "usage: $0 start|stop|restart|status" >&2; exit 2 ;;
esac
