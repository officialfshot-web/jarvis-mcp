@mcp.tool()
def read_screen_text(window: str = "", find: str = "", pc: str = "lenovo") -> str:
    """Read text visible in a PC window (default: the window in front) with local Windows OCR. No AI, no tokens.
    find = comma-separated words: return ONLY lines containing them (use it to keep output small)."""
    use_pc(pc)
    if not find:
        return ocr("read", "", window)
    bw = base64.b64encode(window.encode()).decode() if window else "-"
    ok, out = run_ps(f'py "$env:USERPROFILE\\jarvis\\ocrclick.py" read - {bw} 2>&1', 40)
    lines = [l for l in out.strip().splitlines() if l.strip() and not l.startswith("exit ")]
    line = lines[-1] if lines else out.strip()
    if not line.startswith("ok "):
        return "failed: " + line[:300]
    keys = [k.strip().lower() for k in find.split(",") if k.strip()]
    hits = [l for l in line[3:].split(" | ") if any(k in l.lower() for k in keys)]
    return ("ok " + " | ".join(hits))[:1500] if hits else f"ok no lines matching {find!r}"
