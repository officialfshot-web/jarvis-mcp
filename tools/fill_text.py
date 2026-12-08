@mcp.tool()
def fill_text(field: str, text: str, window: str = "", expect: str = "", pc: str = "lenovo") -> str:
    """Type text into a field on the PC found by its visible name/label (e.g. 'Username', 'Search'),
    via UI Automation + clipboard paste. No screenshot, no AI.
    expect = text that must be in the window title, page URL or visible text, else it refuses (nothing clicked)."""
    use_pc(pc)
    return uia("fill", field, text, window, expect)

