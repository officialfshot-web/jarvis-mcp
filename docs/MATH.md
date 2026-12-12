# How Jarvis got fast: the math

Every command's time is a sum of five parts, and each speed-up removed or shrank one of them. A UI keypress step went from 4.5 s to 0.3 s (15x); a common command like "open notepad" went from about 9 s (AI planning) to about 0.7 s (no AI).

## 1. Latency model

```
T_total = T_route + T_match + sum over AI rounds of ( T_think + sum over steps of ( T_hop + T_start + T_action + T_settle ) )
speedup = T_before / T_after
```

A command caught by regex or a saved recipe has zero AI rounds: it pays routing, matching and one step.

| Term | Before | After | Speedup | Change |
| --- | --- | --- | --- | --- |
| Route (glasses) | 400-1,200 ms | < 1 ms | > 400x | rule check before any routing-model call (`router.py`, `CUES`) |
| Match (regex) | - | ~4 us | - | patterns compiled once at import |
| Match (vector) | - | 15-130 us | - | char-trigram cosine, cached vectors (`recipematch.vector_find`) |
| Hop to PC | 296 ms | 41 ms | 7.2x | agent `/py` route: no new powershell.exe per step |
| Python start | 2,361 ms | 1-2 ms | ~1,500x | resident worker keeps pyautogui/uiautomation loaded (`pc/pyworker.py`) |
| Action (keypress) | ~100 ms | ~20 ms | 5x | `pyautogui.PAUSE` 0.1 -> 0.02 s |
| Settle after key | 500 ms | 150 ms | 3.3x | shorter wait |
| Think (one AI round) | 1-2 s | 1-2 s | 1x | unchanged; avoided by regex and recipes |

## 2. Regex fast path

A regex compiles to a state machine that reads the command one character at a time, so for these patterns a check is one pass, cost ~ c * L for a command of length L (~4 us at L < 100).

The safety block list is one alternation with a named group per rule, so a command is checked in one pass instead of one pass per rule:

```
R_block = (?P<b0>p0) | (?P<b1>p1) | ... | (?P<b(n-1)>p(n-1))      rule hit = index of the matched group (m.lastgroup)
```

Commands are cleaned first (lowercase, trailing punctuation, voice/glasses prefixes, "please"), so spoken and typed commands hit the same rules. Anything containing "and"/"then" goes to the planner. `quick_intent` / `yt_intent` / `audio_intent` in `free_task.py`. Every command that still needs the AI is logged as `[miss]`; `free_task.misses()` lists the most repeated ones, the next candidates for rules.

## 3. Matching new wordings: character-trigram vectors

1. Normalise: lowercase, drop filler words, unify spellings (favourite -> favorite), pad with spaces.
2. Count 3-character chunks: `v_g = #{ i : t[i]t[i+1]t[i+2] = g }`
3. Normalise length: `v_hat = v / ||v||_2`, `||v||_2 = sqrt(sum_g v_g^2)`
4. Compare: `cos(q, r) = v_hat_q . v_hat_r = sum over shared g of q_g * r_g` (0 = nothing shared, 1 = identical)
5. Decide: replay the best approved recipe r* only if `cos(q, r*) >= 0.80` and `cos(q, r*) - cos(q, r2) >= 0.10`

Vectors are sparse dicts; the dot product loops over the smaller one; each recipe's vector is cached. Only recipes the owner approved ("that worked") are candidates.

## 4. Word-overlap guard

Paraphrases compare word sets A (request) and B (saved recipe):

```
J(A, B) = |A ∩ B| / |A ∪ B| >= 0.75,     J_best - J_second >= 0.10
```

Rejected before any score: a new word in the request (paraphrase only), different action words (open/close, up/down, pause/play...), different numbers ("volume up 20" never matches "volume up 10"), or destructive steps (those match exactly or not at all). The action-word, number and destructive rules also apply to vector matches.

## 5. Trust: when replaying is safe

Time decay, 14-day half-life:

```
f = 0.5 ^ (dt / H),  H = 14 days;   s' = s * f,  fails' = fails * f
```

Recording an outcome; the owner's verdict ("that worked" / "that didn't work") counts double:

```
s <- s' + w * [worked],   fails <- fails' + w * [failed],   w = 2 for the owner's verdict, else 1
```

P(recipe works): Beta(1,1) prior + evidence borrowed from similar recipes (Jaccard w_k >= 0.3, capped at 5 pseudo-counts) + its own record:

```
P_works = (1 + c*ps + s) / (2 + c*(ps + pf) + s + fails),   ps = sum_k w_k s_k,  pf = sum_k w_k f_k,  c = min(1, 5 / (ps + pf))
```

P(right recipe) per match kind, prior (a, b) plus that kind's track record (exact = 1; paraphrase and vector start at (20, 1)):

```
P_right = (a + s_how) / (a + b + s_how + f_how)
```

Decision: a wrong replay costs ~10x a miss (a miss just means the AI plans it):

```
replay iff  P_right * 1 > (1 - P_right) * 10   <=>   P_right > 10/11 ≈ 0.909
```

A recipe is retired when P_works < 0.25. Approved recipes skip the model screen check after replay.

## 6. Constants

| Constant | Value | File |
| --- | --- | --- |
| `VEC_MIN` / `VEC_MARGIN` | 0.80 / 0.10 | recipematch.py |
| `TAU` / `MARGIN` | 0.75 / 0.10 | recipematch.py |
| `HALF_LIFE` | 14 days | recipematch.py |
| `APPROVAL_WEIGHT` | 2 | recipematch.py |
| `POOL` / `SIM_MIN` | 5 / 0.3 | recipematch.py |
| `GO` | 10/11 | recipematch.py |
| `RETIRE` | 0.25 | recipematch.py |
| `HOW_PRIOR["vector"]` | (20, 1) | recipematch.py |
| `pyautogui.PAUSE` | 0.02 s | free_task.py (`UI_PY`) |
| key settle | 0.15 s | free_task.py |
| screen-check cap | 8 s, fastest provider first | free_task.py (`_verify`) |

The owner's own sites (HUD, domain, portals) are read from git-ignored `local.json` (`"sites": {name: url}`), never hard-coded.
