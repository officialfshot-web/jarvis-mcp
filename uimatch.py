"""Token-free locate: match a description ("the Spotify icon on the taskbar") to named on-screen controls.
No AI, no network. Scores each control by word recall/precision plus character-trigram cosine, merges controls
at the same spot (a button and its label), and ABSTAINS (returns -1) unless the best spot is both good enough
and clearly ahead of the runner-up: a wrong click costs far more than "not found" (min expected cost, with abstain).
Controls: [name, x, y] or [name, x, y, type], x/y on a 0-1000 screen scale."""
import math
import re
from collections import Counter

FILLER = set("the a an on in of for at to its with and or this that".split())
# role/place words: they can be part of a real name ("Hide sidebar"), so they count a quarter instead of nothing
WEAK = set("button icon link tab entry item menu option taskbar windows window tray system app application bar "
           "sidebar top bottom left right far corner small big click open called named labeled labelled area section "
           "panel field box toggle notification chat browser".split())
# words people use for a control vs. the word Windows/apps name it with
SYN = {"logo": "start", "gear": "settings", "cog": "settings", "x": "close", "folder": "explorer", "speaker": "volume",
       "sound": "volume", "audio": "volume", "wifi": "network", "internet": "network", "ethernet": "network",
       "mail": "outlook", "email": "outlook", "time": "clock", "date": "clock", "weather": "widgets",
       "dots": "options", "ellipsis": "options", "kebab": "options", "arrow": "", "chevron": "", "yellow": "",
       "three": "", "session": "", "pinned": ""}
TAU, MARGIN = 0.55, 0.02  # calibrated on perf/locate_cases.json (cost: wrong click 10, not found 1): 0 wrong at any
# margin there; the score floor keeps out absent targets, a bigger margin only turned right answers into misses
# the description's own type word is evidence for the kind of control ("search box" = the Edit, not the button)
TYPE_HINT = {"box": ("Edit", "ComboBox"), "field": ("Edit", "ComboBox"), "input": ("Edit", "ComboBox"),
             "textbox": ("Edit",), "searchbox": ("Edit", "ComboBox"), "dropdown": ("ComboBox",), "link": ("Hyperlink",),
             "tab": ("TabItem", "RadioButton"), "checkbox": ("CheckBox",), "button": ("Button", "SplitButton")}


def _words(s: str) -> list:
    out = []
    for w in re.findall(r"[a-z0-9]+|\^", s.lower()):
        w = w[:-1] if len(w) > 4 and w.endswith("s") else w  # crude plural strip
        out.append(w)
    return out


def _grams(s: str) -> Counter:
    s = f"  {' '.join(_words(s))} "
    return Counter(s[i:i + 3] for i in range(len(s) - 2))


def _cos(a: Counter, b: Counter) -> float:
    dot = sum(v * b.get(k, 0) for k, v in a.items())
    return dot / (math.sqrt(sum(v * v for v in a.values())) * math.sqrt(sum(v * v for v in b.values())) or 1)


def _hit(d: str, n: str) -> bool:
    return d == n or (len(d) >= 4 and len(n) >= 4 and (n.startswith(d) or d.startswith(n)))


def score(what: str, els: list) -> list:
    """[(score, index)] best first, one entry per distinct spot."""
    raw = what.lower()
    what = re.sub(r"\b(?:of|in) (?:the )?[\w' ]{1,40}? window\b", " ", raw)  # "...of the Claude window" names the window
    q = {}
    for w in _words(what):
        if w == "^":
            q.update(show=1.0, hidden=1.0)
        elif w not in FILLER:
            for x in SYN.get(w, w).split():
                q[x] = max(q.get(x, 0), 0.25 if x in WEAK else 1.0)
    if not q or max(q.values()) < 1:  # only role words: nothing to identify the target
        return []
    qg = _grams(" ".join(k for k, v in q.items() if v == 1))
    tray = "taskbar" in raw or "tray" in raw
    want = {t for w in _words(raw) for t in TYPE_HINT.get(w, ())}
    spots = {}
    for i, e in enumerate(els):
        name, x, y = e[0], e[1], e[2]
        if not name.strip() or not (0 <= x <= 1000 and 0 <= y <= 1000):
            continue
        nw = [w for w in _words(name) if w not in ("pinned", "running", "window", "1", "2")] or _words(name)
        if not nw:  # symbol-only names ("•", "…") can't match words
            continue
        rec = sum(v for d, v in q.items() if any(_hit(d, n) for n in nw)) / sum(q.values())
        prec = sum(any(_hit(n, d) for d in q) for n in nw) / len(nw)
        s = 0.65 * rec + 0.25 * prec + 0.10 * _cos(qg, _grams(name))
        if tray:
            s += 0.15 if y >= 950 else -0.15
        elif y >= 950:
            s -= 0.10  # no taskbar mentioned: the front window is the likelier place
        if len(e) > 3 and e[3] == "Text":
            s -= 0.03  # prefer the clickable control over its label
        if len(e) > 3 and e[3] in want:
            s += 0.08
        key = (round(x / 15), round(y / 15))  # same spot = same target
        if s > spots.get(key, (-9, -1))[0]:
            spots[key] = (s, i)
    return sorted(spots.values(), reverse=True)


def match(what: str, els: list, tau: float = TAU, margin: float = MARGIN) -> tuple:
    """(index or -1, best score, lead over the runner-up). -1 = not confident: report not found, don't click."""
    r = score(what, els)
    if not r:
        return -1, 0.0, 0.0
    best, i = r[0]
    lead = best - (r[1][0] if len(r) > 1 else 0.0)
    return (i if best >= tau and lead >= margin else -1), round(best, 3), round(lead, 3)


if __name__ == "__main__":  # self-check
    els = [["Start", 316, 978], ["Search", 386, 978], ["Spotify pinned", 593, 978], ["Microsoft Teams pinned", 616, 978],
           ["Volume Voicemeeter AUX", 948, 978], ["Close", 985, 25]]
    assert match("the Spotify icon on the taskbar", els)[0] == 2
    assert match("the Windows logo on the taskbar", els)[0] == 0
    assert match("the speaker icon in the tray", els)[0] == 4
    assert match("the Steam icon on the taskbar", els)[0] == -1
    assert match("the Close button (X)", els)[0] == 5
    assert match("the Spotify icon", [["•", 1, 1], ["…", 2, 2], ["Spotify", 593, 978]])[0] == 2  # symbol-only names
    assert match("the YouTube search box", [["Search", 400, 80, "Button"], ["Search", 300, 80, "ComboBox"]])[0] == 1
    print("uimatch self-check ok")
