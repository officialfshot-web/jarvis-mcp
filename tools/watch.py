@mcp.tool()
def watch(request: str = "list", remove: str = "") -> str:
    """Make Jarvis watch for something, in plain English, e.g. "tell me when my grades are posted on
    https://...", "ping me if pve2 goes down", "at 21:00 on weekdays remind me to study". A free model turns it
    into a rule (one call); a free model also judges each hit before your phone buzzes. No Claude tokens.
    request="list" shows the rules; remove="<part of a rule name>" deletes rules."""
    import autonomy
    return autonomy.watch(request, remove)
