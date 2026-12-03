"""Click / fill / list controls by their visible name with Windows UI Automation. No screenshots, no AI.
usage: py uiclick.py click|fill|list <name_b64|-> <text_b64|-> <window_b64|->
window = part of a window title (default: the window in front)."""
import base64, sys, time
import uiautomation as auto

def arg(i):
    v = sys.argv[i] if len(sys.argv) > i else "-"
    return "" if v == "-" else base64.b64decode(v).decode()

ACT, NAME, TEXT, WIN = (sys.argv[1] if len(sys.argv) > 1 else "list"), arg(2), arg(3), arg(4)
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
c = find(root, NAME, want_edit=(ACT == "fill"))
if not c:
    names = [x.Name[:30] for x in controls(root) if x.ControlTypeName != "TextControl"][:25]
    sys.exit(f"not found: {NAME!r} in {root.Name[:50]!r}. Visible: " + "; ".join(names))
kind = c.ControlTypeName.replace("Control", "")
if ACT == "click":
    p = c.GetPattern(auto.PatternId.InvokePattern) if kind != "Edit" else None
    if p:
        p.Invoke()
    else:
        c.Click(simulateMove=False)
    print(f"ok clicked {c.Name[:60]!r} ({kind})")
elif ACT == "fill":
    c.SetFocus()
    c.Click(simulateMove=False)
    auto.SetClipboardText(TEXT)
    auto.SendKeys("{Ctrl}a{Ctrl}v", waitTime=0.1)
    print(f"ok filled {c.Name[:60]!r} ({kind})")
else:
    sys.exit(f"unknown action {ACT}")
