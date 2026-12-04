"""Click / fill / list controls by their visible name with Windows UI Automation. No screenshots, no AI.
usage: py uiclick.py click|fill|list <name_b64|-> <text_b64|-> <window_b64|->
window = part of a window title (default: the window in front)."""
import base64, ctypes, os, sys, time
import uiautomation as auto

def arg(i):
    v = sys.argv[i] if len(sys.argv) > i else "-"
    return "" if v == "-" else base64.b64decode(v).decode()

ACT, NAME, TEXT, WIN = (sys.argv[1] if len(sys.argv) > 1 else "list"), arg(2), arg(3), arg(4)
EXPECT = base64.b64decode(os.environ.get("JARVIS_EXPECT", "")).decode().strip()  # must be in title, URL or visible text
KINDS = {"ButtonControl", "HyperlinkControl", "EditControl", "MenuItemControl", "ListItemControl",
         "CheckBoxControl", "TabItemControl", "ComboBoxControl", "RadioButtonControl", "TreeItemControl",
         "SplitButtonControl", "TextControl"}

def window():
    if WIN:
        for w in auto.GetRootControl().GetChildren():
            if WIN.lower() in (w.Name or "").lower():
                return w
        sys.exit(f"no window with '{WIN}' in its title")
    return auto.ControlFromHandle(auto.GetForegroundWindow())

def controls(root, budget=5.0):
    t0, out = time.time(), []
    for c, _ in auto.WalkControl(root, maxDepth=80):
        if time.time() - t0 > budget:
            break
        try:
            if c.ControlTypeName in KINDS and (c.Name or "").strip() and not c.IsOffscreen:
                out.append(c)
        except Exception:
            pass
    return out

def url(root):
    """Chrome/Edge address bar value, '' for other apps."""
    try:
        e = root.EditControl(searchDepth=15, Name="Address and search bar")
        return e.GetValuePattern().Value if e.Exists(0.5, 0.1) else ""
    except Exception:
        return ""

def find(root, name, want_edit=False):
    n = name.lower().strip()
    for attempt in range(3):  # Chrome builds its accessibility tree on first request
        best, score = None, 99
        for c in controls(root):
            cn = c.Name.lower().strip()
            s = 0 if cn == n else 1 if cn.startswith(n) else 2 if n in cn else 99
            if s == 99:
                continue
            if c.ControlTypeName == "TextControl":
                s += 3  # plain text only if nothing clickable matches
            if want_edit and c.ControlTypeName == "EditControl":
                s -= 1
            if s < score:
                best, score = c, s
        if best:
            return best
        time.sleep(1)
    return None

root = window()
if ACT == "text":  # all visible text in the window's page/app, in reading order
    for attempt in range(5):  # Chrome builds its accessibility tree on first request
        out, t0 = [], time.time()
        for c, _ in auto.WalkControl(root, maxDepth=80):
            if time.time() - t0 > 8:
                break
            try:
                n = (c.Name or "").strip()
                if n and c.ControlTypeName in ("TextControl", "ProgressBarControl", "HeaderControl") and n not in out[-3:]:
                    out.append(n + (f" [{c.GetRangeValuePattern().Value:.0f}%]" if c.ControlTypeName == "ProgressBarControl" else ""))
            except Exception:
                pass
        if len(out) > 5:
            break
        time.sleep(1.5)
    print("ok " + " | ".join(out)[:4000])
    sys.exit()
if ACT == "list":
    seen = []
    for c in controls(root):
        k = c.ControlTypeName.replace("Control", "")
        if k != "Text" and (k, c.Name) not in seen:
            seen.append((k, c.Name))
    print(f"ok {root.Name[:60]!r}: " + "; ".join(f"{k}: {n[:40]}" for k, n in seen[:80]))
    sys.exit()
TITLE, URL = root.Name or "", url(root)
WHERE = f"in {TITLE[:60]!r}" + (f" at {URL[:80]}" if URL else "")
if EXPECT and EXPECT.lower() not in f"{TITLE} {URL}".lower() and \
        not any(EXPECT.lower() in x.Name.lower() for x in controls(root)):
    sys.exit(f"refused: expected {EXPECT!r}, but the window is {TITLE[:60]!r}" + (f" at {URL[:80]}" if URL else ""))
c = find(root, NAME, want_edit=(ACT == "fill"))
if not c:
    names = [x.Name[:30] for x in controls(root) if x.ControlTypeName != "TextControl"][:25]
    sys.exit(f"not found: {NAME!r} {WHERE}. Visible: " + "; ".join(names))
kind = c.ControlTypeName.replace("Control", "")

def still_there(need_front):
    """Refuse instead of acting if the window navigated or (for mouse/keys) is no longer in front."""
    if need_front:
        if auto.GetForegroundWindow() != root.NativeWindowHandle:  # ALT press lifts the foreground lock (as in winctl.py)
            for k, up in ((0x12, 0), (0xE8, 0), (0xE8, 2), (0x12, 2)):
                ctypes.windll.user32.keybd_event(k, 0, up, 0)
        root.SetActive()
        time.sleep(0.2)
        if auto.GetForegroundWindow() != root.NativeWindowHandle:
            sys.exit(f"refused: could not bring {TITLE[:60]!r} to the front; nothing clicked or typed")
    now = (root.Name or "", url(root))
    if now != (TITLE, URL):
        sys.exit(f"refused: the window changed to {now[0][:60]!r} {now[1][:80]} since the search; nothing done")

if ACT == "click":
    p = c.GetPattern(auto.PatternId.InvokePattern) if kind != "Edit" else None
    still_there(need_front=not p)
    if p:
        p.Invoke()
    else:
        c.Click(simulateMove=False)
    print(f"ok clicked {c.Name[:60]!r} ({kind}) {WHERE}")
elif ACT == "fill":
    still_there(need_front=True)
    c.SetFocus()
    c.Click(simulateMove=False)
    auto.SetClipboardText(TEXT)
    auto.SendKeys("{Ctrl}a{Ctrl}v", waitTime=0.1)
    print(f"ok filled {c.Name[:60]!r} ({kind}) {WHERE}")
else:
    sys.exit(f"unknown action {ACT}")
