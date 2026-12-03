"""Read / find / click on-screen TEXT with the built-in Windows OCR (runs locally: no AI, no tokens, nothing sent).
Works inside games and apps that draw their own UI (Roblox etc.).
usage: py ocrclick.py read|find|click <text_b64|-> <window_b64|-> [double]
window = part of a window title (default: the window in front)."""
import base64, ctypes, re, sys, time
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
u32.SetForegroundWindow(h)
time.sleep(0.4)
r = wintypes.RECT(); u32.GetWindowRect(h, ctypes.byref(r))
box = {"left": r.left, "top": r.top, "width": max(1, r.right - r.left), "height": max(1, r.bottom - r.top)}
with mss.mss() as s:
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
            x1 = min(q["x"] for q in rects); y1 = min(q["y"] for q in rects)
            x2 = max(q["x"] + q["width"] for q in rects); y2 = max(q["y"] + q["height"] for q in rects)
            cand = (0 if exact else 1, text, ((x1 + x2) / 2 / scale + r.left, (y1 + y2) / 2 / scale + r.top))
            if best is None or cand[0] < best[0]:
                best = cand
if not best:
    sys.exit(f"not found: {TEXT!r}. On screen: " + " | ".join(t for t, _ in lines)[:500])
_, text, (x, y) = best
if ACT == "find":
    print(f"ok found {text!r} at {int(x)},{int(y)}")
    sys.exit()
pyautogui.moveTo(int(x), int(y), duration=0.15)
time.sleep(0.1)
pyautogui.click(clicks=2 if DOUBLE else 1, interval=0.1)
print(f"ok clicked {TEXT!r} in line {text!r} at {int(x)},{int(y)}")
