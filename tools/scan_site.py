@mcp.tool()
def scan_site(url: str = "", wait: int = 8000, json: bool = False) -> str:
    """Scan a website for tracking - OFFLINE, uses NO AI tokens. Loads URL in a real headless
    browser and reports: clipboard/keystroke listeners (paste-detection & key logging), device
    fingerprinting (canvas / WebGL / audio / WebRTC / font / navigator probes), every domain the
    page sends data to (first- vs third-party, with POST volume), known analytics / session-replay /
    fingerprint / ad trackers, cookies & storage, and a weighted RISK SCORE 0-100 (grade A-F) shown
    with its formula breakdown. wait = milliseconds to let the page's scripts run (default 8000).
    Set json=True for machine-readable output. Everything is computed locally with fixed formulas."""
    import subprocess as _sp
    if not url:
        return "error: need a url, e.g. scan_site(url='example.com')"
    d = Path.home() / "work" / "scanner"
    script = d / "scan.js"
    if not script.exists():
        return f"error: scanner not installed at {script}"
    wait = max(0, min(int(wait), 30000))
    args = ["/usr/bin/node", str(script), url, f"--wait={wait}"]
    if json:
        args.append("--json")
    try:
        r = _sp.run(args, cwd=str(d), capture_output=True, text=True, timeout=wait / 1000 + 90)
    except _sp.TimeoutExpired:
        return f"timed out scanning {url}"
    out = (r.stdout or "").strip()
    err = (r.stderr or "").strip()
    if not out:
        return f"scan failed: {err[:600] or 'no output'}"
    if len(out) > 12000:
        out = out[:12000] + "\n... (truncated; use json=True or read ~/work/scanner for full)"
    return out + (f"\n[note] {err[:300]}" if err else "")
