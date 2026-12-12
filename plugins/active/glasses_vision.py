"""Glasses vision: free models on the Victus look at the newest glasses frame. Images never go to Claude.

moondream (Victus GPU, ~0.4 s) answers by default; qwen2.5vl:3b (Victus CPU, ~10 s) reads text and judges
watch rules when the local math is unsure. Equations follow the Jarvis math table (docs): TF-IDF router,
probe score, leave-one-out calibration, evidence shrink, entropy gate, EMA latency, provider timeout, Wilson takeover.
"""
import base64, hashlib, json, math, os, re, threading, time, urllib.request
from collections import Counter
from pathlib import Path

VICTUS = "http://127.0.0.1:11435"  # Victus Ollama through its SSH reverse tunnel (Ollama stays localhost-only there)
LOCAL = "http://127.0.0.1:11434"   # VM Ollama, embeddings only
FRAME = Path("/home/jarvis/work/glasses/latest.jpg")
STATE = Path("/home/jarvis/work/glasses/vision_state.json")
FAST, DETAIL = "moondream", "qwen2.5vl:3b"
# Measured 10 Dec 2026 on the Victus (16 GB RAM, 4 GB GPU): qwen2.5vl warm answers in 0.8-1.1 s, but a cold load takes
# ~120 s; moondream (GPU) returns an empty answer to 11 of 12 direct questions yet describes a frame in ~0.5-1 s.
# Both fit loaded together (10.2 GB RAM + 1 GB VRAM). So: questions go to a WARM qwen; frames arriving warm it up;
# while it loads, moondream's description answers at once instead of making the user wait ~2 minutes.
_warming = threading.Lock()
# num_thread 4: leave CPU for the Victus's Jarvis agent. num_gpu 0: qwen runs on the CPU anyway (10 GB, 4 GB GPU), and
# letting it try the GPU evicted moondream, so a cold quick look took 84 s. warm() loads with the same, so no reload.
DETAIL_OPTS = {"num_thread": 4, "num_gpu": 0}
ALPHA, GATE_H, GAP, TAU, Z = 0.05, 0.47, 0.15, 0.55, 1.96
_lock = threading.Lock()

# ---------- pure math (no network) ----------

def sigmoid(x):
    return 1 / (1 + math.exp(-max(-60.0, min(60.0, x))))

def entropy(p):
    return 0.0 if p in (0.0, 1.0) else -p * math.log2(p) - (1 - p) * math.log2(1 - p)

def wilson_lo(k, n):
    if n == 0:
        return 0.0
    p = k / n
    return (p + Z * Z / (2 * n) - Z * math.sqrt(p * (1 - p) / n + Z * Z / (4 * n * n))) / (1 + Z * Z / n)

def shrink(p_hat, n):
    return (1 + n * p_hat) / (2 + n)

def ema_update(h, x):
    """m += a*d, v <- (1-a)(v + a*d^2). Samples already 'slow' are not learned, so a slowdown never becomes normal."""
    if h["n"] >= 5 and x > h["m"] + max(3 * math.sqrt(h["v"]), 0.02, h["m"]):
        return False
    d = x - h["m"]
    if h["n"] == 0:
        h["m"] = x
    else:
        h["m"] += ALPHA * d
        h["v"] = (1 - ALPHA) * (h["v"] + ALPHA * d * d)
    h["n"] += 1
    return True

def provider_timeout(h):
    return max(10.0, h["m"] + 4 * math.sqrt(h["v"]))

def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))

def _centroid(ex, cls, skip=-1):
    mu = None
    for i, (v, y, lam) in enumerate(ex):
        if y == cls and i != skip:
            mu = [lam * x for x in v] if mu is None else [m + lam * x for m, x in zip(mu, v)]
    return mu

def _cos(v, mu):  # v is unit length
    n = math.sqrt(_dot(mu, mu))
    return _dot(v, mu) / n if n else 0.0

def probe(v, ex, skip=-1):
    m1, m0 = _centroid(ex, 1, skip), _centroid(ex, 0, skip)
    return None if m1 is None or m0 is None else _cos(v, m1) - _cos(v, m0)

def calibrate(ex):
    """a, b for p = sigmoid(a*s + b), Newton on leave-one-out scores, penalty 0.01*a^2, weights lambda."""
    pts = [(s, y, lam) for i, (v, y, lam) in enumerate(ex) if (s := probe(v, ex, i)) is not None]
    if len({y for _, y, _ in pts}) < 2:
        return None
    a, b = 1.0, 0.0
    for _ in range(30):
        ga, gb, haa, hab, hbb = 0.02 * a, 0.0, 0.02, 0.0, 1e-6
        for s, y, lam in pts:
            p = sigmoid(a * s + b)
            r, w = lam * (p - y), lam * p * (1 - p)
            ga, gb = ga + r * s, gb + r
            haa, hab, hbb = haa + w * s * s, hab + w * s, hbb + w
        det = haa * hbb - hab * hab
        if det <= 1e-12:
            break
        da, db = (hbb * ga - hab * gb) / det, (haa * gb - hab * ga) / det
        a, b = a - da, b - db
        if abs(da) + abs(db) < 1e-6:
            break
    return a, b

def probability(v, ex):
    """Evidence-shrunk probability the event is a YES for this rule; 0.5 with no evidence or no embedding."""
    if v is None or not ex:
        return 0.5
    n = sum(lam for _, _, lam in ex)
    classes = {y for _, y, _ in ex}
    if len(classes) == 1:
        return shrink(1.0 if 1 in classes else 0.0, n)
    ab, s = calibrate(ex), probe(v, ex)
    p_hat = sigmoid(ab[0] * s + ab[1]) if ab and s is not None else 0.5
    return shrink(p_hat, n)

# ---------- router: TF-IDF (char 3-grams + words), cosine >= TAU and gap >= GAP ----------

FAST_EX = ["what's in front of me", "what am i looking at", "what is this", "what's that", "is anyone there",
           "who is there", "what color is it", "describe the scene", "where am i", "what do you see"]
DETAIL_EX = ["read this", "what does it say", "read the text", "what's written here", "read the label",
             "what does the sign say", "read the screen", "what's the price", "describe this in detail",
             "translate this", "how many are there", "what brand is this", "read any text you can see",
             "can you read that", "what's on the sign", "what's on the screen", "read it to me", "what does that say"]
_EX = [(x, FAST) for x in FAST_EX] + [(x, DETAIL) for x in DETAIL_EX]

def _feats(t):
    t = " " + re.sub(r"[^a-z0-9 ]", "", t.lower()) + " "
    return Counter([t[i:i + 3] for i in range(len(t) - 2)] + t.split())

_DF = Counter(f for x, _ in _EX for f in _feats(x))

def _tfidf(t):
    v = {f: c * (math.log((1 + len(_EX)) / (1 + _DF[f])) + 1) for f, c in _feats(t).items()}
    n = math.sqrt(sum(x * x for x in v.values())) or 1.0
    return {f: x / n for f, x in v.items()}

_EXV = [(_tfidf(x), m) for x, m in _EX]

def route(q):
    qv = _tfidf(q)
    best = {FAST: 0.0, DETAIL: 0.0}
    for ev, m in _EXV:
        best[m] = max(best[m], sum(x * ev.get(f, 0.0) for f, x in qv.items()))
    top, other = (DETAIL, FAST) if best[DETAIL] > best[FAST] else (FAST, DETAIL)
    if best[top] >= TAU and best[top] - best[other] >= GAP:
        return top
    return FAST  # unsure: the cheap model answers

# ---------- state and network ----------

def _load():
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {"health": {}, "rules": {}}

S = _load()

def _save():
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(S))
    tmp.replace(STATE)

def _http(base, path, body=None, timeout=10.0):
    req = urllib.request.Request(base + path, json.dumps(body).encode() if body is not None else None,
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())

def _health(model):
    return S["health"].setdefault(model, {"m": 0.0, "v": 0.0, "n": 0, "last": []})

def _fail_rate(model):
    last = _health(model)["last"]
    return sum(last) / len(last) if last else 0.0

def _ask(model, prompt, b64, n=80, kind="look"):
    full = model if ":" in model else model + ":latest"
    try:
        loaded = full in {m["name"] for m in _http(VICTUS, "/api/ps", timeout=5).get("models", [])}
    except (OSError, ValueError):
        loaded = False
    h = _health(f"{model}/{kind}")  # short yes/no and full answers get separate speed records
    timeout = provider_timeout(h) if loaded and h["n"] >= 5 else 150.0  # a cold load takes up to ~90 s
    opts = {"num_predict": n, "temperature": 0.2}
    if model == DETAIL:
        opts.update(DETAIL_OPTS)
    t0 = time.time()
    try:
        r = _http(VICTUS, "/api/generate", {"model": model, "prompt": prompt, "images": [b64], "stream": False,
                                             "keep_alive": -1, "options": opts}, timeout)
    except (OSError, ValueError):
        h["last"] = (h["last"] + [1])[-10:]
        raise
    h["last"] = (h["last"] + [0])[-10:]
    if loaded:
        ema_update(h, time.time() - t0)
    a = r["response"].strip()
    if not a:
        h["last"][-1] = 1
        raise ValueError(f"{model} gave an empty answer")
    return a

def _loaded(model):
    full = model if ":" in model else model + ":latest"
    try:
        return full in {m["name"] for m in _http(VICTUS, "/api/ps", timeout=5).get("models", [])}
    except (OSError, ValueError):
        return False

def warm():
    """Load qwen in the background if it isn't (called when a glasses frame arrives). Returns True if already warm."""
    if _loaded(DETAIL):
        return True
    if _warming.acquire(blocking=False):  # one load at a time
        def load():
            try:
                # no prompt: load only. Options must match _ask's (num_thread), or Ollama reloads the model (~100 s)
                _http(VICTUS, "/api/generate", {"model": DETAIL, "keep_alive": -1, "options": DETAIL_OPTS}, 180)
            except (OSError, ValueError):
                pass
            finally:
                _warming.release()
        threading.Thread(target=load, daemon=True).start()
    return False

def _embed(text):
    try:
        v = _http(LOCAL, "/api/embeddings", {"model": "nomic-embed-text",
                                             "prompt": re.sub(r"https?://\S+", "", text)}, 30)["embedding"]
    except (OSError, ValueError, KeyError):
        return None  # Ollama down: p stays 0.5 and the judge decides
    n = math.sqrt(_dot(v, v)) or 1.0
    return [round(x / n, 5) for x in v]

def _frame():
    if not FRAME.exists():
        raise FileNotFoundError("no glasses frame yet: start streaming in the Jarvis Glasses app")
    img = FRAME.read_bytes()
    return img, time.time() - FRAME.stat().st_mtime

# ---------- what Jarvis and the phone call ----------

# Reading text is the one thing the small local models do badly, so only "read this"-type questions send the frame
# to Gemini Flash (cloud, much sharper). Everything else stays on the Victus. Gemini failing falls back to local.
READ = re.compile(r"\b(read|reading|say|says|said|written|writing|text|words?|sign|label|menu|price|cost|"
                  r"spell|letters?|numbers?|code|title|name on|screen say|ingredients|receipt|address)\b", re.I)


# "Look at this" / "what am I looking at" also go to Gemini; what it identifies is kept for 3 minutes so follow-up
# questions stay on the local model but start from Gemini's answer (sharp once, cheap after).
LOOK_AT = re.compile(r"\b(look at (?:this|that|it)|what am i looking at|what(?:'s| is) (?:this|that)|what do you see|"
                     r"identify|recogni[sz]e|tell me about (?:this|that))\b", re.I)
CTX_TTL = 180


def _gemini_read(question, b64):
    import free_task as ft
    key = os.environ.get("GEMINI_API_KEY", "")
    if not key:
        raise RuntimeError("no GEMINI_API_KEY")
    body = {"contents": [{"role": "user", "parts": [
        {"inline_data": {"mime_type": "image/jpeg", "data": b64}},
        {"text": question + " Name exactly what it is (brand, model, place or person's role) and read any visible "
                 "text where it matters. Answer in one to three short sentences, spoken style, no markdown."}]}],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 400}}
    r = ft._post(f"https://generativelanguage.googleapis.com/v1beta/models/{ft.GEMINI2_MODEL}:generateContent",
                 body, {"x-goog-api-key": key}, 12)
    cand = r["candidates"][0]
    text = "".join(p.get("text", "") for p in cand.get("content", {}).get("parts", []) if not p.get("thought")).strip()
    try:
        ft._count("gemini", tokens=int(r.get("usageMetadata", {}).get("totalTokenCount", 0)))
    except Exception:
        pass
    if not text:
        raise ValueError("empty Gemini answer")
    return text


def look(question="What is in front of me?"):
    """Answer a question about the newest glasses frame with the right local model."""
    with _lock:
        try:
            img, age = _frame()
        except FileNotFoundError as e:
            return str(e)
        key = hashlib.sha1(img).hexdigest() + "|" + question.strip().lower()
        if S.get("cache", {}).get("key") == key:  # loop guard: same frame, same question
            return S["cache"]["answer"] + " (same frame)"
        b64, err = base64.b64encode(img).decode(), None
        if READ.search(question) or LOOK_AT.search(question):
            t0 = time.time()
            try:
                g = _gemini_read(question, b64)
                S["gem_ctx"] = {"t": time.time(), "text": g}
                ans = f"{g} [gemini, {time.time() - t0:.1f} s]"
                S["cache"] = {"key": key, "answer": ans}
                _save()
                return ans
            except Exception as e:  # noqa: BLE001 - local models still answer
                err = e
        warm_now = warm()
        # warm qwen answers (~1 s, reads text too); cold, moondream describes now while qwen loads in the background
        # cold: never wait on the ~120 s load inside this request (Cloudflare cuts at 100 s)
        order = [DETAIL, FAST] if warm_now else [FAST]
        for m in order:
            try:
                t0 = time.time()
                if m == FAST:
                    a = _ask(FAST, "Describe this image.", b64, 120, kind="describe")
                    if not warm_now:
                        a = "Quick look while my detailed vision warms up: " + a
                else:
                    ctx = S.get("gem_ctx") or {}
                    pre = (f"A sharper model just identified this as: {ctx['text']} Use that. "
                           if time.time() - ctx.get("t", 0) < CTX_TTL else "")
                    a = _ask(DETAIL, pre + question + " Answer in one or two sentences.", b64)
            except (OSError, ValueError, KeyError) as e:
                err = e
                continue
            stale = f", frame {age:.0f} s old: is the glasses app streaming?" if age > 30 else ""
            ans = f"{a} [{m}, {time.time() - t0:.1f} s{stale}]"
            if m == DETAIL:  # a quick look isn't cached: asking again once qwen is warm gets the full answer
                S["cache"] = {"key": key, "answer": ans}
            _save()
            return ans
        _save()
        if not warm_now:
            return "My vision is warming up on the Victus. Ask again in about two minutes."
        return f"Vision unavailable: the Victus isn't answering ({err}). Is it on, awake and online?"

def watch(rule):
    """Check the newest frame for a rule ('a person at the door'). Local math decides when sure, else qwen judges."""
    with _lock:
        try:
            img, age = _frame()
            b64 = base64.b64encode(img).decode()
            desc = _ask(FAST, "Describe what you see in one sentence.", b64, 60, kind="describe")
        except (OSError, ValueError, KeyError, FileNotFoundError) as e:
            return f"Vision unavailable: {e}"
        R = S["rules"].setdefault(rule, {"ex": [], "agree": 0, "n": 0})
        v = _embed(desc)
        p = probability(v, R["ex"])
        if entropy(p) < GATE_H or (R["n"] >= 30 and wilson_lo(R["agree"], R["n"]) >= 0.95):
            yes, who = p >= 0.5, "local math"
        else:
            try:
                ans = _ask(DETAIL, f"Look at the image. Answer only yes or no: {rule}?", b64, 3, kind="judge")
            except (OSError, ValueError, KeyError):
                yes, who = p >= 0.5, "local math (judge unreachable)"
            else:
                yes, who = ans.strip().lower().startswith("y"), "qwen judge"
                R["n"] += 1
                R["agree"] += int((p >= 0.5) == yes)
                if v is not None:
                    R["ex"] = (R["ex"] + [[v, int(yes), 0.5]])[-1000:]
        S["last"] = {"rule": rule, "v": v}
        _save()
        return f"{'YES' if yes else 'no'} ({rule}) p={p:.2f}, decided by {who}: {desc}"

def feedback(rule, correct_answer_is_yes):
    """Your label for the last watch check of this rule; counts twice as much as the judge's."""
    with _lock:
        last = S.get("last") or {}
        if last.get("rule") != rule or last.get("v") is None:
            return "No recent check of that rule to label. Run glasses_watch first."
        R = S["rules"].setdefault(rule, {"ex": [], "agree": 0, "n": 0})
        R["ex"] = (R["ex"] + [[last["v"], int(bool(correct_answer_is_yes)), 1.0]])[-1000:]
        _save()
        return f"Learned. {rule}: {len(R['ex'])} examples."

def status():
    with _lock:
        out = []
        for m, h in S["health"].items():
            out.append(f"{m}: {h['m']:.2f} s +/- {math.sqrt(h['v']):.2f}, timeout {provider_timeout(h):.0f} s, "
                       f"fails {_fail_rate(m):.0%} of last {len(h['last'])}")
        for r, R in S["rules"].items():
            out.append(f"rule '{r}': {len(R['ex'])} examples, local agrees with judge {R['agree']}/{R['n']} "
                       f"(takeover at Wilson >= 0.95: {wilson_lo(R['agree'], R['n']):.2f})")
        try:
            out.append(f"newest frame {time.time() - FRAME.stat().st_mtime:.0f} s old")
        except OSError:
            out.append("no frame yet")
        return "\n".join(out) or "no data yet"

def register(mcp):
    @mcp.tool()
    def glasses_look(question: str = "What is in front of me?") -> str:
        """Answer a question about what the user's Meta glasses see right now, using free local models on the Victus.
        Returns short text only; the image never reaches Claude."""
        return look(question)

    @mcp.tool()
    def glasses_watch(rule: str) -> str:
        """Check the glasses' current view for a rule, e.g. 'a person at the door'. Learns from glasses_feedback."""
        return watch(rule)

    @mcp.tool()
    def glasses_feedback(rule: str, correct_answer_is_yes: bool) -> str:
        """Tell the watcher the right answer for its last check of this rule, so it learns."""
        return feedback(rule, correct_answer_is_yes)

    @mcp.tool()
    def glasses_vision_status() -> str:
        """Speed, timeouts and failures of the glasses vision models, and what each watch rule has learned."""
        return status()

if __name__ == "__main__":  # self-check of the math: python3 glasses_vision.py
    assert entropy(0.9) < GATE_H < entropy(0.89) and entropy(0.5) == 1.0
    assert wilson_lo(73, 73) >= 0.95 > wilson_lo(72, 72)
    assert shrink(0.0, 0) == 0.5 and abs(shrink(1.0, 8) - 0.9) < 1e-9
    h = {"m": 0.0, "v": 0.0, "n": 0, "last": []}
    for x in [1.0, 1.1, 0.9, 1.0, 1.05, 0.95]:
        ema_update(h, x)
    assert 0.9 < h["m"] < 1.1 and not ema_update(h, 5.0) and h["m"] < 1.1  # slow sample not learned
    assert provider_timeout(h) == 10.0
    assert route("read the label on this") == DETAIL and route("what am I looking at") == FAST
    assert route("banana") == FAST and route("Read any text you can see") == DETAIL
    assert route("whats on the sign") == DETAIL and route("is someone there") == FAST
    e1, e0 = [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]
    ex = [[e1, 1, 1.0]] * 6 + [[e0, 0, 1.0]] * 6
    assert probability(e1, ex) > 0.75 > 0.25 > probability(e0, ex)
    assert probability(e1, []) == 0.5 and probability(None, ex) == 0.5
    assert abs(probability(e1, [[e1, 1, 1.0]] * 8) - 0.9) < 1e-9
    print("glasses_vision self-check OK")
