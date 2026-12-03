@mcp.tool()
def cancel_task() -> str:
    """Stop ONLY the AI PC job running now (do_task / free_task), without the kill switch.
    Use when the user says stop / cancel that task. It stops at its next step; new jobs can start right after."""
    if not BUSY.locked():
        return "No AI job is running."
    CANCEL.set()
    _log("[cancel] cancel_task requested")
    for _ in range(60):
        if not BUSY.locked():
            return "Cancelled: the running job stopped. You can start a new one now."
        time.sleep(0.5)
    return "Cancel requested; the job is finishing its current model call and will stop at the next step."

