"""Lean tools: do whole jobs on the PC with minimal output, so Claude spends almost no usage."""
import json, os, re, urllib.request, urllib.error
from pathlib import Path

KILL = Path("/var/lib/jarvis/killswitch")
WORKER = r"$env:USERPROFILE\jarvis-worker"
PCS = {"lenovo": (8766, "JARVIS_PC_TOKEN"), "victus": (8767, "JARVIS_PC_TOKEN_VICTUS")}  # port, token env var (same as server.py)


def _ps(command: str, timeout: int, pc: str = "lenovo") -> dict:
    if KILL.exists():
        return {"error": "kill switch engaged"}
    if pc not in PCS:
        return {"error": f"pc must be one of: {', '.join(PCS)}"}
    port, env = PCS[pc]
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/run",
        data=json.dumps({"command": command, "timeout": timeout}).encode(),
        headers={"Host": f"localhost:{port}", "Authorization": f"Bearer {os.environ.get(env, '')}",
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
    def pc_lean(command: str, timeout: int = 120, pc: str = "lenovo") -> str:
        """Run PowerShell on the user's PC and get back only a short result (last 300 chars, or a short error).
        Use instead of pc_run_powershell unless the full output is truly needed. pc: "lenovo" (default) or "victus"."""
        return _short(_ps(command, timeout, pc))

    @mcp.tool()
    def run_recipe(name: str = "", args: str = "", pc: str = "lenovo") -> str:
        """Run a saved no-AI script (recipe) on the user's PC from jarvis-worker\\recipes. Empty name lists recipes.
        args is passed to the script as text. pc: "lenovo" (default) or "victus"."""
        if not name:
            return _short(_ps(f"(Get-ChildItem \"{WORKER}\\recipes\" -Filter *.ps1).BaseName -join ', '", 30, pc), 500)
        n = re.sub(r"[^A-Za-z0-9_-]", "", name)
        a = args.replace("'", "''")
        return _short(_ps(f"& \"{WORKER}\\recipes\\{n}.ps1\" '{a}' 2>&1", 600, pc))
