@mcp.tool()
def search(pattern: str, path: str = "", where: str = "vm", glob: str = "", mode: str = "content",
           ignore_case: bool = False, max_results: int = 50, offset: int = 0) -> str:
    """Search file contents for a regex. where="vm" uses grep on the Jarvis VM (path defaults to ~/work);
    where="lenovo" or "victus" uses ripgrep on that PC (path defaults to the user's profile; respects .gitignore,
    smart case unless ignore_case). glob filters file names, e.g. "*.py".
    mode: "content" (file:line:text), "files" (matching file names only, cheapest), "count" (file:matches).
    Paging: returns max_results lines starting at offset (like | tail -n +offset+1 | head -max_results)."""
    if mode not in ("content", "files", "count"):
        return "error: mode must be content, files or count"
    max_results, offset = max(1, min(int(max_results), 500)), max(0, int(offset))
    flag = {"content": "-n", "files": "-l", "count": "-c"}[mode]
    if where == "vm":
        import subprocess
        cmd = ["grep", "-rIE", flag, "--exclude-dir=.git", "--exclude-dir=venv", "--exclude-dir=node_modules"]
        cmd += ["-i"] if ignore_case else []
        cmd += [f"--include={glob}"] if glob else []
        cmd += ["-e", pattern, "--", path or str(Path.home() / "work")]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            return "timed out after 60s; narrow the path"
        if p.returncode > 1:
            return "error (not a no-match): " + p.stderr[:300]
        lines = p.stdout.splitlines()
        if mode == "count":
            lines = [l for l in lines if not l.endswith(":0")]  # grep -c lists every file, rg only hits
        lines = lines[offset:offset + max_results + 1]
    else:
        use_pc(where)
        b = lambda s: base64.b64encode(s.encode()).decode()
        d = "[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{}'))"
        # agent may predate the winget PATH change, so fall back to winget's Packages folder
        ps = ("$rg = (Get-Command rg -EA 0).Source; if (!$rg) { $rg = (Get-Item \"$env:LOCALAPPDATA\\Microsoft\\WinGet\\Packages\\BurntSushi.ripgrep*\\*\\rg.exe\" -EA 0 | Select -First 1).FullName }; "
              "if (!$rg) { 'ripgrep not installed: winget install BurntSushi.ripgrep.MSVC'; exit 0 }; "
              f"$p = {d.format(b(pattern))}; $d = {d.format(b(path))}; if (!$d) {{ $d = $env:USERPROFILE }}; "
              f"$a = @('--no-heading','{flag}','{'-i' if ignore_case else '-S'}','--max-filesize','5M','--max-columns','300'); "
              + (f"$a += @('-g', {d.format(b(glob))}); " if glob else "")
              + f"& $rg @a -e $p -- $d 2>&1 | Select-Object -Skip {offset} -First {max_results + 1}; exit 0")
        ok, out = run_ps(ps, 90)
        if not ok:
            return out[:400]
        lines = [l for l in out.splitlines()[1:] if l.strip()]  # drop run_ps's "exit N" header
    if not lines:
        return "no matches" if offset == 0 else f"no results at offset {offset}"
    more = len(lines) > max_results
    return "\n".join(l[:300] for l in lines[:max_results]) + (
        f"\n... more results: call again with offset={offset + max_results}, or narrow it" if more else "")
