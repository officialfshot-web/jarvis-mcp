@mcp.tool()
def click_text(name: str, window: str = "") -> str:
    """Click a button, link, tab or menu item on the user's PC by its visible name, using Windows UI
    Automation: NO screenshot, NO AI, about 1-3 s. Works in Chrome pages and normal apps.
    window = part of the window title (default: the window in front). Prefer this over screenshots/do_task."""
    return uia("click", name, "", window)

