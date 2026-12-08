@mcp.tool()
def run_steps(steps: str = "", save_as: str = "", recipe: str = "", pc: str = "lenovo") -> str:
    """Do a whole PC flow in ONE call: no screenshots, no AI. steps = one per line:
    focus:<app> | click:<visible name> | fill:<field>=<text> | type:<text> (paste into front app) |
    key:<enter, tab, esc, ctrl+l, alt+f4...> | ocrclick:<screen text> (games) | wait:<text>[,secs] |
    sleep:<secs> | read:<words to find> | expect:<text>. Stops at the first failed step.
    expect:<text> = later steps refuse unless <text> is in the front window title or page URL
    (click/fill/ocrclick also accept it in visible text); expect: with nothing clears it.
    save_as=<name> saves the steps for reuse; recipe=<name> replays saved steps. One short line per step."""
    use_pc(pc)
    import json as _j, time as _t
    from pathlib import Path as _P
    d = _P("/home/jarvis/work/steps"); d.mkdir(parents=True, exist_ok=True)
    if recipe:
        f = d / f"{recipe}.json"
        if not f.exists():
            return f"no saved steps {recipe!r}; have: {', '.join(p.stem for p in d.glob('*.json')) or 'none'}"
        steps = "\n".join(_j.loads(f.read_text()))
    todo = [s.strip() for s in steps.splitlines() if s.strip()]
    if not todo:
        return "no steps"
    K = {"enter": "{ENTER}", "tab": "{TAB}", "esc": "{ESC}", "escape": "{ESC}", "backspace": "{BACKSPACE}",
         "delete": "{DELETE}", "up": "{UP}", "down": "{DOWN}", "left": "{LEFT}", "right": "{RIGHT}",
         "home": "{HOME}", "end": "{END}", "pgup": "{PGUP}", "pgdn": "{PGDN}", "space": " ",
         **{f"f{i}": f"{{F{i}}}" for i in range(1, 13)}}
    M = {"ctrl": "^", "alt": "%", "shift": "+"}
    def keys(spec):
        parts = [p.strip().lower() for p in spec.split("+")]
        last = parts[-1]
        k = K.get(last, last if len(last) == 1 else None)
        if k is None:
            return None
        return "".join(M.get(p, "") for p in parts[:-1]) + k
    def ps_ok(cmd):
        ok, out = run_ps(cmd + " 2>&1", 30)
        return ("ok" if ok else "failed: " + out.strip()[-150:])
    out, E = [], ""
    for i, s in enumerate(todo, 1):
        op, _, arg = s.partition(":")
        op, arg = op.strip().lower(), arg.strip()
        try:
            if op == "expect":
                E = arg; r = "ok"
            elif op in ("type", "key") and E and E.lower() not in (w := where()).lower():
                r = f"failed: refused: expected {E!r}, but front window is {w!r}; nothing typed"
            elif op == "focus":
                ok, r = winctl("focus", arg); r = r if ok else "failed: " + r
            elif op == "click":
                r = uia("click", arg, "", "", E)
            elif op == "fill":
                fld, _, txt = arg.partition("="); r = uia("fill", fld.strip(), txt, "", E)
            elif op == "type":
                b = base64.b64encode(arg.encode()).decode()
                r = ps_ok("Set-Clipboard -Value ([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('" + b + "'))); "
                          "Start-Sleep -Milliseconds 150; (New-Object -ComObject WScript.Shell).SendKeys('^v')")
            elif op == "key":
                k = keys(arg)
                r = "failed: unknown key " + arg if k is None else ps_ok(
                    "(New-Object -ComObject WScript.Shell).SendKeys('" + k.replace("'", "''") + "')")
            elif op == "ocrclick":
                r = ocr("click", arg, "", False, E)
            elif op == "wait":
                txt, _, secs = arg.rpartition(",")
                if not txt or not secs.strip().isdigit():
                    txt, secs = arg, "60"
                r = wait_for_text(txt.strip(), "", int(secs))
            elif op == "sleep":
                _t.sleep(min(float(arg or 1), 60)); r = "ok"
            elif op == "read":
                r = read_screen_text("", arg)
            else:
                r = "failed: unknown step " + op
        except Exception as e:
            r = f"failed: {type(e).__name__}: {e}"
        r = (r or "ok").strip()
        out.append(f"{i}. {s[:40]} -> {r[:150]}")
        if r.startswith(("failed", "timeout")):
            out.append(f"stopped at step {i} of {len(todo)}")
            break
    else:
        if save_as:
            (d / f"{save_as}.json").write_text(_j.dumps(todo)); out.append(f"saved as {save_as!r}")
    return "\n".join(out)
