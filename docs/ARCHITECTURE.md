# Jarvis — Architecture & Math

How the pieces fit, and the exact equations Jarvis uses to decide things on its own.
Everything below runs on the lab (VM + PC). No paid model tokens are spent except the optional daily planner run.

---

## 1. Whole system

![Whole-system schematic](schematics/1-whole-system.svg)

```mermaid
flowchart LR
  subgraph Phone
    N[ntfy app<br/>pushes + buttons]
  end
  subgraph Cloud
    CF[Cloudflare tunnel<br/>*.your-domain]
    NT[ntfy.sh]
    FREE[Free models<br/>groq → qwen → gemini → openrouter]
    CL[Claude daily planner<br/>07:00, Gmail + Calendar]
  end
  subgraph Lab["Home lab (LAN)"]
    R[Router .1]
    P1[Proxmox pve1 .114]
    P2[Proxmox pve2 .115]
    subgraph VM["Jarvis VM (Ubuntu)"]
      MCP[jarvis-mcp server<br/>/opt/jarvis-mcp]
      AUT[autonomy.py<br/>triggers · memory · judge]
      ALR[alerts.py<br/>1-min timer · EMA latency]
      OLL[ollama qwen2.5:1.5b<br/>local fallback]
      DATA[(~/work/data<br/>schedule · memory · scorecard)]
    end
    subgraph PC["Windows PC"]
      AG[PC agents: lenovo :8766 · victus :8767<br/>via SSH reverse tunnels]
      UI[uiclick.py · ocrclick.py<br/>UI Automation + OCR]
    end
  end
  CL -- MCP tools --> CF --> MCP
  MCP --> AG --> UI
  AUT --> FREE
  AUT --> OLL
  AUT <--> DATA
  ALR --> R & P1 & P2
  AUT -- push --> NT --> N
  ALR -- push --> NT
```

## 2. Inside the VM

![VM internals schematic](schematics/2-vm-internals.svg)

```mermaid
flowchart TB
  T1[jarvis-alerts.timer · 1 min] --> ALR[alerts.py]
  ALR --> PING[ping/HTTP each host]
  PING --> EMA[EMA baseline per host]
  EMA -->|slow 2 min| PUSH
  ALR --> AUT[autonomy.tick]
  AUT --> RULES[schedule.json rules]
  RULES --> FIRE{trigger fired?<br/>edge-triggered}
  FIRE -->|no| END[(state saved)]
  FIRE -->|yes| ACT[action: digest · steps · goal · push]
  ACT --> GATE[memory probe + entropy gate]
  GATE -->|sure| DEC[important / noise]
  GATE -->|unsure| JUDGE[free-model judge]
  JUDGE --> DEC
  JUDGE -->|weight 0.5| LEARN["learn()"]
  DEC -->|important| PUSH[ntfy alert]
  DEC -.->|1 in 10 sure ones| JUDGE
  DEC -->|unsure / judge failed| REVIEW[review_queue.jsonl → planner]
  LEARN --> MEM[(embed_memory.json)]
  T2[hourly] --> SC[scorecard.txt]
  T3[watchdog 5 min] -.restarts.-> MCP[jarvis-mcp]
  T4[selftest 04:00] -.checks.-> MCP
```

PC actions (free_task, do_task, click_text, click_screen_text, run_steps) all go through the **guard**: before every click or keypress the tool reads the active window title + Chrome address bar (or OCR text) and refuses if it doesn't contain the `expect` text, or if the window changed since the last step.

### 2.1 Task board and autonomous worker (Dec 2026)

```mermaid
flowchart TB
  CL[Claude / MCP client] -->|task_add · task_update · task_list<br/>ask_approval · undo_auto| TK[tasks.py]
  TK --> DB[(jarvis.db · WAL<br/>tasks · cards · events · kv)]
  TW[jarvis-worker.timer · 15 min] --> WK[tasks.py work<br/>drains queue ≤ 12 min]
  WK -->|top P 'new' task| GATE{money / message words?<br/>skill Wilson upper below 0.2?}
  GATE -->|yes| PARK[parked + reason]
  GATE -->|no| FT[free_task on the PC]
  FT --> REC{recipe?<br/>Bayes verdict}
  REC -->|replay| RP[replay · tuned waits]
  REC -->|shadow / none| AI[free models plan]
  AI -.grades the guess.-> STATS[(pc_recipe_stats.json)]
  RP --> STATS
  FT --> OUT[done / failed + retry 1 h, 2 h]
  OUT --> DB
  DB --> FEED[HUD /feed · SSE] --> BOARD[HUD Board: columns by P + decisions]
  TB[jarvis-brief.timer · 07:40 home time] --> BR[tasks.py brief<br/>rules → Ollama/free by Thompson] --> NTFY[one ntfy push]
  SELF[nightly selftest] -.integrity · unit tests · backup copy.-> DB
```

Only Claude Code sessions change Jarvis's code. At runtime it uses no Claude; no model ever edits its code (`vm_task` stays disabled). Jarvis improves through the math in 4.13–4.17, which tunes data and behaviour, never code.

## 3. Event pipeline (one event, end to end)

![Event math pipeline](schematics/3-event-math-pipeline.svg)

```mermaid
sequenceDiagram
  participant Tr as Trigger
  participant B as Memory
  participant J as Free judge
  participant U as You (phone)
  participant Q as Review queue
  Tr->>B: event text → embedding v (local Ollama)
  B->>B: p = shrunk σ(a·s+b), H(p)
  alt H(p) < 0.47 bits
    B-->>U: push if p > 0.5 (else drop)
  else unsure
    B->>J: ask important/noise
    J-->>B: label (learn at weight 0.5)
    alt important
      J-->>U: alert
    else judge failed
      J-->>Q: queue for morning planner
    end
  end
```

---

## 4. The math

### 4.1 Embedding memory: "is this important?"

Each event's text (URLs removed) becomes a unit vector $v$ from `nomic-embed-text`, served by Ollama on the VM (768 dimensions, free, nothing leaves the VM). Labelled examples $(v_i, y_i, \lambda_i)$ are kept **per rule**, so what counts for "Grades" never leaks into "GPU price". Class centroids for $c \in \{1 = \text{important}, 0 = \text{noise}\}$:

$$
\mu_c = \sum_{i:\,y_i = c} \lambda_i v_i
$$

Probe score: is the event closer to past useful or to past noise events? The difference cancels the wording every event of a page shares (raw cosine: same class 0.926, other class 0.909, which is hopeless for a threshold):

$$
s(v) = \cos(v, \mu_1) - \cos(v, \mu_0)
$$

Calibration: $\hat p = \sigma(a s + b)$, with $a, b$ fitted by Newton's method on **leave-one-out** scores (each example scored against centroids without itself), weighted by $\lambda_i$, with an L2 penalty $0.01\,a^2$. In simulation, a penalty of 0.1 needed 4x more judge calls and 0.001 went confidently wrong on 1 run of 3.

Evidence shrink toward 0.5, with $N = \sum_i \lambda_i$ (one class seen so far: $p = \frac{1 + N_1}{2 + N}$):

$$
p = \frac{1 + N \hat p}{2 + N}
$$

A brand-new rule has $N = 0$, so $p = 0.5$ and it always asks the judge first. If Ollama is down, there is no vector: $p = 0.5$, the judge decides, and nothing is stored.

### 4.2 Entropy gate — "am I sure enough to decide alone?"

Binary Shannon entropy, in bits:

$$
H(p) = -p\log_2 p - (1-p)\log_2(1-p)
$$

The memory decides alone only if $H(p) < 0.47$ bits, which is the same as $p > 0.9$ or $p < 0.1$ (since $H(0.9) \approx 0.469$). Otherwise it asks the free judge.

**Worked example** (simulation with 24 real embedded events, 12 runs of 200): a new rule asks the judge about 26 times, then decides alone. 0 confident mistakes in 2,400 decisions; 20 of 24 never-seen texts were decided confidently, all correctly.

### 4.3 Learning weights

| Source | Weight $\lambda$ of the stored example |
|---|---|
| Free judge verdict (unsure cases, and spot checks that caught a mistake) | 0.5 |

$$
N \leftarrow N + \lambda,\qquad \lambda = 0.5\quad\text{(newest 1000 examples kept)}
$$

No human labels (Dec 2026: the 👍/👎 taps were removed). The judge teaches the memory, and 1 in 10 of the memory's *sure* decisions is re-judged as a spot check. A wrong one is corrected at once; and if the last 30 days of checks put its accuracy's 95% Wilson **upper** bound below 0.9, the entropy gate is bypassed and the judge decides until the memory recovers. The more it learns, the fewer judge calls → cost trends toward 0.

### 4.4 "Getting slow" early warning (alerts.py)

Per host, exponential moving average of latency $x$ (ms) with $\alpha = 0.05$:

$$
d = x - m,\qquad m \leftarrow m + \alpha d,\qquad v \leftarrow (1-\alpha)(v + \alpha d^2),\qquad \sigma = \sqrt{v}
$$

A minute is **slow** if

$$
x > m + \max(3\sigma,\ 20\text{ ms},\ m)
$$

i.e. at least 3 standard deviations, at least 20 ms, and at least double the normal. Rules:

- 30-sample warm-up before any warning.
- 2 consecutive slow minutes → push "is getting slow"; recovery → "is back to normal speed".
- 60 slow minutes in a row → accept it as the new normal ("is consistently slower") and keep learning.

**Example:** pve2 baseline $m = 8.76$ ms, $\sigma \approx 1$ → threshold $= 8.76 + \max(3, 20, 8.76) = 28.8$ ms. A 21 ms reading is not slow; two minutes at 35 ms is.

Learned baselines at deploy: Router 1.38 ms · pve1 0.16 ms · pve2 8.76 ms · Internet 10.6 ms.

### 4.5 Scorecard — "how smart is Jarvis?" (refreshed hourly → `scorecard.txt`)

| Metric | Formula | Better = |
|---|---|---|
| Success rate | $S = \dfrac{\text{tasks succeeded}}{\text{tasks run}}$ | ↑ |
| Cost per success | $C = \dfrac{\text{free tokens used}}{\text{tasks succeeded}}$ | ↓ |
| Reuse rate | $R = \dfrac{\text{tasks solved by saved recipe}}{\text{tasks run}}$ | ↑ |
| Spot-check agreement | $A = \dfrac{\text{memory decisions the judge agreed with}}{\text{spot checks}}$ | ↑ |
| Failure causes | count per cause (`autonomy.CAUSES`), flagged "rising" when ≥ 3 and above the week before | ↓ |
| Calibration (Brier) | $B = \dfrac{1}{n}\sum_i (p_i - y_i)^2$ | ↓ (0 = perfect, 0.25 = coin flip) |

First live reading: $S = 37/67 = 55\%$, $C \approx 11{,}242$ tokens/success, $R = 2/67 = 3\%$. $A$ and $B$ fill in from spot checks (older entries in the log are past taps).

### 4.6 Cost of the Claude planner (measured)

![Planner cost schematic](schematics/4-planner-cost.svg)

| Part | Tokens |
|---|---|
| MCP tool definitions | 32k |
| Built-in tool definitions | 17k |
| Skills | 7k |
| Prompt | 5k |
| MCP instructions | 4.6k |
| **Fixed overhead** | **≈ 65k** |
| Data read (lab, mail, calendar, queue) | ≈ 21k |
| **Total context** | **≈ 86k** |

Plan meter before/after one run: 5-hour 76 → 76 %, weekly 48 → 48 % → **< 1 % per run**, ~41 s.

---

### 4.7 Loop guard (free_task `Progress`)

Each executed step gets a fingerprint; digits are blanked so changing timings don't hide a repeat:

$$
s_t = \text{sha1}\big(\text{front window},\ \text{step without its 'why'},\ \text{result with } [0\text{-}9]+ \to \#\big)
$$

Stop when $\text{count}(s_t) = 3$, or when 2 model rounds in a row produce no new fingerprint (catches A,B,A,B loops). Live test: an impossible goal stopped after 32 s / 7 steps instead of 105 s.

### 4.8 Provider health (free_task `_health`, `_order`, `_step_timeout`)

Per provider, the same EMA as §4.4 with $\alpha = 0.1$ on reply latency, plus the last 10 outcomes $r$:

$$
\text{sick} \iff |r| \ge 3,\ \frac{\#\text{fail}}{|r|} > 0.5,\ \text{last failure} < 10\text{ min ago}
$$

Sick providers are tried last (never dropped). Action-step timeout $= \max(10,\ \min(\text{budget},\ m + 4\sigma + 1))$ seconds once 5+ samples exist.

### 4.9 Router (localbrain `Router`)

Text → char 3-grams + words, TF-IDF weighted, L2-normalised:

$$
\text{idf}(g) = \ln\frac{N+1}{\text{df}(g)+1} + 1,\qquad \cos(q,x) = \frac{q\cdot x}{\lVert q\rVert\,\lVert x\rVert}
$$

Nearest neighbour over all known command phrasings (YouTube commands, saved recipes, learned paraphrases). Act only if $\cos \ge \tau$ **and** (best − best other label) $\ge 0.15$; otherwise "ai". The bar adapts:

$$
\tau = \min\big(0.9,\ \max(0.55,\ \max_{\text{confirmed wrong}} \cos + 0.02)\big)
$$

When the router claims a goal that the regex and recipes don't handle, one tiny free-model yes/no labels it. A "yes" becomes a new neighbour (online k-NN).

| Measured on 82 real past goals | |
|---|---|
| routed | 10, all correct |
| false routes | 0 of 72 abstentions |
| real commands | cos 0.61 – 1.0 |
| highest non-command | cos 0.42 |

### 4.10 Build vs action (localbrain `Mode`)

Multinomial naive Bayes over goal words, with **tempered evidence** (the words in one goal are not independent, so plain NB over-counts):

$$
z = \ln\frac{N_b+1}{N_a+1} + \frac{1}{n^{0.75}} \sum_{w \in \text{goal}} \ln\frac{(c_{b,w}+1)/(T_b+|V|)}{(c_{a,w}+1)/(T_a+|V|)},\qquad p_{\text{build}} = \sigma(z)
$$

It decides only when $H(p) < 0.47$ bits (§4.2), and it can only *skip* the spec call when it says "action".

| Leave-one-out, 62 real labels | plain NB | tempered $n^{0.75}$ |
|---|---|---|
| Brier | 0.108 | **0.040** |
| confident errors | 6 | **1** |
| "action" claims right | 50/51 | **53/54** |

The first version, a Bernoulli variant using present words only, scored 1/48. With 1 build label against 50 action, its smoothing favoured the rare class. The exponent 0.75 was chosen on this data, one parameter.

### 4.11 Takeover bar (Wilson lower bound)

Shadow agreement $k$ of $n$ is judged by its 95% lower bound, not the raw rate:

$$
a_{lo} = \frac{\hat a + \frac{z^2}{2n} - z\sqrt{\frac{\hat a(1-\hat a)}{n} + \frac{z^2}{4n^2}}}{1 + \frac{z^2}{n}},\qquad \hat a = \frac{k}{n},\ z = 1.96
$$

Local math takes over when $n \ge 30$ and $a_{lo} \ge 0.95$, which needs about 73 straight agreements. Unplugging a model fully needs $a_{lo} \ge 0.98$, about 190 straight agreements; 150/150 only proves 97.5%. Precision is what gets graded: the router counts only when it claims a command, and the mode picker only when it says "action".

### 4.12 Instant music (pc/yt.py `quick_favorite`)

Voice latency is a sum of stages; by Amdahl's law the page load (fraction $f \approx 0.6$) is the only stage worth attacking:

$$
\text{speedup} = \frac{1}{(1-f) + f/s}
$$

So the reply now goes out before the page loads. A random Recap song is picked from a weekly cache, and a detached process plays it. Measured: **0.4 s** reply instead of 7–10 s.

### 4.13 Task board, priority and autonomy (tasks.py)

Every sample is weighted by time decay with a 14-day half-life (age in days):

$$
w = 0.5^{\,\text{age}/14}
$$

Priority of an open task, used to order `task_list`, the HUD Board and the worker:

$$
P = 0.5\,U + 0.4\,I - 0.1\,C,\qquad U = e^{-h/24}\ (0\text{ with no deadline}),\qquad I = \frac{a+1}{n+2},\qquad C = \frac{\text{cost}}{\max \text{cost}}
$$

$h$ = hours to the deadline; $a$ = decayed count of finished tasks of that type that reached `done`, $n$ = decayed count of finished ones (done, failed or parked). $I$ is the Beta(1,1) posterior mean (Laplace's rule of succession).

Approvals are decided with no human: `decide()` declines `NEVER_AUTO = {payment, purchase, send_message, send_email, payment_or_message}` and any action type `undo_auto` reported in the last 14 days; everything else is approved. Every decision is a row in `cards` plus an event.

Model tier for the brief (local Ollama vs free models), Thompson sampling with cost $c \in [0,1]$:

$$
\theta_t \sim \text{Beta}(s_t+1,\ n_t-s_t+1),\qquad t^* = \arg\max_t\ \theta_t - 0.3\,c_t
$$

### 4.14 Worker skill, retries and calibration (tasks.py `work`)

Per task type the worker keeps decayed (successes $k$, tries $n$). It parks a type only when it is clearly bad at it: the 95% Wilson **upper** bound is below 0.2.

$$
p_{hi} = \frac{\hat p + \frac{z^2}{2n} + z\sqrt{\frac{\hat p(1-\hat p)}{n} + \frac{z^2}{4n^2}}}{1 + \frac{z^2}{n}} < 0.2,\qquad \hat p = \frac{k}{n},\ z = 1.96
$$

With zero successes this needs $n > 15.4$, so a short bad streak never parks a type. A failed task is retried at most twice, after $2^{\text{tries}-1}$ hours (1 h, 2 h), and the retry's goal carries the previous error. Before each job the worker predicts $\hat y = (k+1)/(n+2)$; the scorecard reports the Brier score $\frac{1}{N}\sum(\hat y - y)^2$ (0 perfect, 0.25 coin flip): falling means it is learning.

### 4.15 Recipe trust (recipematch `p_works`, `p_right`, `verdict`)

Each saved recipe keeps decayed successes $s$ and failures $f$. Similar recipes (word Jaccard $\text{sim} \ge 0.3$) lend evidence, scaled to at most 5 pseudo-counts so a recipe's own record dominates:

$$
P(\text{works}) = \frac{1 + \lambda S + s}{2 + \lambda (S+F) + s + f},\quad S = \sum_j \text{sim}_j s_j,\ F = \sum_j \text{sim}_j f_j,\quad \lambda = \min\!\left(1, \tfrac{5}{S+F}\right)
$$

A replay can go wrong in two ways that cost very different amounts, so they are judged apart:

- **Wrong recipe** (runs the wrong actions; cost 10 vs 1 for a miss): replay a near match only if $P(\text{right}) > 10/11 \approx 0.909$, the break-even of $(1-p)\cdot 10 < 1$.
- **Right recipe that fails** (about 1 s, then the AI takes over): replay while $P(\text{works}) \ge 0.25$. An exact recipe below that is retired and re-learned. One unlucky failure no longer deletes it.

$P(\text{right})$ is a Beta posterior per match kind: paraphrase prior Beta(20,1) (TAU was calibrated to clear the bar; about 3 wrong ones switch them off), fill-in prior Beta(1,2) (its one real try went wrong). Matches that are not trusted yet run in **shadow**: the AI plans the job, and afterwards Jarvis checks whether the recipe would have produced exactly the same steps (`same_steps`). Each check is an observation.

### 4.16 Templates by leave-one-out (recipematch `template_evidence`)

For every ordered pair of saved recipes whose goals differ in one span, swap that span in one recipe's steps and compare with the other's. A match counts for fill-ins and a mismatch against, added to the shadow evidence:

$$
P(\text{right}_{\text{fill-in}}) = \frac{1 + s + a_{loo}}{3 + s + f + a_{loo} + d_{loo}}
$$

Dec 2026 library: 36 recipes, $a_{loo} = 0$, $d_{loo} = 1$, so $P = 0.25$ and fill-ins stay in shadow until the library and shadow checks prove them.

Before any comparison, words are folded to one spelling (`SPELL`: favourite → favorite, colour → color, minimise → minimize, ...), and candidates with identical steps count as one, so duplicate recipes never cause a tie.

### 4.17 Wait tuner (recipematch `pick_wait`)

A fixed wait $w_0$ before a locate/focus/click step (safe to retry: a failed attempt does nothing) tries the rungs $v \in \{0.75, 0.5, 0.25\}\,w_0$. Too short costs one retry after waiting the rest, so the expected time of a rung, with a Thompson draw $p \sim \text{Beta}(s+1, f+1)$, is

$$
E[t_v] = v + (1-p)\,(w_0 - v + 1\text{ s})
$$

and the lowest wins (the full wait always works, $E[t_{w_0}] = w_0$). Simulated on a step that needs 1.2 s after a 4 s wait, it settles near 2 s.

### 4.18 Self-healing loop (Dec 2026)

1. **Ollama last turn.** In `_call`, the local Ollama provider gets $\max(\text{deadline},\ now + 60\,\text{s})$. Before this, a cloud model that hung until its read timeout used up the 60 s plan window, and the rest failed "out of time" without Ollama ever being tried (10 of the 54 failures in the 30 days before).
2. **Doctor queue.** `free_task.finish` appends every failed job (not kill-switch or user stops) to `data/doctor_queue.jsonl`: goal, failure line, job id, paths to the trace and job folder.
3. **Daily doctor.** A scheduled Claude Code session (06:43, on the owner's computer and Claude plan; not part of Jarvis's runtime, which still calls no Claude) works through the queue biggest cause first. Per problem it either teaches a recipe (`free_task.py teach "<goal>" '<steps>'`, verified by a replay), fixes the code through `deploy.sh`, or clears it as out of Jarvis's control. It writes `data/doctor_report.txt`, which the morning brief includes. Taught recipes start with fresh Bayes stats (§4.15), so a bad one is retired by the same math as any other.
4. Rules the doctor follows: no paid model calls added to runtime, free models never edit code, money/messages never automated, safety bars never lowered, public repo stays free of personal details.

## 5. Why not more math

Considered and skipped because they wouldn't pay for themselves at this scale: SVD/PCA, Markov chains, PID control, ridge regression or perceptrons (Bayes + k-NN do the same job on this little data), softmax model routing (Groq clearly wins), compression / information bottleneck (all data ≈ 400 KB, disk 35 %), attention / SSMs / neural ODEs (no training data volume to justify them). Revisit when recipes > 20 or data > 1 GB.

## 6. Files

| File | Role |
|---|---|
| `autonomy.py` | triggers, embedding memory, entropy gate, judge, feedback, digest, scorecard (`venv/bin/python autonomy.py` runs the self-check) |
| `alerts.py` | 1-min host checks + EMA slow warning |
| `free_task.py`, `tools/run_steps.py` | PC automation with window/URL guard |
| `pc/uiclick.py`, `pc/ocrclick.py` | click by UI name / OCR text, refuse on mismatch |
| `tools/watch.py` | add/list/remove watch rules in plain English |
| `localbrain.py` | TF-IDF router, tempered Bayes mode pick, Wilson takeover bar (`python localbrain.py` self-check) |
| `data/college.jsonl` | every decision (local/model/shadow) — the training and grading log |
| `deploy.sh` | test on :8799 → commit → push → restart |
| `tasks.py` | task board, state machine, autonomous decisions, priority P, worker, morning brief, Thompson tiers (`python tasks.py selftest`) |
| `recipematch.py` | recipe matching + Bayes trust, shadow grading, leave-one-out templates, wait tuner (`python recipematch.py` self-check) |
| `data/jarvis.db` | tasks, cards (decision log), append-only events; `data/backup/jarvis.db` nightly copy |
| `data/pc_recipe_stats.json` | decayed recipe, match-kind and wait outcomes |
| `data/doctor_queue.jsonl` / `doctor_report.txt` | failed jobs waiting for the daily Claude doctor; its last report |
| `hud.py` `/feed` | Server-Sent Events from `events`; HUD Board panel |
