@mcp.tool()
def list_clickables(window: str = "") -> str:
    """List the named buttons, links and fields in a PC window (default: the window in front) so you can
    pick one for click_text / fill_text. No screenshot, no AI."""
    return uia("list", "", "", window)

