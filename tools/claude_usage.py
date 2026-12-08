@mcp.tool()
def claude_usage(pc: str = "lenovo") -> str:
    """The owner's Claude plan usage (current session %, weekly %, reset times, credits). Opens claude.ai/settings/usage
    in his logged-in Chrome, reads the text via UI Automation (no screenshot, no AI), then closes only that tab."""
    use_pc(pc)
    b = base64.b64encode(b"Claude - Google Chrome").decode()
    ps = ("Start-Process chrome -ArgumentList '--profile-directory=Default','https://claude.ai/settings/usage'; Start-Sleep 7; "
          f"$o = py \"$env:USERPROFILE\\jarvis\\uiclick.py\" text - - {b} 2>&1 | Select-Object -Last 1; "
          "$sh = New-Object -ComObject WScript.Shell; if ((Get-Process chrome | ? MainWindowTitle | Select -Expand MainWindowTitle -First 1) -match 'Claude') "
          "{ $sh.AppActivate('Claude - Google Chrome') | Out-Null; Start-Sleep -Milliseconds 300; $sh.SendKeys('^w') }; $o")
    ok, out = run_ps(ps, 45)
    text = " ".join(l for l in out.splitlines() if not l.startswith("exit "))
    i = text.find("Your usage")
    if i < 0:
        return "failed: couldn't read the usage page: " + text[-300:]
    j = text.find("Learn more", i)
    return text[i:j if j > 0 else i + 900].strip()

