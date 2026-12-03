"""vm_task: free models (Groq/Gemini) do whole jobs on the Jarvis VM with bash - zero Claude usage.
save=True stores the working commands as a recipe; the same goal later replays with no AI (0 tokens)."""
import json, re, subprocess, time
from pathlib import Path
import free_task as ft

RECIPES = Path("/home/jarvis/work/data/vm_recipes.json")
KILL = Path("/var/lib/jarvis/killswitch")
MAX_STEPS, SECONDS = 15, 110
SYS = """You do jobs on an Ubuntu VM as user 'jarvis' with passwordless sudo. Jarvis code: /opt/jarvis-mcp
(root-owned: edit with sudo; first back up as FILE.bak-$(date +%s); check Python with python3 -m py_compile;
see /opt/jarvis-mcp/INDEX.md for where functions live; prefer small exact edits over rewriting files).
Reply ONLY JSON: {"steps":[{"cmd":"<bash>"}],"done":false} or {"done":true,"ok":true|false,"summary":"<one short line>"}.
ALWAYS investigate with commands (grep -n, sed -n START,ENDp) before deciding; never answer done in your first reply.
Max 5 steps per reply, combine commands, keep output short (| tail -20). Never restart jarvis-mcp yourself:
put 'RESTART NEEDED' in the summary instead. Stop with ok=false if you are unsure or something would break."""


def _key(goal):
    return re.sub(r"[^a-z0-9 ]", "", goal.lower()).strip()


def _load():
    try:
        return json.loads(RECIPES.read_text())
    except Exception:
        return {}


def _run(cmd, t=60):
    try:
        p = subprocess.run(["bash", "-lc", cmd], capture_output=True, text=True, timeout=t)
        return p.returncode, (p.stdout + p.stderr)[-1500:]
    except subprocess.TimeoutExpired:
        return 124, "timeout"


def register(mcp):
    @mcp.tool()
    def recipes(action: str = "list", name: str = "") -> str:
        """Jarvis's saved 0-token recipes and learned rules. action: list | delete (name = recipe, from list) |
        rules (show learned lessons) | clear_rule (name = words in the rule to remove). Short output."""
        pc, vm = Path("/home/jarvis/work/data/pc_recipes.json"), RECIPES
        lr = Path("/home/jarvis/work/data/learned_rules.md")
        def ld(f):
            try: return json.loads(f.read_text())
            except Exception: return {}
        if action == "list":
            a, b = ld(pc), ld(vm)
            return f"PC ({len(a)}): " + ", ".join(a)[:700] + f" | VM ({len(b)}): " + ", ".join(b)[:500]
        if action == "delete":
            for f in (pc, vm):
                d = ld(f)
                if name in d:
                    d.pop(name); f.write_text(json.dumps(d, indent=1)); return f"deleted recipe '{name}'"
            return "no recipe with that exact name (use list)"
        if action == "rules":
            return (lr.read_text().strip() if lr.exists() else "") or "no learned rules yet"
        if action == "clear_rule":
            if not lr.exists(): return "no rules"
            ls = lr.read_text().splitlines(); keep = [l for l in ls if name.lower() not in l.lower()]
            lr.write_text("\n".join(keep) + ("\n" if keep else "")); return f"removed {len(ls) - len(keep)} rule(s)"
        return "action must be list, delete, rules or clear_rule"

    def vm_task(  # disabled: the owner wants no free-model changes on the server
        goal: str, save: bool = False, fresh: bool = False) -> str:
        """Do a whole job on the Jarvis VM (bash, sudo) using FREE models only (Groq/Gemini, no Claude usage):
        fix or edit Jarvis code in /opt/jarvis-mcp, check services, read logs, install things.
        save=True keeps the working commands as a recipe; the same goal later replays with 0 tokens
        (fresh=True ignores the recipe). Returns one short line."""
        if KILL.exists():
            return "kill switch is on"
        k, rec = _key(goal), _load()
        if k in rec and not fresh:
            for c in rec[k]:
                code, out = _run(c)
                if code:
                    return f"recipe failed at: {c[:80]} [exit {code}] {out[-150:]}"
            return f"recipe replayed ({len(rec[k])} cmds, 0 tokens): ok"
        t0, job, ran, summary, ok = time.time(), ft._new_job(), [], "ran out of steps/time", False
        msgs = [{"role": "system", "content": SYS}, {"role": "user", "content": "Goal: " + goal}]
        try:
            while len(ran) < MAX_STEPS and time.time() - t0 < SECONDS - 15:
                data = ft._call(["groq", "gemini", "gemini2", "qwen", "openrouter", "ollama"], msgs, t0 + SECONDS, job, "vm")
                if data.get("done"):
                    ok, summary = bool(data.get("ok", True)), str(data.get("summary", "done"))[:200]
                    break
                res = []
                for s in (data.get("steps") or [])[:5]:
                    c = s.get("cmd", "") if isinstance(s, dict) else str(s)
                    b = ft._blocked(c, goal)
                    if b:
                        res.append(f"$ {c}\nBLOCKED: {b}")
                        continue
                    code, out = _run(c)
                    ran.append((c, code))
                    res.append(f"$ {c}\n[exit {code}] {out[-600:]}")
                msgs += [{"role": "assistant", "content": json.dumps(data)},
                         {"role": "user", "content": "Results:\n" + "\n".join(res) + "\nNext steps, or done."}]
        except Exception as e:
            summary = f"error: {str(e)[:150]}"
        if ok and save:
            rec[k] = [c for c, code in ran if code == 0]
            RECIPES.parent.mkdir(parents=True, exist_ok=True)
            RECIPES.write_text(json.dumps(rec, indent=1))
        if not ok:
            with open("/home/jarvis/work/data/jarvis_inbox.md", "a") as fh:
                fh.write(f"- {time.strftime('%Y-%m-%d %H:%M')} vm_task needs help: {goal[:120]} -> {summary}\n")
        ft._log(f"[vm] {'OK' if ok else 'FAIL'} {goal[:60]} | {summary} | {len(ran)} cmds, {ft._tok(job)} tok")
        return f"{'ok' if ok else 'failed'}: {summary} ({len(ran)} cmds, {ft._tok(job)} free tok{', saved' if ok and save else ''})"
