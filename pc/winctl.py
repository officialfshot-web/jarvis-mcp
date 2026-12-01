"""Window focus + paste for Jarvis, run in the user's interactive session (the PC agent lives there).
Usage: py winctl.py focus <name_b64> | py winctl.py type <name_b64> <text_b64> [enter]
Prints one line: "ok: ..." or "failed: ... (tried ...)".
"""
import base64
import ctypes
import glob
import os
import shutil
import subprocess
import sys
import time
from ctypes import wintypes

u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
u32.GetForegroundWindow.restype = wintypes.HWND
# 64-bit handles: without these, ctypes truncates them to 32-bit ints
u32.GetClipboardData.restype = u32.SetClipboardData.restype = ctypes.c_void_p
u32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
k32.GlobalAlloc.restype = k32.GlobalLock.restype = ctypes.c_void_p
k32.GlobalLock.argtypes = k32.GlobalUnlock.argtypes = k32.GlobalSize.argtypes = [ctypes.c_void_p]
k32.GlobalSize.restype = ctypes.c_size_t
u32.OpenInputDesktop.restype = ctypes.c_void_p
u32.SwitchDesktop.argtypes = u32.CloseDesktop.argtypes = [ctypes.c_void_p]
VK_MENU, KEYUP, SW_RESTORE, SW_MINIMIZE = 0x12, 2, 9, 6


def out(msg: str):
    print(msg[:200], flush=True)
    sys.exit(0 if msg.startswith("ok") else 1)


def locked() -> bool:
    """True on the lock screen / UAC secure desktop: input can't reach the user's desktop then."""
    h = u32.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_SWITCHDESKTOP
    if not h:
        return True
    ok = u32.SwitchDesktop(h)
    u32.CloseDesktop(h)
    return not ok


def open_clip() -> bool:
    for _ in range(20):  # another app may hold the clipboard for a moment
        if u32.OpenClipboard(None):
            return True
        time.sleep(0.05)
    return False


def clip_save() -> list:
    """Every memory-based clipboard format (text, images as DIB, copied files, HTML...)."""
    saved = []
    if not open_clip():
        return saved
    try:
        f = u32.EnumClipboardFormats(0)
        while f:
            h = u32.GetClipboardData(f)
            size = k32.GlobalSize(h) if h else 0  # GDI-handle formats report 0 and are skipped (DIB covers images)
            if size:
                p = k32.GlobalLock(h)
                if p:
                    saved.append((f, ctypes.string_at(p, size)))
                    k32.GlobalUnlock(h)
            f = u32.EnumClipboardFormats(f)
    finally:
        u32.CloseClipboard()
    return saved


def clip_restore(saved: list):
    if not open_clip():
        return
    try:
        u32.EmptyClipboard()
        for f, data in saved:
            h = k32.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE; the clipboard owns it after SetClipboardData
            p = k32.GlobalLock(h)
            ctypes.memmove(p, data, len(data))
            k32.GlobalUnlock(h)
            u32.SetClipboardData(f, h)
    finally:
        u32.CloseClipboard()


def exe_of(hwnd) -> str:
    pid = wintypes.DWORD()
    u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    h = k32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    buf, n = ctypes.create_unicode_buffer(512), wintypes.DWORD(512)
    k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n))
    k32.CloseHandle(h)
    return os.path.splitext(os.path.basename(buf.value))[0].lower()


def windows() -> list:
    found = []

    def cb(hwnd, _):
        n = u32.GetWindowTextLengthW(hwnd)
        if n and u32.IsWindowVisible(hwnd):
            cloaked = ctypes.c_int(0)  # hidden UWP frames report visible but are cloaked
            ctypes.windll.dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), 4)
            if not cloaked.value:
                t = ctypes.create_unicode_buffer(n + 1)
                u32.GetWindowTextW(hwnd, t, n + 1)
                found.append((hwnd, t.value, exe_of(hwnd)))
        return True
    u32.EnumWindows(ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)(cb), 0)
    return found


def find(name: str):
    """Process name match first, then exact title, then title substring (z-order: topmost wins)."""
    n, ws = name.lower(), windows()
    for test in (lambda t, e: e == n, lambda t, e: t.lower() == n, lambda t, e: n in t.lower()):
        for hwnd, title, exe in ws:
            if test(title, exe):
                return hwnd, title
    return None, None


def launch(name: str) -> str:
    if shutil.which(name):
        subprocess.Popen([shutil.which(name)], creationflags=0x00000008)
        return "path"
    menus = [os.path.expandvars(r"%APPDATA%\Microsoft\Windows\Start Menu\Programs"),
             os.path.expandvars(r"%ProgramData%\Microsoft\Windows\Start Menu\Programs")]
    links = [p for m in menus for p in glob.glob(os.path.join(m, "**", "*.lnk"), recursive=True)
             if name.lower() in os.path.basename(p).lower()]
    try:
        os.startfile(sorted(links, key=len)[0] if links else name)  # App Paths (chrome, notepad) or Start Menu
        return "start menu" if links else "app paths"
    except OSError:
        return ""


def force_front(hwnd) -> bool:
    if u32.IsIconic(hwnd):
        u32.ShowWindow(hwnd, SW_RESTORE)
    for attempt in range(2):
        fg = u32.GetForegroundWindow()
        t_fg, t_me = u32.GetWindowThreadProcessId(fg, None), k32.GetCurrentThreadId()
        # an ALT press lifts the foreground lock; the unassigned key 0xE8 in between stops ALT opening a menu bar
        u32.keybd_event(VK_MENU, 0, 0, 0)
        u32.keybd_event(0xE8, 0, 0, 0)
        u32.keybd_event(0xE8, 0, KEYUP, 0)
        u32.keybd_event(VK_MENU, 0, KEYUP, 0)
        u32.AttachThreadInput(t_me, t_fg, True)
        if attempt:  # second try: minimize/restore makes Windows hand over activation
            u32.ShowWindow(hwnd, SW_MINIMIZE)
            u32.ShowWindow(hwnd, SW_RESTORE)
        u32.BringWindowToTop(hwnd)
        u32.SetForegroundWindow(hwnd)
        u32.AttachThreadInput(t_me, t_fg, False)
        time.sleep(0.3)
        if u32.GetForegroundWindow() == hwnd:
            return True
    return False


def focus(name: str):
    """Returns (hwnd, note) or calls out() with a failure line."""
    if locked():
        out("failed: the PC is locked (sign in on the Lenovo first); nothing was typed or clicked")
    tried = []
    hwnd, title = find(name)
    if not hwnd:
        how = launch(name)
        tried.append(f"launch via {how}" if how else "launch (not found)")
        for _ in range(40):
            time.sleep(0.25)
            hwnd, title = find(name)
            if hwnd:
                break
        if not hwnd:
            out(f"failed: no window for {name!r} (tried {', '.join(tried)})")
    if force_front(hwnd):
        return hwnd, f"{title!r}" + (f" after {tried[0]}" if tried else "")
    tried.append("SetForegroundWindow+ALT+AttachThreadInput, minimize/restore")
    how = launch(name)  # self-heal: re-launching a single-instance app activates its window
    tried.append(f"relaunch via {how}" if how else "relaunch (failed)")
    time.sleep(1.5)
    hwnd2, title = find(name)
    if hwnd2 and (u32.GetForegroundWindow() == hwnd2 or force_front(hwnd2)):
        return hwnd2, f"{title!r} after relaunch"
    out(f"failed: could not bring {name!r} to front (tried {', '.join(tried)})")


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    name = base64.b64decode(sys.argv[2]).decode() if len(sys.argv) > 2 else ""
    if cmd == "locked":  # used by the agent before clicks/keys
        out("ok: locked" if locked() else "ok: unlocked")
    if cmd == "cliptest":  # self-check: an image survives save -> overwrite -> restore
        import pyperclip
        before = clip_save()
        pyperclip.copy("x")
        clip_restore(before)
        after = clip_save()
        out(f"ok: {len(before)} formats saved, {len(after)} restored, identical={before == after}")
    if cmd == "focus" and name:
        hwnd, note = focus(name)
        out(f"ok: {note} is in front")
    if cmd == "type" and name and len(sys.argv) > 3:
        import pyautogui
        import pyperclip
        text = base64.b64decode(sys.argv[3]).decode()
        hwnd, note = focus(name)
        old = clip_save()
        pyperclip.copy(text)
        pyautogui.hotkey("ctrl", "v")
        time.sleep(0.4)
        if u32.GetForegroundWindow() != hwnd:
            clip_restore(old)
            out(f"failed: focus moved away from {name!r} while pasting (a pop-up?); retry")
        enter = len(sys.argv) > 4 and sys.argv[4] == "enter"
        if enter:
            pyautogui.press("enter")
        time.sleep(0.3)
        clip_restore(old)
        out(f"ok: pasted {len(text)} chars into {note}{', pressed Enter' if enter else ' (no Enter)'}")
    out("failed: usage focus <name_b64> | type <name_b64> <text_b64> [enter]")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        out(f"failed: {type(e).__name__}: {str(e)[:150]}")
