"""Token-free recipe matching: which saved recipe (if any) a new goal should replay.

A wrong replay runs the wrong actions on the PC, so it costs far more than a miss (a miss only means the AI plans
it, ~40 s). The matcher abstains unless the goal is clearly the same job:
  1. exact key, or
  2. a paraphrase: same action words (open/close/pause/... numbers, negations) and high word overlap, or
  3. a fill-in: the same words except one short span, and that span appears in a step's text, which is swapped
     ("search youtube radiohead live" replays the "khruangbin live" recipe with the new name).
Recipes with destructive commands only ever match exactly.
"""
import re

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


def _norm(key: str) -> list:
    return [w for w in PREFIX.sub("", key).split() if w not in FILLER]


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


def find(key: str, recipes: dict, raw: str = ""):
    """-> (matched key, steps to run, how) or None. how = 'exact' | 'paraphrase' | 'fill-in'."""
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
        if sl and FILL_INS:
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
        return None
    scored.sort(key=lambda t: -t[0])
    best = scored[0]
    lead = best[0] - (scored[1][0] if len(scored) > 1 else 0.0)
    if best[0] >= TAU and lead >= MARGIN:
        return best[1], best[2], best[3]
    return None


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
    print("recipematch self-check ok")
