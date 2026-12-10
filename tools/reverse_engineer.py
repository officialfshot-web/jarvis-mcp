@mcp.tool()
def reverse_engineer(target: str = "", question: str = "", job: str = "", wait: int = 60) -> str:
    """Reverse-engineer TARGET (file path, URL, app, binary, API...) to answer QUESTION, using Claude Code headless
    on the VM with the REA MCP server. Runs in the background; the full report is saved to
    ~/work/rea/<job>.md and only a short summary comes back. Waits up to WAIT s (max 240); if not done yet it
    returns the job id - call again with job=<id> to get the summary."""
    import subprocess as _sp, time as _t, datetime as _dt
    d = Path.home() / "work" / "rea"
    d.mkdir(parents=True, exist_ok=True)
    if not job:
        if not target or not question:
            return "error: need target and question (or job=<id> to check a run)"
        job = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        prompt = (f"Use the rea MCP tools to reverse engineer this target: {target}\nQuestion: {question}\n"
                  "Write a thorough markdown report. The LAST line must be: SUMMARY: <2-3 sentence answer>.")
        env = {**os.environ, "PATH": "/home/jarvis/.nvm/versions/node/v22.23.5/bin:" + os.environ.get("PATH", "")}
        with open(d / f"{job}.log", "w") as log:
            _sp.Popen(["bash", "-c", f'/home/jarvis/.local/bin/claude -p "$P" --allowedTools "mcp__rea" '
                       f'"Read" "Grep" "Glob" "WebFetch" > "{d}/{job}.tmp" && mv "{d}/{job}.tmp" "{d}/{job}.md"'],
                      env={**env, "P": prompt}, stdout=log, stderr=log, cwd=str(d.parent), start_new_session=True)  # not d: ~/work/rea holds a rea-agents clone that hijacks npx
    rep = d / f"{job}.md"
    end = _t.time() + max(0, min(int(wait), 240))
    while not rep.exists() and _t.time() < end:
        if (d / f"{job}.log").exists() and (d / f"{job}.log").stat().st_size and not (d / f"{job}.tmp").exists():
            break
        _t.sleep(3)
    if not rep.exists():
        err = (d / f"{job}.log").read_text()[-300:] if (d / f"{job}.log").exists() else ""
        if err.strip() and not (d / f"{job}.tmp").exists():
            return f"failed ({job}): {err.strip()}"
        return f"running: job={job} (report will be {rep})"
    txt = rep.read_text().strip()
    m = re.findall(r"SUMMARY:\s*(.+)", txt)
    return f"done ({job}): {(m[-1] if m else txt[-400:]).strip()[:500]}  | full report: {rep}"
