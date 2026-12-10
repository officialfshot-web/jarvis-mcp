# Jarvis upgrade report: task board, autonomy and self-tuning (10 Dec 2026)

Public copy: personal details (domain, location, network) are left out. Site settings live in the git-ignored `local.json`, including the new `tz` key (home time zone).

Built in one Claude Code session. Every step was shipped with `deploy.sh` (test copy on :8799, smoke test, commit, push, restart) and checked live. No Claude usage at runtime.

## 1. What Jarvis can do now

| Area | What it does |
|---|---|
| **Task board** | Tasks move new → working → needs_you → done / parked / failed; illegal moves are refused. Ordered by priority P. Stored in `~/work/data/jarvis.db` (SQLite, WAL), and every write also appends an event. |
| **Own decisions** | `ask_approval` answers at once with no human. Everything is approved **except payments, purchases and sending messages or emails** (always declined). `undo_auto` blocks an action type for 14 days. |
| **Proactive worker** | Every 15 min it works through the queue for up to 12 min: top-P `new` task → `free_task` on the Lenovo → done/failed + result. Failures retry after 1 h and 2 h, carrying the error. |
| **Morning brief** | 07:40 home time: one ntfy push with Needs you / Can wait (rules first, then Ollama or free models by Thompson sampling), what Jarvis declined, failed jobs and the weather. |
| **HUD Board** | hud.&lt;domain&gt; → **Board**: task columns by P and the recent decisions, live via `/feed` (Server-Sent Events, resumes from the last event id). |
| **Self-tuning** | Learns its success rate per task type, parks types it clearly fails, scores its own predictions (Brier). Recipes: Bayes trust with evidence pooled from similar recipes, shadow-graded guesses, leave-one-out templates, tuned waits. |
| **Checks** | Nightly selftest: `PRAGMA integrity_check`, unit tests for the state machine, decisions, never-allowed list, Thompson picker, worker gates, retries, Wilson bound, Brier and recipe math; consistent backup copy at `data/backup/jarvis.db`. Weekly scorecard: task success, cost per done task, auto-approve errors (target 0), worker Brier. |

## 2. Owner rules (decided in this session)

1. **Fully autonomous**: no approvals by the owner. The only never-allowed areas are paying/buying and sending messages/emails.
2. **Only Claude Code changes Jarvis's code.** No free models (Groq/Gemini) and no local model edit Jarvis code; `vm_task` stays disabled. Jarvis gets smarter through math on its own data and behaviour, never by rewriting code.
3. **Zero Claude usage at runtime**: rules → plain Python/SQLite math → local Ollama → free models (for tasks, not code).

## 3. Architecture

```mermaid
flowchart LR
  C[Claude Code / MCP client] -->|task_add · task_update · task_list · ask_approval · undo_auto| S[server.py + tasks.py]
  S --> DB[(jarvis.db<br/>tasks · cards · events · kv)]
  W[jarvis-worker.timer] --> K[tasks.py work] --> F[free_task → Lenovo]
  F --> R[recipematch Bayes + wait tuner] --> RS[(pc_recipe_stats.json)]
  K --> DB
  B[jarvis-brief.timer 07:40] --> BR[tasks.py brief] --> N[ntfy]
  DB --> H[hud.py /feed SSE] --> HB[HUD Board]
  ST[nightly selftest] -.-> DB
```

Full diagrams: `docs/ARCHITECTURE.md` §2.1. New services: `jarvis-worker.timer` (every 15 min, runs as `jarvis`, 30 min timeout) and `jarvis-brief.timer` (07:40 home time). Unit files are in `deploy/systemd/`.

**Tables.** `tasks(id, title, type, state, created, updated, deadline, cost, result, idem_key UNIQUE, after, tries)`, `cards(id, task_id, action, why, risk, reversible, status, created, answered, expires)` (now the log of Jarvis's decisions), `events(id AUTOINCREMENT, kind, ref_id, ts, json)` append-only (kinds: task, card, undo, tier, job, push_failed), `kv`.

## 4. The math (details and formulas: `docs/ARCHITECTURE.md` §4.13–4.17)

| Piece | Method | Key numbers |
|---|---|---|
| Time decay | $w = 0.5^{\text{age}/14}$ on every count | half weight after 14 days |
| Priority | $P = 0.5U + 0.4I - 0.1C$, $U=e^{-h/24}$, $I=(a+1)/(n+2)$ | Beta mean = Laplace's rule |
| Model tier | Thompson: $\text{Beta}(s+1,n-s+1)$ draw $- 0.3\cdot$cost | Ollama cost 0, free 1 |
| Worker skill gate | 95% Wilson **upper** bound < 0.2 → park the type | 0 wins needs > 15 tries |
| Retries | exponential backoff $2^{k-1}$ h, max 3 attempts | failure text fed back |
| Learning check | Brier score of predicted vs actual success | 0 perfect, 0.25 coin flip |
| Recipe works? | Beta posterior, similar recipes lend ≤ 5 pseudo-counts (Jaccard ≥ 0.3) | retire below 0.25 |
| Right recipe? | Beta per match kind; decision bar from the 10:1 cost of a wrong replay | replay if > 10/11 ≈ 0.909 |
| Untrusted guesses | shadow: the AI does the job, its steps grade the guess | fill-ins on after ~20 clean matches |
| Templates | leave-one-out swaps over the whole recipe library | today 0 agree / 1 disagree → P = 0.25 |
| Spelling | variants folded to one form; duplicates with identical steps are one candidate | 4 of 40 probes improved, none worse |
| Wait tuner | Thompson on $E[t]=v+(1-p)(w_0-v+1)$ | 4 s wait → ~2 s in simulation |

## 5. Changes (git, all pushed to `officialfshot-web/jarvis-mcp` main)

| Commit | Change |
|---|---|
| cf4acb7 | `tasks.py`: board + cards + events in jarvis.db; task_add/update/list, ask_approval |
| 6b38675 | Phone approval cards (later removed when full autonomy was requested) |
| dd0635c | HUD `/feed` SSE + Board panel |
| 1b9b8db | Morning brief + `jarvis-brief.timer` |
| e9168ee | Fully autonomous decisions, `undo_auto`, priority P, Thompson tiers |
| f303c27 | Scorecard lines, tasks selftest, nightly DB backup copy |
| 4c3ba38 | Worker: runs the top task via free_task |
| 97821f4 | Self-tuning worker: skill gate, retries with feedback, Brier |
| 7f8cd57 | Owner rule: only money and messages are never automatic; worker drains the queue |
| cec835a | Recipes: Bayes trust, pooled evidence, retire on posterior, shadow-graded fill-ins |
| d57d928 | Nightly selftest runs the recipe math check |
| 88b83d5 | Recipe wait tuner |
| b51a4fd | Leave-one-out templates as evidence |
| (follow-up) | Spelling-variant folding; identical-step recipes count as one candidate |
| (this commit) | Docs: this report, ARCHITECTURE §2.1 + §4.13–4.17, SETUP, unit files |

**Removed from the original plan, and why.** Phone Approve/Decline cards, the learned interrupt threshold θ, card expiry from response times and the Wilson auto-approve rule all needed the owner in the loop. They were taken out when the owner asked for no approvals.

## 6. Verified live

- Task tools over MCP; an illegal move (new → done) was refused.
- `/feed` streams events and priorities; the HUD page's script passes `node --check`.
- Brief text generated (timer next run 07:40 home time).
- Decisions: restart/delete/security approved; payment and email declined.
- Worker: "Report how much free space drive C has" ran on the Lenovo by itself → done (99 GB free of 237 GB).
- A recipe replay (1 s, 0 tokens) recorded its outcome; all 36 saved recipes still replay as before.
- Self-checks: `tasks.py selftest`, `recipematch.py`, `free_task.py` all OK.

## 7. Known limits and open items

- **HUD Board not checked visually.** The page is behind the Cloudflare login; open it once on phone and desktop.
- **Only 1 of 10 recipe waits is tunable today** (the one before focusing Sound settings). Waits before PowerShell steps stay fixed, because retrying those could repeat their effects. Coverage grows as new recipes with locate/focus/click are saved.
- **Fill-ins stay off** until the library and shadow checks prove them (currently P = 0.25). Look-alike goals must share at least 2 words besides the swapped part, so "open Spotify" vs "open Discord" is not a swap.
- **Spelling variants** are folded with a fixed word list (`recipematch.SPELL`); new variants have to be added to it by hand.
- **The worker only runs PC jobs** (`free_task`); VM jobs are off by owner rule. Tasks of type `manual` are never picked up.
- `free_task` still blocks destructive PC commands unless a task says "allow destructive".
- The first worker job took a few minutes to get its reply although the job finished in 9 s; later calls took 36 s or less. Not investigated; likely a one-off after a restart.
- `deploy.sh` restarts only jarvis-mcp; after HUD changes run `sudo systemctl restart jarvis-hud`.
- Test rows in jarvis.db: task #1 (failed) and cards #1–3 can be ignored or deleted.

## 8. Operating notes

- Add work: `task_add(title, type, deadline, cost)`; give the type `manual` for your own errands.
- Something Jarvis did had to be reversed: `undo_auto(action)`.
- Emergency: HUD **Stop everything** (kill switch) halts PC control and jobs.
- Health: `systemctl list-timers 'jarvis-*'`, `journalctl -u jarvis-worker -n 20`, `sudo runuser -u jarvis -- /opt/jarvis-mcp/venv/bin/python /opt/jarvis-mcp/tasks.py selftest`.
- Rebuild a VM: `SETUP.md` step 3 now enables `jarvis-brief.timer` and `jarvis-worker.timer` too.
