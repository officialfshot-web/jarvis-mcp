"""Copy a file from the VM to the Lenovo through the PC agent: base64 chunks, then a hash-verified swap that keeps
the old file as .bak. A corrupt transfer never replaces the working file.
Usage: sudo python3 push.py <local file> <windows path, e.g. $env:USERPROFILE\\jarvis\\yt.py>
"""
import base64
import hashlib
import json
import os
import sys
import urllib.request

CHUNK = 6000  # the agent wraps commands (~3x longer); Windows caps a command line at 32k chars


def env(key: str) -> str:
    for line in open("/etc/jarvis-mcp.env"):
        line = line.strip().removeprefix("export ")
        if line.startswith(key + "="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def run(cmd: str, timeout: int = 60) -> dict:
    if os.path.exists("/var/lib/jarvis/killswitch"):
        sys.exit("failed: kill switch is engaged")
    req = urllib.request.Request("http://127.0.0.1:8766/run", data=json.dumps({"command": cmd, "timeout": timeout}).encode(),
                                 headers={"Host": "localhost:8766", "Authorization": f"Bearer {env('JARVIS_PC_TOKEN')}",
                                          "Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout + 15) as r:
        return json.loads(r.read())


def main():
    src, dst = sys.argv[1], sys.argv[2]
    data = open(src, "rb").read()
    sha = hashlib.sha256(data).hexdigest().upper()
    b = base64.b64encode(data).decode()
    tmp = dst + ".new"
    for i in range(0, max(len(b), 1), CHUNK):
        r = run(f"[IO.File]::{'WriteAllText' if i == 0 else 'AppendAllText'}(\"{tmp}.b64\", '{b[i:i + CHUNK]}')")
        if r.get("exit_code") not in (0, None) or "error" in r:
            sys.exit(f"failed: upload chunk {i // CHUNK}: {str(r)[:150]}")
    r = run(f'$t="{tmp}"; $d="{dst}"; [IO.File]::WriteAllBytes($t, [Convert]::FromBase64String([IO.File]::ReadAllText("$t.b64"))); '
            f'Remove-Item "$t.b64"; if ((Get-FileHash $t).Hash -eq "{sha}") {{ if (Test-Path $d) {{ Copy-Item $d "$d.bak" -Force }}; '
            f'Move-Item $t $d -Force; "ok: installed {sha[:16].lower()}" }} else {{ Remove-Item $t; "failed: hash mismatch, kept current file" }}')
    print((r.get("stdout") or r.get("error") or str(r)).strip()[:200])


if __name__ == "__main__":
    main()
