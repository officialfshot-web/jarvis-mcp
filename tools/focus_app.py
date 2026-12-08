@mcp.tool()
def focus_app(name: str, pc: str = "lenovo") -> str:
    """Bring a window on the Lenovo to the front (title or program name, e.g. 'Claude', 'chrome', 'Notepad').
    Launches it if not running, verifies it is in the foreground, retries by relaunching. One line."""
    use_pc(pc)
    return winctl("focus", name)[1][:200]

