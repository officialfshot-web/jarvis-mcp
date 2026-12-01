"""Lean tools: do whole jobs on the PC with minimal output, so Claude spends almost no usage."""
import json, os, re, urllib.request, urllib.error
from pathlib import Path

KILL = Path("/var/lib/jarvis/killswitch")
WORKER = r"$env:USERPROFILE\jarvis-worker"


def _ps(command: str, timeout: int) -> dict:
    if KILL.exists():
        return {"error": "kill switch engaged"}
    req = urllib.request.Request(
        "http://127.0.0.1:8766/run",
        data=json.dumps({"command": command, "timeout": timeout}).encode(),
        headers={"Host": "localhost:8766", "Authorization": f"Bearer {os.environ.get('JARVIS_PC_TOKEN', '')}",
                 "Content-Type": "application/json"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout + 15) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return {"error": f"HTTP {e.code}"}
    except OSError as e:
        return {"error": f"PC agent unreachable ({e})"}


def _short(r: dict, keep: int = 300) -> str:
    if "error" in r:
        return f"error: {r['error']}"[:keep]
    out = (r.get("stdout") or "").strip()
    if r.get("exit_code") not in (0, None):
        err = re.sub(r"<[^>]+>|_x000D__x000A_|#< CLIXML", " ", r.get("stderr") or "")
        err = " ".join(err.split())
        return f"fail ({r.get('exit_code')}): {(out + ' ' + err).strip()[-keep:]}"
    return ("ok: " + out[-keep:]) if out else "ok"


def register(mcp):
    @mcp.tool()
    def do_task(goal: str, raw: bool = False) -> str:
        """Hand a whole job to the free-model worker on the user's PC: Gemini (or Groq) writes the prompt and
        Devin Desktop does the work. Returns one short line. raw=True sends the goal to Devin as-is with no AI.
        Prefer this over many pc_* calls to save usage."""
        g = goal.replace("'", "''")
        flag = " -Raw" if raw else ""
        return _short(_ps(f"& \"{WORKER}\\worker.ps1\" '{g}'{flag} 2>&1 | Select-Object -Last 1", 180))

    @mcp.tool()
    def pc_lean(command: str, timeout: int = 120) -> str:
        """Run PowerShell on the user's PC and get back only a short result (last 300 chars, or a short error).
        Use instead of pc_run_powershell unless the full output is truly needed."""
        return _short(_ps(command, timeout))

    @mcp.tool()
    def run_recipe(name: str = "", args: str = "") -> str:
        """Run a saved no-AI script (recipe) on the user's PC from jarvis-worker\\recipes. Empty name lists recipes.
        args is passed to the script as text."""
        if not name:
            return _short(_ps(f"(Get-ChildItem \"{WORKER}\\recipes\" -Filter *.ps1).BaseName -join ', '", 30), 500)
        n = re.sub(r"[^A-Za-z0-9_-]", "", name)
        a = args.replace("'", "''")
        return _short(_ps(f"& \"{WORKER}\\recipes\\{n}.ps1\" '{a}' 2>&1", 600))
