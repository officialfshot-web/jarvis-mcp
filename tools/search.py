@mcp.tool()
def search(pattern: str, path: str = "", where: str = "vm", glob: str = "", max_results: int = 50) -> str:
    """Search file contents for a regex. where="vm" uses grep on the Jarvis VM (path defaults to ~/work);
    where="lenovo" or "victus" uses ripgrep on that PC (path defaults to the user's profile; respects .gitignore,
    smart case). glob filters file names, e.g. "*.py". Returns file:line:text, at most max_results lines."""
    max_results = max(1, min(max_results, 500))
    if where == "vm":
        import subprocess
        cmd = ["grep", "-rnIE", "--exclude-dir=.git", "--exclude-dir=venv", "--exclude-dir=node_modules"]
        cmd += [f"--include={glob}"] if glob else []
        cmd += ["-e", pattern, "--", path or str(Path.home() / "work")]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            return "timed out after 60s; narrow the path"
        if p.returncode > 1:
            return "error: " + p.stderr[:300]
        lines = p.stdout.splitlines()
    else:
        use_pc(where)
        b = lambda s: base64.b64encode(s.encode()).decode()
        d = "[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{}'))"
        # agent may predate the winget PATH change, so fall back to winget's Packages folder
        ps = ("$rg = (Get-Command rg -EA 0).Source; if (!$rg) { $rg = (Get-Item \"$env:LOCALAPPDATA\\Microsoft\\WinGet\\Packages\\BurntSushi.ripgrep*\\*\\rg.exe\" -EA 0 | Select -First 1).FullName }; "
              "if (!$rg) { 'ripgrep not installed: winget install BurntSushi.ripgrep.MSVC'; exit 0 }; "
              f"$p = {d.format(b(pattern))}; $d = {d.format(b(path))}; if (!$d) {{ $d = $env:USERPROFILE }}; "
              f"$a = @('-n','--no-heading','-S','--max-filesize','5M','--max-columns','300'); "
              + (f"$a += @('-g', {d.format(b(glob))}); " if glob else "")
              + f"& $rg @a -e $p -- $d 2>&1 | Select-Object -First {max_results + 1}; exit 0")
        ok, out = run_ps(ps, 90)
        if not ok:
            return out[:400]
        lines = out.splitlines()[1:]  # drop run_ps's "exit N" header
        lines = [l for l in lines if l.strip()]
    if not lines:
        return "no matches"
    more = len(lines) > max_results
    return "\n".join(l[:300] for l in lines[:max_results]) + (f"\n... more than {max_results} matches; narrow it" if more else "")
