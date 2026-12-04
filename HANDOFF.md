# Jarvis handoff - where we left off (read this first)
Updated: 2026-12-04 (math + local brain session)

## Done this session
- write_file: falls back to sudo on root-owned paths (was crashing).
- vm_task(goal, save, fresh): free models run bash jobs on the VM itself. save=True stores a 0-token recipe.
  Must investigate (grep/sed) before deciding. Writes to the inbox when stuck.
- free_task ACTION mode: successful jobs saved to ~/work/data/pc_recipes.json, replayed with 0 tokens
  (fuzzy match, filler words ignored). Put "fresh" in the goal to skip the recipe.
- Model chain (6): groq -> qwen(groq) -> gemini -> gemini2 -> openrouter (free model, key in env file) -> ollama
  (qwen2.5:1.5b on the VM, never rate-limited, weak - simple jobs only).
- Watchdog (jarvis-watchdog.timer, every 5 min): snapshots good code to /var/lib/jarvis/lastgood,
  restarts if down, rolls back if still down.
- Selftest (jarvis-selftest.timer, 04:00): checks models, services, PC tunnel -> ~/work/data/selftest.log.
- Inbox ~/work/data/jarvis_inbox.md: new lines get pushed to the owner's phone via ntfy (alerts.py).
- URLs open as a new tab in the existing Chrome window (no more new windows). Chrome has --force-renderer-accessibility.
- PC ocrclick.py no longer crashes when it finds a word without a box.

## Open / next
- Cerebras key not set up yet (optional). The owner copies the key, then save it the same way as OpenRouter.
- The Chrome accessibility flag only works after Chrome fully restarts; only 1 shortcut was patched.
- Remote web clicking is still unreliable; prefer run_steps / click tools over free_task for websites.
- Free models are bad at copying keys off pages: have the owner copy them himself.

## Rules from the owner
- Keep Claude usage low: free models do the work, Claude relays. Bundle commands, keep output short.
- Visual builds (sites/HUDs) go to Claude, not the free models.
- Never open piles of browser windows.

## Added later (same night)
- Broken recipes are auto-deleted on failed replay; AI redoes the job and saves a fresh recipe.
- Failed action jobs: a free model writes a one-line lesson to ~/work/data/learned_rules.md (max 30), fed into the action prompt.
- recipes tool: list | delete | rules | clear_rule. Recipe files are plain JSON, fine up to thousands.

## Autonomy (added later)
- vm_task DISABLED: the owner wants no free-model changes on the server. Server fixes = plain restarts/rollback only.
- Selftest auto-restarts down services (no AI).
- autonomy.py: phone commands (ntfy topic JARVIS_CMD_TOPIC, message "<PIN> <goal>", in env file) and schedule (~/work/data/schedule.json) run PC jobs via free_task; results pushed to phone.

See docs/ARCHITECTURE.md for the architecture, schematics and math.

## 2026-12-04: guard, autonomy, math, local brain (read docs/ARCHITECTURE.md §4 for the equations)
- Click guard: every PC click/keypress checks window title + URL/visible text (expect=...), refuses on mismatch.
- Autonomy: rules in data/schedule.json (watch tool), Bayes + entropy gate + free judge, phone feedback taps,
  EMA "getting slow" alerts, hourly scorecard (data/scorecard.txt) with a Local readiness section.
- Music: "play me one of my favorite songs" -> yt.py quick_favorite: replies in ~0.5s from the cached 2026 Recap
  (%USERPROFILE%\jarvis\yt-favorites.json, refreshed weekly), a detached play_fav run plays it; failure -> phone push.
- Loop guard (free_task Progress): same step+result 3x, or 2 rounds with nothing new -> job stops.
- Provider health (free_task _health/_order): failing providers tried last; action-step timeout m+4sigma.
- college.jsonl: every decision logged as local/model/shadow. localbrain.py: TF-IDF router + tempered Bayes
  build/action pick, both in SHADOW. They take over automatically when the Wilson 95% lower bound of shadow
  agreement >= 0.95 (n >= 30). Do NOT lower that bar to make them go live sooner.
- Router claims on goals the regex missed get a tiny free-model yes/no check; yes -> data/router_examples.json.
- Not done: phone push on play_fav failure is untested; provider health tested only in the self-check.
- The owner still has to: point the jarvis-daily-planner scheduled task at Documents\Jarvis Planner (Edit).
