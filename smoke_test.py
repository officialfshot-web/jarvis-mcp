"""Smoke test for a candidate Jarvis server: does it start, list its tools, and run a command?"""
import json, sys, time, urllib.error, urllib.request

port = int(sys.argv[1])
url = f"http://127.0.0.1:{port}/mcp"
token = None
for line in open("/etc/jarvis-mcp.env"):
    line = line.strip()
    if line.startswith("export "):
        line = line[7:]
    if line.startswith("JARVIS_TOKEN="):
        token = line.split("=", 1)[1].strip().strip('"').strip("'")
if not token:
    print("no JARVIS_TOKEN in /etc/jarvis-mcp.env"); sys.exit(1)
hdr = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
       "Accept": "application/json, text/event-stream"}


def rpc(method, params=None, id_=1):
    body = {"jsonrpc": "2.0", "method": method}
    if id_ is not None:
        body["id"] = id_
    if params is not None:
        body["params"] = params
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=hdr, method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read().decode()
    if not raw.strip():
        return None
    if raw.lstrip().startswith("{"):
        return json.loads(raw)
    for l in raw.splitlines():
        if l.startswith("data:"):
            return json.loads(l[5:])
    return None


deadline, last, init = time.time() + 25, None, None
while time.time() < deadline:
    try:
        init = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                  "clientInfo": {"name": "jarvis-deploy-test", "version": "1"}})
        break
    except urllib.error.HTTPError as e:
        print(f"server refused: HTTP {e.code} {e.read()[:200]!r}"); sys.exit(1)
    except Exception as e:
        last = e
        time.sleep(1)
else:
    print(f"server never answered: {last}"); sys.exit(1)
if not init or "result" not in init:
    print(f"bad initialize reply: {str(init)[:300]}"); sys.exit(1)
hdr["mcp-protocol-version"] = init["result"].get("protocolVersion", "2025-06-18")
try:
    rpc("notifications/initialized", id_=None)
except Exception:
    pass
tl = rpc("tools/list", {}, 2)
names = {t["name"] for t in tl["result"]["tools"]}
missing = {"run_command", "read_file", "write_file", "free_task", "stop_everything", "pc_screenshot", "lab_status", "last_result"} - names
if missing:
    print(f"missing tools: {sorted(missing)}"); sys.exit(1)
res = rpc("tools/call", {"name": "run_command", "arguments": {"command": "echo jarvis-ok"}}, 3)
if "jarvis-ok" not in json.dumps(res):
    print(f"run_command check failed: {json.dumps(res)[:300]}"); sys.exit(1)

# The glasses key may only upload frames: it must never reach the tools, and oversized uploads stop early.
glasses = next((l.split("=", 1)[1].strip().strip('"').strip("'") for l in open("/etc/jarvis-mcp.env")
                if l.strip().removeprefix("export ").startswith("JARVIS_GLASSES_TOKEN=")), None)


def status(path, data, headers):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method="POST",
                                 headers={**headers, "Authorization": f"Bearer {glasses}"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


if glasses:
    got = status("/mcp", json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/list", "params": {}}).encode(), hdr)
    if got != 401:
        print(f"glasses key reached /mcp: HTTP {got}"); sys.exit(1)
    got = status("/frame", b"\xff\xd8" + bytes(2_100_000), {"Content-Type": "image/jpeg"})
    if got != 413:
        print(f"oversized frame not refused: HTTP {got}"); sys.exit(1)
    # start-and-check jobs: an invalid gesture starts a job (202) that ends "failed" without touching the PC
    req = urllib.request.Request(f"http://127.0.0.1:{port}/job", data=b'{"gesture": "smoke-test-nothing"}', method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {glasses}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        jid = json.load(r)["id"]
    for _ in range(20):
        req = urllib.request.Request(f"http://127.0.0.1:{port}/job/{jid}", headers={"Authorization": f"Bearer {glasses}"})
        with urllib.request.urlopen(req, timeout=10) as r:
            job = json.load(r)
        if job["state"] != "running":
            break
        time.sleep(0.2)
    if job["state"] != "failed" or "gesture must be" not in str(job.get("result")):
        print(f"job check failed: {job}"); sys.exit(1)
print(f"smoke test passed: {len(names)} tools, run_command works")
