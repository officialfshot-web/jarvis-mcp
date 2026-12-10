"""Nightly self-test: each free model, Ollama, services, PC tunnel. Problems go to the inbox."""
import subprocess, time, sys
sys.path.insert(0, "/opt/jarvis-mcp")
import free_task as ft
bad = []
for name, fn in ft.PROVIDERS.items():
    try:
        text, _, _ = fn([{"role": "user", "content": 'Reply only JSON {"ok":true}'}], 90)
        if "ok" not in text: bad.append(f"{name}: odd reply")
    except Exception as e:
        bad.append(f"{name}: {str(e)[:80]}")
for svc in ("jarvis-mcp", "jarvis-hud", "cloudflared", "ollama"):
    if subprocess.run(["systemctl", "is-active", "-q", svc]).returncode:
        subprocess.run(["sudo", "-n", "systemctl", "restart", svc]); time.sleep(5)
        bad.append(f"service {svc} was down, " + ("auto-restarted OK" if not subprocess.run(["systemctl", "is-active", "-q", svc]).returncode else "restart FAILED"))
# run as jarvis so the DB's WAL files never become root-owned; also writes data/backup/jarvis.db for the nightly backup
r = subprocess.run(["runuser", "-u", "jarvis", "--", "/opt/jarvis-mcp/venv/bin/python", "/opt/jarvis-mcp/tasks.py", "selftest"],
                   capture_output=True, text=True, timeout=120)
if r.returncode or r.stdout.strip() != "tasks selftest OK": bad.append("tasks: " + (r.stdout + r.stderr).strip()[-200:])
r = subprocess.run(["/opt/jarvis-mcp/venv/bin/python", "/opt/jarvis-mcp/recipematch.py"], capture_output=True, text=True, timeout=60)
if r.returncode: bad.append("recipe math: " + (r.stdout + r.stderr).strip()[-200:])
if subprocess.run(["bash", "-c", "timeout 5 bash -c '</dev/tcp/127.0.0.1/8766'"]).returncode: bad.append("PC tunnel (8766) closed")
# the Victus is a laptop and often off: its tunnel is noted in the log line, not reported as a problem
victus = "closed" if subprocess.run(["bash", "-c", "timeout 5 bash -c '</dev/tcp/127.0.0.1/8767'"]).returncode else "up"
line = f"- {time.strftime('%F %H:%M')} selftest: " + ("all OK" if not bad else "PROBLEMS: " + "; ".join(bad)) + f" (victus tunnel 8767 {victus})"
open("/home/jarvis/work/data/selftest.log", "a").write(line + "\n")
if bad: open("/home/jarvis/work/data/jarvis_inbox.md", "a").write(line + "\n")
print(line)
