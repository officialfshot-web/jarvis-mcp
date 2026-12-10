<div align="center">

# J.A.R.V.I.S.

**A self-hosted assistant that runs a home lab and a Windows PC, watches what matters, and decides for itself with plain math instead of paid AI tokens.**

![Python](https://img.shields.io/badge/python-3.14-3776AB?logo=python&logoColor=white)
![MCP](https://img.shields.io/badge/protocol-MCP-black)
![Proxmox](https://img.shields.io/badge/lab-Proxmox-E57000?logo=proxmox&logoColor=white)
![Cost](https://img.shields.io/badge/running%20cost-%240%20tokens-2ea44f)
![License](https://img.shields.io/badge/license-PolyForm%20Noncommercial-blue)

[Architecture](#architecture) · [The brain](#the-brain-how-it-decides) · [The math](#the-math) · [Safety](#safety-it-never-clicks-blind) · [Tools](#tools) · [Setup](#setup) · [Deep dive →](docs/ARCHITECTURE.md) · [Task board & autonomy report](docs/REPORT-2026-12-10-task-board.md)

</div>

---

## What it does

| | |
|---|---|
| 🖥️ **Drives the PC** | Opens apps, clicks buttons by name or by on-screen text, fills forms, and replays saved recipes for free. |
| 🛰️ **Watches the lab** | Checks the router, both Proxmox nodes and the internet every minute, and warns *before* something gets slow. |
| 🔔 **Proactive** | Rules in plain English ("tell me when pve2 goes down", "digest at 8am"). Fires on change, not on every tick. |
| 🧠 **Learns what you care about** | A local embedding memory (Ollama, free) learns from 👍/👎 taps on your phone. The more you tap, the fewer model calls it makes. |
| 🎵 **Instant music** | "Play me one of my favorite songs" answers in ~0.5 s with the song name (from your YouTube Music Recap); the music follows. |
| 🎓 **Unplugs its own AI** | Local math runs next to the free models in shadow mode and takes over once it proves itself (95% confidence bound). |
| 📊 **Grades itself** | An hourly scorecard covering success, cost, reuse, precision and calibration. |
| ☀️ **Morning brief** | Optional Claude planner at 07:00 that combines lab state, mail and calendar into one email. Uses under 1% of the plan per run. |

---

## Schematics

| Whole system | Inside the VM |
|:---:|:---:|
| ![Whole-system schematic](docs/schematics/1-whole-system.svg) | ![VM internals schematic](docs/schematics/2-vm-internals.svg) |
| **Event math pipeline** | **Planner cost** |
| ![Event math pipeline](docs/schematics/3-event-math-pipeline.svg) | ![Planner cost schematic](docs/schematics/4-planner-cost.svg) |

Purple = Jarvis · teal = network, hosts and free parts · gray = outside services. Live diagrams and full math are below and in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

---

## Architecture

```mermaid
flowchart LR
  subgraph Phone
    N[ntfy app<br/>pushes + 👍/👎]
  end
  subgraph Cloud
    CF[Cloudflare tunnel]
    NT[ntfy.sh]
    FREE[Free models<br/>groq → qwen → gemini → openrouter]
    CL[Claude planner<br/>07:00 optional]
  end
  subgraph Lab["Home lab"]
    R[Router]
    P1[pve1]
    P2[pve2]
    subgraph VM["Jarvis VM"]
      MCP[server.py<br/>MCP tools]
      AUT[autonomy.py<br/>rules · memory · judge]
      ALR[alerts.py<br/>EMA latency]
      OLL[ollama<br/>local fallback]
      DATA[(data/)]
    end
    subgraph PC["Windows PC"]
      AG[PC agent<br/>SSH reverse tunnel]
      UI[UI Automation + OCR]
    end
  end
  CL --> CF --> MCP --> AG --> UI
  AUT --> FREE & OLL
  AUT <--> DATA
  ALR --> R & P1 & P2
  AUT & ALR -- push --> NT --> N
  N -- feedback --> NT --> AUT
```

**Three layers, cheapest first:**

1. **Math** (local embeddings, entropy, moving averages) runs on every event and costs nothing.
2. **Free models** (Groq → … → local Ollama) are called only when the math is unsure.
3. **Claude** is optional: one planning run a day, or when you ask it something directly.

---

## The brain: how it decides

```mermaid
flowchart TB
  E[event: page changed · app opened · host down · timer] --> F["embedding v<br/>(nomic-embed-text, local)"]
  F --> B["memory probe → p"]
  B --> H{"H(p) < 0.47 bits?<br/>(p > 0.9 or p < 0.1)"}
  H -- sure --> D{p > 0.5?}
  D -- yes --> PUSH[📱 push with 👍/👎]
  D -- no --> DROP[drop as noise]
  H -- unsure --> J[free-model judge]
  J -- important --> PUSH
  J -- noise --> DROP
  J -- "label × 0.5" --> L[(learn)]
  J -- failed --> Q[review queue → morning brief]
  PUSH -- "your tap × 1.0" --> L
  L --> B
```

The loop shrinks over time: every judge answer and every tap is stored in the memory, so it becomes "sure" more often and skips the model call.

---

## The math

| Piece | Equation | What it does |
|---|---|---|
| **Embedding** | $v=e(x)/\lVert e(x)\rVert$, $e$ = `nomic-embed-text` on the VM's Ollama (768-d, URLs removed) | Turns the event text into meaning. Local and free; nothing leaves the VM. |
| **Centroids** | $\mu_c=\sum_{i:\,y_i=c}\lambda_i v_i$, over the examples of **this rule** only | Where past useful (1) and noise (0) events of this rule sit. |
| **Probe score** | $s(v)=\cos(v,\mu_1)-\cos(v,\mu_0)$ | Closer to useful or to noise. The difference cancels what every event of a page shares. |
| **Calibration** | $\hat p=\sigma(a\,s+b)$; $a,b$ by Newton on leave-one-out scores, penalty $0.01\,a^2$ | Turns the score into a probability honestly: each example is scored without itself. |
| **Evidence shrink** | $p=\dfrac{1+N\hat p}{2+N},\quad N=\sum_i\lambda_i$ | Little evidence keeps $p$ near 0.5, so a new rule always asks the judge first. One class seen so far: $p=\frac{1+N_1}{2+N}$. |
| **Entropy gate** | $H(p)=-p\log_2p-(1-p)\log_2(1-p)<0.47$ | Decides alone only when at least 90% sure either way. |
| **Learning** | store $(v,\,y,\,\lambda)$, $\lambda\in\{1,\ 0.5\}$, newest 1000 kept | Your taps count twice as much as the judge's answers. Ollama down: $p=0.5$, the judge decides. |
| **Latency baseline** | $m\mathrel{+}=\alpha d,\quad v\leftarrow(1-\alpha)(v+\alpha d^2),\quad \alpha=0.05$ | Each host's normal speed and its jitter. |
| **Slow test** | $x>m+\max(3\sigma,\ 20\text{ms},\ m)$ | Slow means 3σ out, at least 20 ms, and double normal, for 2 minutes. |
| **Loop guard** | $s_t=\text{hash}(\text{window},\text{step},\text{result})$, stop if any $s_t$ appears 3× | Failed jobs stop in ~30 s instead of the 105 s timeout. |
| **Provider health** | per provider $m,\sigma$ (EMA) and failure rate over last 10; timeout $=\max(10, m+4\sigma)$ s | A failing free model drops to the back of the line; a hung one is cut early. |
| **Router** | TF-IDF (char 3-grams + words), $\cos(q,x)=\frac{q\cdot x}{\lVert q\rVert\lVert x\rVert}\ge\tau$ and gap $\ge 0.15$ | Maps "put on my favs" to a known command in <1 ms; else leaves it to the AI. $\tau$ starts at 0.55 and rises above any confirmed wrong match. |
| **Build/action pick** | $z=\ln\frac{N_b+1}{N_a+1}+\frac{1}{n^{0.75}}\sum_w \ln\frac{P(w\mid b)}{P(w\mid a)}$ (multinomial NB, tempered) | Skips the spec model call for plain action jobs. Tempering: Brier 0.108 → 0.040, confident errors 6 → 1. |
| **Takeover bar** | Wilson 95% lower bound $a_{lo}\ge 0.95$ over ≥30 shadow samples | Local math replaces a model only after ~73+ straight agreements on live data. |
| **Scorecard** | $S=\tfrac{\text{ok}}{\text{runs}},\ C=\tfrac{\text{tokens}}{\text{ok}},\ R=\tfrac{\text{recipe}}{\text{runs}},\ P=\tfrac{\text{liked}}{\text{rated}},\ B=\tfrac1n\sum(p_i-y_i)^2$ | How smart it is: success, cost, reuse, precision, calibration. |

> [!NOTE]
> **Worked example.** On a "Grades" page watch, "Final grade posted" and "Cookie banner updated" embed at cosine 0.91 because the page wording dominates, so no similarity threshold can tell them apart. The centroid difference $s$ cancels that shared part. In a simulation with 24 real embedded events (12 grade posts, 12 kinds of page noise, 200 events, 12 runs), the memory asked the judge about 26 times, then decided alone, with 0 confident mistakes in 2,400 decisions. It also decided 20 of 24 never-seen texts confidently, all correctly. A brand-new rule starts at $p = 0.5$, $H = 1$ bit, so it always asks first.
> Self-check: `venv/bin/python autonomy.py`

> [!TIP]
> **Slow warning example.** pve2 normally answers in $m = 8.76$ ms with $\sigma \approx 1$, so the warning line is $8.76 + \max(3, 20, 8.76) = 28.8$ ms. A 21 ms blip stays quiet. Two minutes at 35 ms pushes "pve2 is getting slow".

Full derivations, diagrams and measured costs are in **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**.

---

## Learning to unplug the models

```mermaid
flowchart LR
  G[goal] --> L[local math<br/>router · memory]
  G --> M[free model]
  L -- shadow guess --> C[(college.jsonl<br/>every decision)]
  M -- real answer --> C
  C --> W{"Wilson low ≥ 95%?"}
  W -- no --> M
  W -- yes --> T[local takes over<br/>0 model calls]
```

Every decision is logged as local or model in `data/college.jsonl`. Local math guesses alongside the model and gets graded. A capability switches to local only when the 95% lower confidence bound of its agreement reaches 95%. Progress appears under **Local readiness** in the hourly scorecard.

**Proof on real history** (leave-one-out, 82 past goals and 62 labels):
- **Router:** 10/10 correct routes and 0 false routes. Real commands score cosine ≥ 0.61; look-alikes score ≤ 0.42.
- **Build/action pick:** right 53/54 times when it says "action" (Wilson low 90%).

Both stay in shadow until live data clears 95%.

---

## Safety: it never clicks blind

Every click and keypress on the PC passes a guard first:

```mermaid
flowchart LR
  A[step] --> T[read window title<br/>+ Chrome URL / OCR text]
  T --> X{contains expect?}
  X -- no --> STOP[⛔ refuse, nothing clicked]
  X -- yes --> C{same window<br/>as last step?}
  C -- no --> STOP
  C -- yes --> GO[✅ click / type]
  GO --> W["report: in 'title' at url"]
```

- `click_text`, `click_screen_text` and `fill_text` take `expect="..."`, and `run_steps` takes an `expect:<text>` step.
- `free_task` refuses to type if the front window changed since its last step.
- The loop guard stops a job that repeats the same step with the same result 3 times.
- The server never runs free-model code changes on itself. Fixes are restarts and rollbacks only.

---

## Tools

<details>
<summary><b>MCP tools exposed by <code>server.py</code></b></summary>

| Tool | Purpose |
|---|---|
| `free_task` / `do_task` | Do a goal on the PC with free models, saving it as a 0-token recipe. |
| `run_steps` | A deterministic step list (`url:`, `click:`, `type:`, `key:`, `expect:` …). |
| `click_text` · `click_screen_text` · `fill_text` · `type_into` | Guarded clicks and typing by UI name or OCR. |
| `read_screen_text` · `wait_for_text` · `list_clickables` · `focus_app` | Look at the screen. |
| `watch` | Add, list or remove proactive rules in plain English. |
| `recipes` · `last_result` · `cancel_task` | Manage saved jobs. |
| `lab_status` · `stop_everything` | Lab health at a glance; emergency stop. |
| `claude_usage` · `reverse_engineer` | Usage meter and helpers. |

</details>

<details>
<summary><b>Timers on the VM</b></summary>

| Timer | Every | Does |
|---|---|---|
| `jarvis-alerts` | 1 min | Host checks, EMA slow warning, autonomy tick, phone commands |
| `jarvis-watchdog` | 5 min | Snapshot good code, restart or roll back if down |
| `jarvis-selftest` | 04:00 | Checks models, services and the PC tunnel |
| scorecard | hourly | Writes `data/scorecard.txt` |

</details>

<details>
<summary><b>Repo layout</b></summary>

```
server.py        MCP server (tools/ auto-loaded)
autonomy.py      rules, triggers, embedding memory, entropy gate, judge, feedback, scorecard + readiness
localbrain.py    TF-IDF router, tempered Bayes build/action pick, Wilson takeover bar
alerts.py        1-min lab checks + EMA latency
free_task.py     PC automation loop with the window guard
vm_task.py       VM jobs (disabled by policy)
pc/              scripts pushed to the PC (uiclick, ocrclick, push.py)
tools/           one file per MCP tool
hud.py hud.html  live HUD
deploy.sh        test on :8799 → commit → push → restart
docs/            architecture + math
INDEX.md         auto-generated function index
```

</details>

---

## Setup

Two halves: a **Linux VM** (MCP server, HUD, alerts, local math) and a **Windows PC** (a small agent reached over an SSH tunnel). Full steps with a check after each one are in **[SETUP.md](SETUP.md)**.

**Easiest:** open Claude Code or Codex in a clone of this repo and paste the prompt from SETUP.md ("📋 Copy this prompt"). It does the install, asks you for every key and setting, and verifies each step.

You'll need a domain on Cloudflare (free plan is fine), a free [Groq](https://console.groq.com) key (Gemini and OpenRouter are optional backups), and the [ntfy](https://ntfy.sh) app for phone alerts.

## Deploy

```bash
sudo /opt/jarvis-mcp/deploy.sh "what changed"
```

This starts a candidate server on port 8799 and runs the smoke tests. If they pass, it commits, pushes and restarts. If not, nothing changes.

## License

**[PolyForm Noncommercial 1.0.0](LICENSE).** You may read, learn from, and run this for personal, research, hobby or other noncommercial purposes. **Commercial use of any kind (selling it, using it in a business, building a paid product or service on it) requires written permission from the author.** Open an issue to ask.

Site-specific settings (domain, LAN addresses, location) live in `local.json`, which is never committed. Copy `local.example.json` to start.

<div align="center"><sub>© 2026 officialfshot-web · PolyForm Noncommercial · built with Claude Code</sub></div>
