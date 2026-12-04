# Jarvis — Architecture & Math

How the pieces fit, and the exact equations Jarvis uses to decide things on its own.
Everything below runs on the lab (VM + PC). No paid model tokens are spent except the optional daily planner run.

---

## 1. Whole system

```mermaid
flowchart LR
  subgraph Phone
    N[ntfy app<br/>pushes + buttons]
  end
  subgraph Cloud
    CF[Cloudflare tunnel<br/>*.example.com]
    NT[ntfy.sh]
    FREE[Free models<br/>groq → qwen → gemini → openrouter]
    CL[Claude daily planner<br/>07:00, Gmail + Calendar]
  end
  subgraph Lab["Home lab (192.168.1.0/24)"]
    R[Router .1]
    P1[Proxmox pve1 .114]
    P2[Proxmox pve2 .115]
    subgraph VM["Jarvis VM (Ubuntu)"]
      MCP[jarvis-mcp server<br/>/opt/jarvis-mcp]
      AUT[autonomy.py<br/>triggers · Bayes · judge]
      ALR[alerts.py<br/>1-min timer · EMA latency]
      OLL[ollama qwen2.5:1.5b<br/>local fallback]
      DATA[(~/work/data<br/>schedule · bayes · scorecard)]
    end
    subgraph PC["Windows PC"]
      AG[PC agent :8766<br/>via SSH reverse tunnel]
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
  N -- tap 👍/👎 --> NT -- feedback --> AUT
```

## 2. Inside the VM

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
  ACT --> GATE[Bayes + entropy gate]
  GATE -->|sure| DEC[important / noise]
  GATE -->|unsure| JUDGE[free-model judge]
  JUDGE --> DEC
  JUDGE -->|weight 0.5| LEARN["learn()"]
  DEC -->|important| PUSH[ntfy push + feedback buttons]
  DEC -->|unsure / judge failed| REVIEW[review_queue.jsonl → planner]
  PUSH --> TAP[user tap] -->|weight 1| LEARN
  LEARN --> BAYES[(bayes.json)]
  T2[hourly] --> SC[scorecard.txt]
  T3[watchdog 5 min] -.restarts.-> MCP[jarvis-mcp]
  T4[selftest 04:00] -.checks.-> MCP
```

PC actions (free_task, do_task, click_text, click_screen_text, run_steps) all go through the **guard**: before every click or keypress the tool reads the active window title + Chrome address bar (or OCR text) and refuses if it doesn't contain the `expect` text, or if the window changed since the last step.

## 3. Event pipeline (one event, end to end)

```mermaid
sequenceDiagram
  participant Tr as Trigger
  participant B as Bayes
  participant J as Free judge
  participant U as You (phone)
  participant Q as Review queue
  Tr->>B: event text → word features
  B->>B: p = σ(log-odds), H(p)
  alt H(p) < 0.47 bits
    B-->>U: push if p > 0.5 (else drop)
  else unsure
    B->>J: ask important/noise
    J-->>B: label (learn at weight 0.5)
    alt important
      J-->>U: push with 👍/👎
    else judge failed
      J-->>Q: queue for morning planner
    end
  end
  U-->>B: tap → learn at weight 1
```

---

## 4. The math

### 4.1 Naive Bayes "is this important?"

Each event becomes a set of whole-word features $w$ (regex `\b[a-z][a-z']{2,}\b`, no digits so IDs don't leak in). For class $c \in \{1 = \text{important}, 0 = \text{noise}\}$, Bernoulli likelihood with add-one (Laplace) smoothing:

$$
P(w \mid c) = \frac{n_{c,w} + 1}{N_c + 2}
$$

Smoothed prior (so one early tap can't dominate):

$$
P(c) = \frac{N_c + 1}{N_1 + N_0 + 2}
$$

Log-odds over the event's words:

$$
z = \ln\frac{P(1)}{P(0)} + \sum_{w \in \text{event}} \ln\frac{P(w\mid 1)}{P(w\mid 0)}
$$

Probability via the sigmoid:

$$
p = \sigma(z) = \frac{1}{1 + e^{-z}}
$$

### 4.2 Entropy gate — "am I sure enough to decide alone?"

Binary Shannon entropy, in bits:

$$
H(p) = -p\log_2 p - (1-p)\log_2(1-p)
$$

Bayes decides alone only if $H(p) < 0.47$ bits, which is the same as $p > 0.9$ or $p < 0.1$ (since $H(0.9) \approx 0.469$). Otherwise it asks the free judge.

**Worked example** (from the self-check in `autonomy.py`): after a few labels, an event scores $p \approx 0.885$, so $H \approx 0.516 > 0.47$ → not sure → ask the judge. One more 👍 tap on similar text pushes $p$ to ≈ 0.91, $H < 0.47$ → Bayes now decides on its own, zero model calls.

### 4.3 Learning weights

| Source | Weight added to counts |
|---|---|
| Your tap 👍/👎 on a push | 1.0 |
| Free judge verdict | 0.5 |

$$
n_{c,w} \leftarrow n_{c,w} + \lambda,\qquad N_c \leftarrow N_c + \lambda,\qquad \lambda \in \{1, 0.5\}
$$

So the judge teaches Bayes, but your taps count twice as much and override it over time. The more Bayes learns, the fewer judge calls → cost trends toward 0.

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
| Alert precision | $P = \dfrac{\text{pushes you marked 👍}}{\text{pushes you rated}}$ | ↑ |
| Calibration (Brier) | $B = \dfrac{1}{n}\sum_i (p_i - y_i)^2$ | ↓ (0 = perfect, 0.25 = coin flip) |

First live reading: $S = 37/67 = 55\%$, $C \approx 11{,}242$ tokens/success, $R = 2/67 = 3\%$. $P$ and $B$ fill in as you tap feedback buttons.

### 4.6 Cost of the Claude planner (measured)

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

## 5. Why not more math

Considered and skipped because they wouldn't pay for themselves at this scale: cosine recipe matching (only 2 recipes), softmax model routing (Groq clearly wins), compression / information bottleneck (all data ≈ 400 KB, disk 35 %), attention / SSMs / neural ODEs (no training data volume to justify them). Revisit when recipes > 20 or data > 1 GB.

## 6. Files

| File | Role |
|---|---|
| `autonomy.py` | triggers, Bayes, entropy gate, judge, feedback, digest, scorecard (`venv/bin/python autonomy.py` runs the self-check) |
| `alerts.py` | 1-min host checks + EMA slow warning |
| `free_task.py`, `tools/run_steps.py` | PC automation with window/URL guard |
| `pc/uiclick.py`, `pc/ocrclick.py` | click by UI name / OCR text, refuse on mismatch |
| `tools/watch.py` | add/list/remove watch rules in plain English |
| `deploy.sh` | test on :8799 → commit → push → restart |
