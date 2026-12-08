@mcp.tool()
def wait_for_text(text: str, window: str = "", timeout: int = 60, pc: str = "lenovo") -> str:
    """Wait until TEXT appears on the PC screen (local OCR, checked every ~2 s, no AI). Returns one line when
    found or on timeout (max 300 s). Use this instead of reading the screen over and over."""
    use_pc(pc)
    import time as _t
    timeout = max(5, min(int(timeout), 300))
    end, tries = _t.time() + timeout, 0
    while _t.time() < end:
        tries += 1
        if ocr("find", text, window).startswith("ok found"):
            return f"ok {text!r} appeared (check {tries})"
        _t.sleep(2)
    return f"timeout: {text!r} not seen in {timeout}s"
