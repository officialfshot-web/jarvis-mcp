@mcp.tool()
def type_into(app: str, text: str, enter: bool = False) -> str:
    """Focus an app on the Lenovo, verify it is in front, paste text via the clipboard (newlines kept, the
    clipboard is restored after) and press Enter only if enter=True. One line."""
    return winctl("type", app, text, *(["enter"] if enter else []))[1][:200]

