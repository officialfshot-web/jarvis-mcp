"""Token-free recipe matching: which saved recipe (if any) a new goal should replay.

A wrong replay runs the wrong actions on the PC, so it costs far more than a miss (a miss only means the AI plans
it, ~40 s). The matcher abstains unless the goal is clearly the same job:
  1. exact key, or
  2. a paraphrase: same action words (open/close/pause/... numbers, negations) and high word overlap, or
  3. a fill-in: the same words except one short span, and that span appears in a step's text, which is swapped
     ("search youtube radiohead live" replays the "khruangbin live" recipe with the new name).
Recipes with destructive commands only ever match exactly.
"""
import json
import random
import re
import time
from pathlib import Path

# Off: on real use 1 of 1 fill-in was wrong ("play user favourite songs" searched those words instead of running the
# favourites recipe); a wrong replay costs 10x a miss. Turn on only with real evidence it picks the right recipe.
FILL_INS = False
TAU, MARGIN = 0.75, 0.10  # calibrated by perf/eval_recipes.py (cost: wrong replay 10, miss 1)
PREFIX = re.compile(r"^(user asked by voice from their glasses |action mode |on this pc |on pc |on my pc |on lenovo )+")
FILLER = set("please jarvis can you could for me hey the a an now my it its to and then this that in on at of with "
             "from".split())
# words that change WHAT happens: they must be identical on both sides
CRIT = set("open close quit exit kill stop pause unpause resume play start mute unmute up down louder quieter "
           "delete remove every all any not no dont never next previous back forward minimize maximize new "
           "restart shutdown sleep lock search type click press enter tab window volume".split())
DANGER = re.compile(r"stop-process|taskkill|remove-item|\brm\b|\bdel\b|format-|shutdown|restart-computer|"
                    r"rd /s|rmdir|clear-content", re.I)
SLOT_FIELDS = ("text", "url", "command", "what")


# British -> American (and other spelling variants), so "favourite song" and "favorite song" are one goal
SPELL = {"favourite": "favorite", "colour": "color", "grey": "gray", "centre": "center", "theatre": "theater",
         "organise": "organize", "maximise": "maximize", "minimise": "minimize", "recognise": "recognize",
         "realise": "realize", "analyse": "analyze", "behaviour": "behavior", "programme": "program",
         "dialogue": "dialog", "licence": "license", "cancelled": "canceled", "travelling": "traveling",
         "fave": "favorite", "fav": "favorite", "pls": "please", "plz": "please", "vid": "video", "vids": "videos"}


def _spell(w: str) -> str:
    return SPELL.get(w) or (SPELL[w[:-1]] + "s" if w.endswith("s") and w[:-1] in SPELL else w)


def _norm(key: str) -> list:
    return [w for w in map(_spell, PREFIX.sub("", key).split()) if w not in FILLER]


def _danger(steps) -> bool:
    return any(DANGER.search(str(st.get("command", ""))) for st in steps if isinstance(st, dict))


def _slot(g: list, k: list):
    """g and k equal except one contiguous span (old in k, new in g)? -> (old, new) else None."""
    i = 0
    while i < min(len(g), len(k)) and g[i] == k[i]:
        i += 1
    j = 0
    while j < min(len(g), len(k)) - i and g[-1 - j] == k[-1 - j]:
        j += 1
    old, new = k[i:len(k) - j], g[i:len(g) - j]
    if not old or not new or len(old) > 4 or len(new) > 6 or i + j < 2:
        return None
    if CRIT & (set(old) | set(new)):
        return None  # the difference is an action word: a different job, not a fill-in
    return old, new


def _swap(steps: list, old: list, new_text: str):
    """Replace the old span inside step texts; None if it appears nowhere (then it is not a fill-in)."""
    pat = re.compile(r"[\W_+]+".join(re.escape(w) for w in old), re.I)
    out, hit = [], False
    for st in steps:
        st = dict(st)
        for f in SLOT_FIELDS:
            v = st.get(f)
            if isinstance(v, str) and pat.search(v):
                rep = new_text.replace(" ", "+") if f == "url" else new_text
                st[f] = pat.sub(lambda _m: rep, v)
                hit = True
        out.append(st)
    return out if hit else None


def find(key: str, recipes: dict, raw: str = "", fill_ins=None):
    """-> (matched key, steps to run, how) or None. how = 'exact' | 'paraphrase' | 'fill-in'."""
    fill_ins = FILL_INS if fill_ins is None else fill_ins
    if key in recipes:
        return key, recipes[key], "exact"
    g = _norm(key)
    if not g:
        return None
    scored = []
    for k, steps in recipes.items():
        if not isinstance(steps, list) or _danger(steps):
            continue
        kw = _norm(k)
        if not kw:
            continue
        sl = _slot(g, kw)
        if sl and fill_ins:
            new_words = sl[1]
            m = re.search(r"[\W_]+".join(re.escape(w) for w in new_words), raw, re.I) if raw else None
            swapped = _swap(steps, sl[0], m.group(0) if m else " ".join(new_words))
            if swapped:
                scored.append((1.0, k, swapped, "fill-in"))
            continue  # one span differs: a fill-in or a different job (another URL, another key), never a paraphrase
        a, b = set(g), set(kw)
        # a paraphrase may drop or reorder words, never add one: a new word ("ctrl" for "shift") is a new job
        if a - b or (CRIT & a) != (CRIT & b) or set(re.findall(r"\d+", key)) != set(re.findall(r"\d+", k)):
            continue
        scored.append((len(a & b) / len(a | b), k, steps, "paraphrase"))
    if not scored:
        return vector_find(key, recipes)
    scored.sort(key=lambda t: -t[0])
    uniq = []  # recipes with identical steps are one candidate: a tie between duplicates is not ambiguity
    for c in scored:
        if not any(same_steps(c[2], u[2]) for u in uniq):
            uniq.append(c)
    scored = uniq
    best = scored[0]
    lead = best[0] - (scored[1][0] if len(scored) > 1 else 0.0)
    if best[0] >= TAU and lead >= MARGIN:
        return best[1], best[2], best[3]
    return vector_find(key, recipes)


# ---- Bayes layer: is this replay likely to work? (pure math, no AI) ----
STATS = Path("/home/jarvis/work/data/pc_recipe_stats.json")
HALF_LIFE = 14 * 86400  # s: evidence this old counts half
GO = 10 / 11  # replay a near match only if P(right recipe) beats this: a wrong replay costs 10x a miss (see TAU)
RETIRE = 0.25  # P(works) below this: a failed replay (~1 s, then the AI) no longer pays; exact ones are dropped
POOL, SIM_MIN = 5.0, 0.3  # similar recipes lend at most 5 pseudo-counts, only if word overlap >= 0.3
# paraphrase: TAU was calibrated to clear GO (3 wrong ones switch them off); fill-in: 1 of 1 went wrong (~20 agreements on)
# vector: char-trigram cosine, only ever against recipes the user approved ("that worked"), so it starts trusted
HOW_PRIOR = {"paraphrase": (20.0, 1.0), "fill-in": (1.0, 2.0), "vector": (20.0, 1.0)}
APPROVAL_WEIGHT = 2.0  # "that worked" / "that didn't work" from the user counts as two outcomes
VEC_MIN, VEC_MARGIN = 0.80, 0.10


def load_stats(path=None):
    try:
        return json.loads((path or STATS).read_text())
    except (OSError, ValueError):
        return {"recipe": {}, "how": {}}


def _decayed(c, now):
    if not c:
        return 0.0, 0.0
    f = 0.5 ** (max(0.0, now - c["t"]) / HALF_LIFE)
    return c["s"] * f, c["f"] * f


def record(stats, kind, name, ok, now=None, path=None, weight=1.0):
    """Add one outcome (kind 'recipe' or 'how') with time decay, and save. weight 2 = the user's own verdict."""
    now = now or time.time()
    s, f = _decayed(stats.setdefault(kind, {}).get(name), now)
    stats[kind][name] = {"s": s + weight * bool(ok), "f": f + weight * (not ok), "t": now}
    p = path or STATS
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(stats))
    tmp.replace(p)


def approve(stats, name, ok, path=None):
    """The user said the last run of this recipe worked (ok) or didn't: double-weight outcome + approval count.
    Approved recipes can be matched by meaning (vector) and replay without the model screen check."""
    a = stats.setdefault("approved", {})
    a[name] = a.get(name, 0) + 1 if ok else 0
    if not a[name]:
        a.pop(name)
    record(stats, "recipe", name, ok, path=path, weight=APPROVAL_WEIGHT)


def approved(name, stats=None) -> bool:
    return bool((stats if stats is not None else _stats_cached()).get("approved", {}).get(name))


_SC = {"m": None, "v": {}}


def _stats_cached():
    """Stats re-read only when the file changed (a stat() call, ~10 microseconds)."""
    try:
        m = STATS.stat().st_mtime
    except OSError:
        return {}
    if m != _SC["m"]:
        _SC["m"], _SC["v"] = m, load_stats()
    return _SC["v"]


_VC = {}


def vec(text: str) -> dict:
    """Request as math: L2-normalised counts of character 3-grams of its normalised words (cached)."""
    v = _VC.get(text)
    if v is None:
        t = " " + " ".join(_norm(text)) + " "
        v = {}
        for i in range(len(t) - 2):
            g = t[i:i + 3]
            v[g] = v.get(g, 0) + 1
        n = sum(x * x for x in v.values()) ** 0.5 or 1.0
        v = {k: x / n for k, x in v.items()}
        if len(_VC) > 5000:
            _VC.clear()
        _VC[text] = v
    return v


def cosine(a: dict, b: dict) -> float:
    if len(a) > len(b):
        a, b = b, a
    return sum(x * b.get(k, 0.0) for k, x in a.items())


def vector_find(key: str, recipes: dict, stats=None):
    """-> (key, steps, 'vector') when the goal is clearly closest to ONE recipe the user approved, else None.
    Same safety guards as paraphrase: action words and numbers must be identical; destructive ones never match."""
    st = stats if stats is not None else _stats_cached()
    ok_names = [k for k in st.get("approved", {}) if k in recipes]
    if not ok_names:
        return None
    g = set(_norm(key))
    q = vec(key)
    nums = set(re.findall(r"\d+", key))
    scored = []
    for k in ok_names:
        steps = recipes[k]
        if not isinstance(steps, list) or _danger(steps):
            continue
        if (CRIT & g) != (CRIT & set(_norm(k))) or nums != set(re.findall(r"\d+", k)):
            continue
        scored.append((cosine(q, vec(k)), k, steps))
    if not scored:
        return None
    scored.sort(key=lambda t: -t[0])
    lead = scored[0][0] - (scored[1][0] if len(scored) > 1 and not same_steps(scored[1][2], scored[0][2]) else 0.0)
    if scored[0][0] >= VEC_MIN and lead >= VEC_MARGIN:
        return scored[0][1], scored[0][2], "vector"
    return None


def forget(stats, name, path=None):
    """New steps were saved under this key: their history starts with the AI's success."""
    stats.setdefault("recipe", {}).pop(name, None)
    record(stats, "recipe", name, True, path=path)


def sim(a: str, b: str) -> float:
    x, y = set(_norm(a)), set(_norm(b))
    return len(x & y) / len(x | y) if x and y else 0.0


def p_works(name, recipes, stats, now=None):
    """Posterior mean P(recipe works): Beta(1, 1) + evidence from similar recipes (scaled to <= POOL) + its own."""
    now = now or time.time()
    ps = pf = 0.0
    for k in recipes:
        if k != name:
            w = sim(name, k)
            if w >= SIM_MIN:
                s, f = _decayed(stats.get("recipe", {}).get(k), now)
                ps, pf = ps + w * s, pf + w * f
    scale = min(1.0, POOL / (ps + pf)) if ps + pf else 0.0
    s, f = _decayed(stats.get("recipe", {}).get(name), now)
    return (1 + scale * ps + s) / (2 + scale * (ps + pf) + s + f)


def template_evidence(recipes: dict):
    """(agree, disagree): leave-one-out over the saved recipes. For every pair whose goals differ in one span,
    does swapping that span in one recipe's steps give exactly the other's? Each pair is a free test of fill-ins.
    shortcut: O(n^2) on every near-match decision (36 recipes: ~1 ms); cache it if the library passes ~500."""
    agree = disagree = 0
    for k1, s1 in recipes.items():
        if not isinstance(s1, list) or _danger(s1):
            continue
        for k2, s2 in recipes.items():
            sl = k1 != k2 and isinstance(s2, list) and _slot(_norm(k2), _norm(k1))
            sw = sl and _swap(s1, sl[0], " ".join(sl[1]))
            if sw:
                ok = same_steps(sw, s2)
                agree, disagree = agree + ok, disagree + (not ok)
    return agree, disagree


def p_right(how, stats, now=None, recipes=None):
    """Posterior mean P(a near match of this kind picked the right recipe). Fill-ins also count the
    leave-one-out tests over the recipe library (template_evidence) as observations."""
    if how == "exact":
        return 1.0
    a, b = HOW_PRIOR.get(how, (1.0, 1.0))
    s, f = _decayed(stats.get("how", {}).get(how), now or time.time())
    if how == "fill-in" and recipes:
        la, ld = template_evidence(recipes)
        s, f = s + la, f + ld
    return (a + s) / (a + b + s + f)


def verdict(hit, recipes, stats, now=None):
    """'replay', 'retire' (exact recipe judged broken) or 'shadow' (let the AI plan; compare afterwards)."""
    if p_works(hit[0], recipes, stats, now) < RETIRE:
        return "retire" if hit[2] == "exact" else "shadow"
    return "replay" if p_right(hit[2], stats, now, recipes) > GO else "shadow"


# ---- Wait tuner: shortest wait that still works, chosen by Thompson sampling on expected time ----
RECOVERABLE = {"locate", "focus", "click"}  # a failed attempt of these does nothing, so it can safely be retried
RUNGS = (1.0, 0.75, 0.5, 0.25)  # fractions of the recipe's original wait
RETRY_COST = 1.0  # s: one failed locate/focus/click attempt before waiting the rest


def _rung(w0, f):
    return max(0.2, round(w0 * f, 1))


def pick_wait(stats, slot, w0, now=None, rng=random):
    """Wait length for this recipe step: each shorter rung draws p ~ Beta(s+1, f+1) and costs
    v + (1-p) * (w0 - v + RETRY_COST) in expectation (too short = one cheap retry after the rest); the full wait
    always works. Lowest draw wins, so untried rungs get explored and proven ones get used."""
    best, best_t = w0, w0
    for f in RUNGS[1:]:
        v = _rung(w0, f)
        s, fl = _decayed(stats.get("wait", {}).get(f"{slot}@{v}"), now or time.time())
        t = v + (1 - rng.betavariate(s + 1, fl + 1)) * (w0 - v + RETRY_COST)
        if t < best_t:
            best, best_t = v, t
    return best


def record_wait(stats, slot, v, ok, now=None, path=None):
    record(stats, "wait", f"{slot}@{v}", ok, now, path)


def same_steps(a, b) -> bool:
    """Would replaying a have done what the AI did (b)? Strict: any doubt counts as a disagreement."""
    key = lambda st: (st.get("type"), *(str(st.get(f, "")).strip().lower() for f in (*SLOT_FIELDS, "keys")))
    return [key(x) for x in a if isinstance(x, dict)] == [key(x) for x in b if isinstance(x, dict)]


if __name__ == "__main__":  # self-check
    R = {"user asked by voice from their glasses pause music": [{"type": "ps", "command": "yt_pause.ps1"}],
         "user asked by voice from their glasses unpause my music on youtube music on chrome": [{"type": "ps", "command": "yt_resume.ps1"}],
         "user asked by voice from their glasses close tab": [{"type": "key", "keys": "ctrl+w"}],
         "close every open app on chrome": [{"type": "ps", "command": "taskkill /F /IM chrome.exe"}],
         "search youtube khruangbin full live set and play top result": [
             {"type": "ps", "command": "yt_search.ps1 'Khruangbin full live set'"}]}
    assert find("user asked by voice from their glasses pause music", R)[2] == "exact"
    assert find("pause the music", R)[0].endswith("pause music")
    assert find("unpause the music", R) is None or "unpause" in find("unpause the music", R)[0]
    assert find("close every open app on chrome please", R) is None  # destructive: exact only
    assert find("close window", R) is None
    assert find("search youtube radiohead full live set and play top result", R) is None  # fill-ins off
    FILL_INS = True
    f = find("search youtube radiohead full live set and play top result", R,
             raw="search YouTube Radiohead full live set and play top result")
    assert f and f[2] == "fill-in" and "Radiohead full live set" in f[1][0]["command"], f
    assert find("search youtube khruangbin full live set and pause top result", R) is None  # action word differs
    import tempfile
    P = Path(tempfile.mkdtemp()) / "s.json"
    st = load_stats(P)
    R2 = {"open spotify": [], "open discord": [], "open steam": []}
    for _ in range(6):
        record(st, "recipe", "open spotify", True, path=P)
        record(st, "recipe", "open discord", True, path=P)
    assert p_works("open steam", R2, st) > 0.8, "similar recipes lend evidence"
    assert p_works("open steam", {"open steam": []}, st) == 0.5, "no neighbours: uniform prior"
    record(st, "recipe", "close tab", False, path=P)
    assert verdict(("close tab", [], "exact"), {}, st) == "replay", "one failure does not retire"
    for _ in range(3):
        record(st, "recipe", "close tab", False, path=P)
    assert verdict(("close tab", [], "exact"), {}, st) == "retire", "repeated failures retire"
    for _ in range(14):
        record(st, "recipe", "open spotify", True, path=P)
    hit = ("open spotify", [], "fill-in")  # the saved recipe a fill-in would replay for "open steam"
    assert verdict(hit, R2, st) == "shadow", "fill-ins start untrusted"
    for _ in range(40):
        record(st, "how", "fill-in", True, path=P)
    assert verdict(hit, R2, st) == "replay", "proven fill-ins switch on"
    for _ in range(3):
        record(st, "how", "fill-in", False, path=P)
    assert verdict(hit, R2, st) == "shadow", "a few wrong guesses switch them off again"
    assert verdict(("open discord", [], "paraphrase"), R2, {}) == "replay", "paraphrases work with no history"
    assert abs(_decayed({"s": 1, "f": 0, "t": 0}, HALF_LIFE)[0] - 0.5) < 1e-9, "half-life"
    assert same_steps([{"type": "key", "keys": "Ctrl+W"}], [{"type": "key", "keys": "ctrl+w "}])
    rng, sw, total = random.Random(7), {}, 0.0  # a step that really needs 1.2 s after an original 4 s wait
    for i in range(200):
        v = pick_wait(sw, "r#0", 4.0, rng=rng)
        ok = v >= 1.2
        record_wait(sw, "r#0", v, ok, path=P)
        total += v + (0 if ok else 4.0 - v + RETRY_COST) if i >= 150 else 0
    assert total / 50 < 2.6, f"tuner should settle near 2 s, got {total / 50:.2f}"
    assert pick_wait({}, "x", 0.2) >= 0.2
    T = {"search youtube khruangbin live set": [{"type": "ps", "command": "yt_search.ps1 'khruangbin live set'"}],
         "search youtube radiohead live set": [{"type": "ps", "command": "yt_search.ps1 'radiohead live set'"}],
         "search youtube karaoke live set": [{"type": "ps", "command": "yt_karaoke.ps1"}]}
    assert template_evidence(T) == (2, 4), template_evidence(T)  # k<->r agree both ways; karaoke breaks 4 swaps
    many = {f"search youtube band{i} live set": [{"type": "ps", "command": f"yt_search.ps1 'band{i} live set'"}]
            for i in range(6)}
    assert template_evidence(many) == (30, 0)
    assert verdict(("search youtube band0 live set", [], "fill-in"), many, {}) == "replay", "a consistent library proves it"
    assert verdict(("search youtube khruangbin live set", [], "fill-in"), T, {}) == "shadow", "an inconsistent one does not"
    D = {"open youtube music and play favorite song": [{"type": "ps", "command": "yt_favorites.ps1"}],
         "open youtube music and play favourite song": [{"type": "ps", "command": "yt_favorites.ps1"}]}
    assert _norm("my favourite songs") == _norm("my favorite songs") == ["favorite", "songs"]
    assert find("please open youtube music and play my favourite song", D), "spelling variants + duplicate recipes still match"
    assert template_evidence(D) == (0, 0), "a spelling difference is not a template test"
    print("recipematch self-check ok")
