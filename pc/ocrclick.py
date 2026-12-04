"""Read / find / click on-screen TEXT with the built-in Windows OCR (runs locally: no AI, no tokens, nothing sent).
Works inside games and apps that draw their own UI (Roblox etc.).
usage: py ocrclick.py read|find|click <text_b64|-> <window_b64|-> [double]
window = part of a window title (default: the window in front)."""
import base64, ctypes, os, re, sys, time
from ctypes import wintypes
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    ctypes.windll.user32.SetProcessDPIAware()
import mss, pyautogui, winocr
from PIL import Image

def arg(i):
    v = sys.argv[i] if len(sys.argv) > i else "-"
    return "" if v == "-" else base64.b64decode(v).decode()

ACT, TEXT, WIN = (sys.argv[1] if len(sys.argv) > 1 else "read"), arg(2), arg(3)
DOUBLE = "double" in sys.argv[4:]
EXPECT = base64.b64decode(os.environ.get("JARVIS_EXPECT", "")).decode().strip()  # must be in title, URL or OCR text
u32 = ctypes.windll.user32

def find_window():
    if not WIN:
        return u32.GetForegroundWindow()
    found = []
    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(h, _):
        n = u32.GetWindowTextLengthW(h)
        if n and u32.IsWindowVisible(h):
            b = ctypes.create_unicode_buffer(n + 1); u32.GetWindowTextW(h, b, n + 1)
            if WIN.lower() in b.value.lower():
                found.append(h)
        return True
    u32.EnumWindows(cb, 0)
    if not found:
        sys.exit(f"no window with '{WIN}' in its title")
    return found[0]

h = find_window()
if u32.IsIconic(h):
    u32.ShowWindow(h, 9)
if u32.GetForegroundWindow() != h:  # ALT press lifts the foreground lock (as in winctl.py)
    for k, up in ((0x12, 0), (0xE8, 0), (0xE8, 2), (0x12, 2)):
        u32.keybd_event(k, 0, up, 0)
u32.SetForegroundWindow(h)
time.sleep(0.4)

def title(h):
    b = ctypes.create_unicode_buffer(512); u32.GetWindowTextW(h, b, 512)
    return b.value

def url(h):
    """Chrome/Edge address bar value, '' for other apps."""
    try:
        import uiautomation as auto
        e = auto.ControlFromHandle(h).EditControl(searchDepth=15, Name="Address and search bar")
        return e.GetValuePattern().Value if e.Exists(0.5, 0.1) else ""
    except Exception:
        return ""

TITLE, URL = title(h), url(h)
WHERE = f"in {TITLE[:60]!r}" + (f" at {URL[:80]}" if URL else "")
if ACT != "read" and u32.GetForegroundWindow() != h:
    sys.exit(f"refused: could not bring {TITLE[:60]!r} to the front; nothing clicked")
r = wintypes.RECT(); u32.GetWindowRect(h, ctypes.byref(r))
box = {"left": r.left, "top": r.top, "width": max(1, r.right - r.left), "height": max(1, r.bottom - r.top)}
with mss.MSS() as s:
    shot = s.grab(box)
img = Image.frombytes("RGB", shot.size, shot.rgb)
scale = 2 if img.width < 1600 else 1  # small text reads better upscaled
if scale > 1:
    img = img.resize((img.width * scale, img.height * scale))
res = winocr.recognize_pil_sync(img, "en")

def norm(s):
    return re.sub(r"[^a-z0-9 ]", "", s.lower()).strip()

lines = []
for ln in res["lines"]:
    words = ln["words"]
    lines.append((ln["text"], words))

if EXPECT and EXPECT.lower() not in f"{TITLE} {URL}".lower() and \
        norm(EXPECT) not in norm(" ".join(t for t, _ in lines)):
    sys.exit(f"refused: expected {EXPECT!r}, but the window is {TITLE[:60]!r}" + (f" at {URL[:80]}" if URL else ""))

if ACT == "read":
    print("ok " + " | ".join(t for t, _ in lines)[:3000])
    sys.exit()

want = norm(TEXT).split()
best = None
for text, words in lines:
    ws = [norm(w["text"]) for w in words]
    for i in range(len(ws)):
        seg = ws[i:i + len(want)]
        if len(seg) < len(want):
            break
        exact = seg == want
        loose = all(a.startswith(b) or b in a for a, b in zip(seg, want))
        if exact or loose:
            rects = [words[j]["bounding_rect"] for j in range(i, i + len(want))]
            if not rects: raise SystemExit("not found: word seen but no box")
            x1 = min(q["x"] for q in rects); y1 = min(q["y"] for q in rects)
            x2 = max(q["x"] + q["width"] for q in rects); y2 = max(q["y"] + q["height"] for q in rects)
            cand = (0 if exact else 1, text, ((x1 + x2) / 2 / scale + r.left, (y1 + y2) / 2 / scale + r.top))
            if best is None or cand[0] < best[0]:
                best = cand
if not best:
    sys.exit(f"not found: {TEXT!r}. On screen: " + " | ".join(t for t, _ in lines)[:500])
_, text, (x, y) = best
if ACT == "find":
    print(f"ok found {text!r} at {int(x)},{int(y)} {WHERE}")
    sys.exit()
if u32.GetForegroundWindow() != h or title(h) != TITLE:
    sys.exit(f"refused: the window in front changed to {title(u32.GetForegroundWindow())[:60]!r} since the OCR; nothing clicked")
pyautogui.moveTo(int(x), int(y), duration=0.15)
time.sleep(0.1)
pyautogui.click(clicks=2 if DOUBLE else 1, interval=0.1)
print(f"ok clicked {TEXT!r} in line {text!r} at {int(x)},{int(y)} {WHERE}")
