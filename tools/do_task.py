@mcp.tool()
def do_task(goal: str, raw: bool = False, pc: str = "lenovo") -> str:
    """PC job on the Lenovo. raw=True or a plain PowerShell command: runs it directly (<30s, no AI).
    Otherwise free models (Groq, Gemini fallback) plan and act, incl. real clicks/typing/keys. Max 120s. One line."""
    use_pc(pc)
    if not raw:
        import router
        r = router.front_door(goal)
        if r is not None:
            return r
    return dispatch(goal, raw)

