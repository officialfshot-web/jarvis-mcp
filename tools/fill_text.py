@mcp.tool()
def fill_text(field: str, text: str, window: str = "") -> str:
    """Type text into a field on the PC found by its visible name/label (e.g. 'Username', 'Search'),
    via UI Automation + clipboard paste. No screenshot, no AI."""
    return uia("fill", field, text, window)

