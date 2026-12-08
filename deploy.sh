#!/usr/bin/env bash
# Safe deploy for Jarvis: test the new code on a spare port, then swap it in.
# If anything fails, the live server is left alone and the changes are rolled back (saved in git stash).
# Usage: sudo /opt/jarvis-mcp/deploy.sh "what changed"
set -uo pipefail
[ "$(id -u)" = 0 ] || exec sudo "$0" "$@"
cd /opt/jarvis-mcp
python3 tools/make_index.py >/dev/null 2>&1 || true
MSG="${1:-update}"
PORT=8799
CANDIDATE=0

fail() {
  echo "DEPLOY FAILED: $1"
  if [ "$CANDIDATE" = 1 ]; then
    echo "--- test copy log (last 12 lines) ---"
    journalctl -u jarvis-candidate -n 12 --no-pager -o cat 2>/dev/null | cut -c1-300
    systemctl stop jarvis-candidate 2>/dev/null
  fi
  if [ -n "$(git status --porcelain)" ]; then
    git stash push -u -q -m "failed deploy: $MSG ($(date '+%F %T'))" && \
      echo "Rolled back to the last good version. Changes saved: git -C /opt/jarvis-mcp stash list"
  fi
  echo "Live Jarvis was not touched."
  exit 1
}

# 1. Syntax check every Python file
for f in $(git ls-files -co --exclude-standard '*.py'); do
  [ -f "$f" ] || continue  # deleted but still tracked (e.g. an approved plugin moved out of pending/)
  venv/bin/python -c "import ast,sys; ast.parse(open(sys.argv[1]).read())" "$f" 2>/tmp/jarvis-syntax.err \
    || fail "syntax error in $f: $(tail -n 2 /tmp/jarvis-syntax.err)"
done

# 2. Start a test copy on a spare port
systemctl stop jarvis-candidate 2>/dev/null; systemctl reset-failed jarvis-candidate 2>/dev/null
printf 'JARVIS_PORT=%s\nJARVIS_HOSTS=127.0.0.1:*,localhost:*\n' "$PORT" > /run/jarvis-candidate.env
systemd-run --quiet --unit=jarvis-candidate -p User=jarvis -p WorkingDirectory=/home/jarvis/work \
  -p EnvironmentFile=/etc/jarvis-mcp.env -p EnvironmentFile=/run/jarvis-candidate.env \
  /opt/jarvis-mcp/venv/bin/python /opt/jarvis-mcp/server.py || fail "could not start the test copy"
CANDIDATE=1

# 3. Smoke test it
venv/bin/python /opt/jarvis-mcp/smoke_test.py "$PORT" || fail "smoke test failed"
systemctl stop jarvis-candidate 2>/dev/null
CANDIDATE=0

# 4. Passed: commit and swap in
git add -A
git commit -q -m "$MSG" && echo "committed: $MSG" || echo "nothing new to commit"
# Offsite copy: a failed push never blocks the deploy
timeout 30 git push -q origin HEAD:main >/dev/null 2>&1 && echo "pushed to GitHub" || echo "GitHub push failed (deploy continues; check the deploy key)"
# Don't cut off a running free_task job: wait up to 150s until the newest START has its END.
# A START with no log activity for 15 min is a crashed job and is ignored.
LOG=/home/jarvis/jarvis/logs/free_task.log
for i in $(seq 1 30); do
    last=$(grep -hoE '\] (START|END) ' "$LOG" 2>/dev/null | tail -1)
    age=$(( $(date +%s) - $(stat -c %Y "$LOG" 2>/dev/null || echo 0) ))
    [[ "$last" == *START* && $age -lt 900 ]] || break
    [ "$i" = 1 ] && echo "waiting for the running free_task job to finish..."
    [ "$i" = 30 ] && echo "job still running after 150s; restarting anyway"
    sleep 5
done
systemd-run --quiet --on-active=3 --unit="jarvis-restart-$(date +%s)" systemctl restart jarvis-mcp.service
echo "DEPLOYED: tests passed, Jarvis restarting in 3s."
