@mcp.tool()
def click_screen_text(text: str, window: str = "", double: bool = False, expect: str = "", pc: str = "lenovo") -> str:
    """Click visible TEXT anywhere on the PC screen, including inside games and apps that draw their own UI
    (Roblox etc.), using the built-in Windows OCR locally: no AI, no tokens, nothing sent anywhere.
    window = part of the window title (default: the window in front). Try click_text first for normal apps/Chrome.
    expect = text that must be in the window title, page URL or visible text, else it refuses (nothing clicked)."""
    use_pc(pc)
    return ocr("click", text, window, double, expect)

