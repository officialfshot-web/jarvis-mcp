"""Local math that replaces free-model calls once it has proved itself (see free_task.dispatch / _run).

Router: char-3gram + word TF-IDF, cosine nearest neighbour over known commands.
  Acts only when cos >= TAU and the gap to the next different command >= GAP; else "ai" (falls through).
Mode: Bernoulli naive Bayes, P(build | goal words), add-one smoothing; decides only when entropy < SURE bits.
Both run in shadow first; they take over when the 95% Wilson lower bound of shadow agreement >= READY.
"""
import ast
import json
import math
import re
from pathlib import Path

TAU, GAP = 0.55, 0.15  # measured: real commands score >= 0.61, look-alike non-commands <= 0.42
SURE = 0.47  # bits = p above 0.9 or below 0.1
READY, MIN_N = 0.95, 30  # takeover bar; Wilson needs ~73 straight agreements to clear 0.95
EXAMPLES = Path("/home/jarvis/work/data/router_examples.json")  # learned paraphrases, label -> [phrases]

YT = {  # arg-less YouTube commands; search/volume need an argument and stay on the regex
    "favorites": ("play one of my favorite songs (YouTube Music Recap)",
                  ["play me one of my favorite songs", "play my favorites", "play something i like", "play my recap",
                   "put on my favorite music", "play a song i like", "play one of my favourite songs"]),
    "play_home": ("play the top video of my YouTube home feed",
                  ["play my youtube", "play youtube home", "play something from my youtube feed"]),
    "pause": ("pause the YouTube music or video", ["pause the music", "pause youtube", "pause the song", "pause the video"]),
    "resume": ("resume the paused YouTube music or video",
               ["resume the music", "unpause the music", "continue playing the music", "resume the song"]),
    "next": ("skip to the next song or video", ["next song", "skip this song", "play the next song", "skip to the next song"]),
    "status": ("say what song or video is playing", ["what's playing", "what song is this", "what is playing right now"]),
    "stop": ("close the YouTube player window", ["close youtube", "quit youtube", "close the youtube window"]),
}


def grams(t: str) -> list:
    t = " " + re.sub(r"\s+", " ", re.sub(r"[^a-z0-9' ]", " ", t.lower())).strip() + " "
    return [t[i:i + 3] for i in range(len(t) - 2)] + t.split()


class Router:
    def __init__(self, examples: dict):
        self.docs = [(k, d) for k, L in examples.items() for d in L]
        df: dict = {}
        for _, d in self.docs:
            for g in set(grams(d)):
                df[g] = df.get(g, 0) + 1
        n = len(self.docs)
        self.idf = {g: math.log((n + 1) / (c + 1)) + 1 for g, c in df.items()}
        self.unk = math.log(n + 1) + 1
        self.vecs = [(k, self.vec(d)) for k, d in self.docs]

    def vec(self, t: str) -> dict:
        tf: dict = {}
        for g in grams(t):
            tf[g] = tf.get(g, 0) + 1
        v = {g: c * self.idf.get(g, self.unk) for g, c in tf.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        return {g: x / norm for g, x in v.items()}

    def route(self, q: str, tau: float = TAU) -> tuple:
        """(label or "ai", best cosine, gap to the best different label)."""
        qv, best = self.vec(q), {}
        for k, v in self.vecs:
            best[k] = max(best.get(k, 0.0), sum(x * v.get(g, 0.0) for g, x in qv.items()))
        r = sorted(best.items(), key=lambda x: -x[1]) + [("", 0.0)]
        cos, gap = r[0][1], r[0][1] - r[1][1]
        return (r[0][0] if cos >= tau and gap >= GAP else "ai"), round(cos, 3), round(gap, 3)


def tau_from(rows: list) -> float:
    """Data-driven bar: any confirmed wrong claim lifts the bar just above its cosine (capped at 0.9), so the
    router can never repeat a known mistake at that strength. Confirmed-right claims never lower it below TAU."""
    bad = [r["cos"] for r in rows if r.get("cap") == "route" and r.get("agree") is False and r.get("cos") is not None]
    return round(min(0.9, max([TAU] + [c + 0.02 for c in bad])), 3)


def examples(recipes=()) -> dict:
    ex = {"yt:" + k: list(v[1]) for k, v in YT.items()}
    for key in recipes:
        ex.setdefault("recipe:" + key, []).append(key)
    try:
        for k, L in json.loads(EXAMPLES.read_text()).items():
            ex.setdefault(k, []).extend(L)
    except (OSError, ValueError):
        pass
    return ex


def learn_example(label: str, phrase: str) -> None:
    """Online k-NN: a confirmed paraphrase becomes a new neighbour."""
    try:
        d = json.loads(EXAMPLES.read_text()) if EXAMPLES.exists() else {}
    except ValueError:
        d = {}
    L = d.setdefault(label, [])
    if phrase.lower() not in (x.lower() for x in L):
        L.append(phrase[:200])
        d[label] = L[-50:]
        EXAMPLES.parent.mkdir(parents=True, exist_ok=True)
        EXAMPLES.write_text(json.dumps(d, indent=1))


def describe(label: str) -> str:
    kind, _, name = label.partition(":")
    return YT[name][0] if kind == "yt" and name in YT else f"do the saved task '{name}'"


# ---------- build vs action ----------
WORD = re.compile(r"\b[a-z][a-z']{2,}\b")


def words(goal: str) -> set:
    return set(WORD.findall(goal.lower()))


class Mode:
    """Multinomial naive Bayes: P(w | c) = (n_cw + 1) / (N_c + |V|). (A present-words-only Bernoulli variant
    scored 1/48 in leave-one-out: with 1 build vs 50 action labels its smoothing favoured the rare class.)"""

    def __init__(self, labeled: list):
        self.docs = {"build": 0, "action": 0}
        self.w = {"build": {}, "action": {}}
        self.tot = {"build": 0, "action": 0}
        for goal, mode in labeled:
            self.add(goal, mode)

    def add(self, goal: str, mode: str) -> None:
        self.docs[mode] += 1
        for x in WORD.findall(goal.lower()):
            self.w[mode][x] = self.w[mode].get(x, 0) + 1
            self.tot[mode] += 1

    def p_build(self, goal: str) -> float:
        V = len(set(self.w["build"]) | set(self.w["action"])) + 1
        ws = WORD.findall(goal.lower())
        ev = sum(math.log((self.w["build"].get(x, 0) + 1) / (self.tot["build"] + V))
                 - math.log((self.w["action"].get(x, 0) + 1) / (self.tot["action"] + V)) for x in ws)
        # tempering: words in one goal are not independent, so raw NB sums the same evidence many times and hits
        # p=1.0 on mistakes. Dividing by n^0.75 (leave-one-out on 62 real labels): Brier 0.108 -> 0.040,
        # confident errors 6 -> 1. The 0.75 was picked on that data (one parameter).
        z = math.log((self.docs["build"] + 1) / (self.docs["action"] + 1)) + ev / max(1.0, len(ws) ** 0.75)
        return 1 / (1 + math.exp(-max(-30.0, min(30.0, z))))


def entropy(p: float) -> float:
    return 0.0 if p <= 0 or p >= 1 else -(p * math.log2(p) + (1 - p) * math.log2(1 - p))


def mode_pick(m: Mode, goal: str) -> tuple:
    """("build"|"action"|"unsure", p_build)."""
    p = m.p_build(goal)
    return ("unsure" if entropy(p) >= SURE else "build" if p > 0.5 else "action"), round(p, 3)


def labels_from_log(lines) -> list:
    """(goal, mode) pairs from free_task.log: START goal=... and SPEC ... mode=... share a job id."""
    goals, out = {}, []
    for l in lines:
        m = re.search(r"\[(\d{8}-\d{6})\] START goal=(.+)$", l)
        if m:
            try:
                goals[m.group(1)] = ast.literal_eval(m.group(2))  # repr() of a str written by _log
            except Exception:
                goals[m.group(1)] = m.group(2).strip("'\"")
            continue
        m = re.search(r"\[(\d{8}-\d{6})\] SPEC via (?!local)\S+ (?:[\d.]+s )?mode=(build|action)", l)
        if m and m.group(1) in goals:
            out.append((goals[m.group(1)], m.group(2)))
    return out


def wilson_low(k: int, n: int, z: float = 1.96) -> float:
    if not n:
        return 0.0
    a = k / n
    return (a + z * z / (2 * n) - z * ((a * (1 - a) + z * z / (4 * n)) / n) ** 0.5) / (1 + z * z / n)


def shadow_ready(rows: list, cap: str) -> tuple:
    """(ready, agree, n) over the last 200 judged shadow rows of one capability."""
    R = [r for r in rows if r.get("cap") == cap and r.get("by") == "shadow" and r.get("agree") is not None][-200:]
    k = sum(bool(r["agree"]) for r in R)
    return (len(R) >= MIN_N and wilson_low(k, len(R)) >= READY), k, len(R)


def loo(labeled: list) -> dict:
    """Leave-one-out on the mode picker, per true class: {class: [decided, correct, unsure]}."""
    out = {"build": [0, 0, 0], "action": [0, 0, 0]}
    for i, (g, y) in enumerate(labeled):
        pick, _ = mode_pick(Mode(labeled[:i] + labeled[i + 1:]), g)
        c = out[y]
        if pick == "unsure":
            c[2] += 1
        else:
            c[0] += 1
            c[1] += pick == y
    return out


if __name__ == "__main__":
    r = Router(examples(["open notepad"]))
    pos = {"play me one of my favorite songs": "yt:favorites", "put on my favs": "yt:favorites",
           "play some of my favorite music": "yt:favorites", "pause the music please": "yt:pause", "resume": "yt:resume",
           "skip": "yt:next", "what song is playing": "yt:status", "open the notepad app": "recipe:open notepad",
           "close youtube": "yt:stop"}
    neg = ["pause the download in chrome", "build me a page", "open youtube and summarize the first video",
           "play lofi jazz on youtube", "what's the weather", "close chrome", "next tab in chrome", "open calculator",
           "play the first video on the homepage", "skip the intro of the video in vlc"]
    for q, want in pos.items():
        assert r.route(q)[0] == want, (q, r.route(q))
    for q in neg:
        assert r.route(q)[0] == "ai", (q, r.route(q))
    m = Mode([("build a cool page on my desktop", "build"), ("create an html file", "build"),
              ("open notepad", "action"), ("click the button in chrome", "action")] * 3)
    assert m.p_build("build a dashboard page") > 0.5 > m.p_build("open chrome and click it")  # right direction
    assert mode_pick(m, "build a dashboard page")[0] != "action" and mode_pick(m, "open chrome and click it")[0] != "build"
    assert tau_from([]) == TAU and tau_from([{"cap": "route", "agree": False, "cos": 0.7}]) == 0.72
    assert tau_from([{"cap": "route", "agree": False, "cos": 0.99}]) == 0.9 and r.route("put on my favs", 0.72)[0] == "ai"
    assert shadow_ready([{"cap": "mode", "by": "shadow", "agree": True}] * 80, "mode")[0]
    assert not shadow_ready([{"cap": "mode", "by": "shadow", "agree": True}] * 20, "mode")[0]
    assert labels_from_log(["x [20261201-000000] START goal='open notepad'",
                            "x [20261201-000000] SPEC via groq 1.2s mode=action ref=''"]) == [("open notepad", "action")]
    print("localbrain self-check ok")
