@mcp.tool()
def free_task(goal: str, raw: bool = False, pc: str = "lenovo") -> str:
    """Do a whole job on the user's Windows PC using FREE models only (Gemini + Groq, no Claude usage).
    A plan stage writes a detailed spec, then: BUILD mode (anything that creates files: pages, apps, scripts)
    writes complete files to the PC, reviews them once and opens the result in Chrome (max 15 min);
    EDIT mode (change EXISTING files, e.g. 'edit <path> ... then run <check>') reads them, applies exact
    find/replace edits, runs the check and feeds errors back (3 rounds), else restores them (backup .jarvis-bak);
    ACTION mode (open apps, type, click, run commands) runs PowerShell steps (max 15 steps / 5 min).
    Destructive commands are blocked unless the goal says 'allow destructive'. Returns one short line;
    last_result() gives details. raw=True (or a goal that is a plain command) runs it as PowerShell at once (30s).
    UI work (click/type/keys/URLs) runs in the real desktop. AI jobs return within 120s."""
    use_pc(pc)
    if not raw:
        import router
        r = router.front_door(goal)
        if r is not None:
            return r
    return dispatch(goal, raw)

