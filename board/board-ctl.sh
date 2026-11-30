#!/data/data/com.termux/files/usr/bin/sh
# board-ctl.sh start|stop|restart|status: runs the board server (server.py next to this script) in the background.
#
# - start refuses a second copy: the pidfile counts only while its pid is alive and is our server.py
#   (a stale pidfile after a reboot may point at an unrelated process);
# - the server starts under setsid, so it leads its own process group, and stop signals the whole group
#   (TERM, up to 10 s, then KILL), never just one pid;
# - a lock directory serialises concurrent calls (Termux:Boot and an SSH session at the same moment).
#
# Files, in MINIRUNNER_RUN (default $MINIRUNNER_HOME/run, MINIRUNNER_HOME default $HOME/mini-runner):
#   board.pid  pid of the server (the process group leader)
#   board.out  raw stdout/stderr of the process (crashes before logging starts), truncated on each start
#   board.log  written by server.py (source errors, tracebacks; rotates at 256 KB, one backup)
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
MINIRUNNER_HOME=${MINIRUNNER_HOME:-$HOME/mini-runner}
# shellcheck disable=SC1091
[ -f "$MINIRUNNER_HOME/mini-runner.env" ] && . "$MINIRUNNER_HOME/mini-runner.env"
RUN=${MINIRUNNER_RUN:-$MINIRUNNER_HOME/run}
PY=${MINIRUNNER_PYTHON:-python3}
PID=$RUN/board.pid; OUT=$RUN/board.out; LOCK=$RUN/board.lock; CTL=board-ctl
mkdir -p "$RUN"

alive() {
  [ -f "$PID" ] && p=$(cat "$PID") && [ -n "$p" ] || return 1
  alive_n=0
  while kill -0 "$p" 2>/dev/null; do
    alive_c=$(tr '\0' ' ' <"/proc/$p/cmdline" 2>/dev/null) # read once: it changes under us at each exec
    case $alive_c in
      *server.py*) return 0 ;;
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
    kill -s TERM -- "-$p" 2>/dev/null || kill -s TERM "$p" 2>/dev/null
    i=0; while kill -0 "$p" 2>/dev/null && [ "$i" -lt 10 ]; do sleep 1; i=$((i + 1)); done
    kill -s KILL -- "-$p" 2>/dev/null  # whatever is left in the group, children included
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
  if alive; then echo "board already running (pid $p)"; return 0; fi
  cd "$HERE" || exit 1
  MINIRUNNER_LOG=${MINIRUNNER_LOG:-$RUN/board.log} setsid nohup "$PY" server.py >"$OUT" 2>&1 </dev/null &
  echo $! >"$PID"
  started_wait
  echo "board started (pid $!)"
}

case "${1:-}" in
  start) take_lock; start ;;
  stop) take_lock; stop ;;
  restart) take_lock; stop; start ;;
  status) if alive; then echo "board running (pid $p)"; else echo "board stopped"; exit 1; fi ;;
  *) echo "usage: $0 start|stop|restart|status" >&2; exit 2 ;;
esac
