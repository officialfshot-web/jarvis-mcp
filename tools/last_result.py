@mcp.tool()
def last_result() -> str:
    """3-line summary of the latest free_task job (goal and mode, result, files, providers and tokens)."""
    dirs = sorted(JOBS.glob("*-*")) if JOBS.exists() else []
    if not dirs:
        return "No free_task jobs yet."
    d = dirs[-1]
    try:
        r = json.loads((d / "result.json").read_text())
    except (OSError, ValueError):
        return f"Latest job {d.name} has no result yet (still running?)."
    files = ", ".join(f"{f['path']} ({f['size'] / 1024:.1f} KB)" for f in r.get("files", []))
    prov = ", ".join(f"{k}={v}" for k, v in r.get("providers", {}).items())
    tok = ", ".join(f"{k} {v}" for k, v in r.get("tokens", {}).items())
    return (f"{d.name} {r.get('mode')} job ({r.get('seconds')}s): {str(r.get('goal', ''))[:100]}\n"
            f"{r.get('line', '')[:200]}\n"
            f"{('Files: ' + files + ' | ') if files else ''}Providers: {prov or '-'} | Tokens: {tok or '-'} | Saved: {d}")

