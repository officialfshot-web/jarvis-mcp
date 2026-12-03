#!/bin/bash
# Every 5 min: healthy -> snapshot code as last-good; down -> restart, then roll back to last-good if still down.
D=/opt/jarvis-mcp; G=/var/lib/jarvis/lastgood; INBOX=/home/jarvis/work/data/jarvis_inbox.md
ok(){ systemctl is-active -q jarvis-mcp && sleep 2 && systemctl is-active -q jarvis-mcp; }
if ok; then
  cd $D && $D/venv/bin/python -m py_compile *.py && cp $D/*.py $G/ 2>/dev/null; exit 0
fi
systemctl restart jarvis-mcp; sleep 8; ok && { echo "- $(date '+%F %H:%M') watchdog: jarvis-mcp was down, restart fixed it" >> $INBOX; exit 0; }
ls $G/*.py >/dev/null 2>&1 || exit 1
mkdir -p $D/rollback-$(date +%s) && cp $D/*.py $D/rollback-$(date +%s)/ 2>/dev/null; cp $G/*.py $D/
systemctl restart jarvis-mcp; sleep 8
if ok; then echo "- $(date '+%F %H:%M') watchdog: jarvis-mcp crashed, ROLLED BACK to last good code (broken copy in rollback-*)" >> $INBOX
else echo "- $(date '+%F %H:%M') watchdog: jarvis-mcp DOWN even after rollback - needs Claude" >> $INBOX; fi
chown jarvis $INBOX
