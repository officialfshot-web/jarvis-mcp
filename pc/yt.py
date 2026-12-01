"""YouTube control for Jarvis recipes. One headed Chromium (profile %USERPROFILE%\\jarvis\\yt-profile) stays open;
each command attaches over CDP, acts on the <video> element with JavaScript, prints one line, exits within 15s.
Usage: py yt.py play_url <url> | play_home | search <query> | pause | resume | toggle | next | volume <0-100> | status | stop
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.parse

PORT = 9333
PROFILE = os.path.join(os.environ["USERPROFILE"], "jarvis", "yt-profile")
HOME = "https://www.youtube.com/"
CHROME = os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe")
# uBOL is installed once from the Web Store into PROFILE: branded Chrome 137+ ignores --load-extension
UBOL = "ddkjiahejlhfcafbddmgiahcphecmpfh"


def ubol_on() -> bool:
    """Installed and enabled in the profile (its MV3 worker sleeps when idle; blocking runs in Chrome's DNR)."""
    try:
        with open(os.path.join(PROFILE, "Default", "Secure Preferences"), encoding="utf-8") as f:
            return not json.load(f)["extensions"]["settings"][UBOL].get("disable_reasons")
    except (OSError, KeyError, ValueError):
        return False


def out(msg: str, code: int = 0):
    # the PC agent decodes output with the console code page: ASCII survives (e accent -> e, emoji dropped)
    print(unicodedata.normalize("NFKD", msg).encode("ascii", "ignore").decode()[:200], flush=True)
    os._exit(code)  # skip Playwright teardown: the browser must stay open


threading.Timer(14, lambda: out("error: timed out after 14s", 1)).start()
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
from playwright.sync_api import sync_playwright  # noqa: E402


def port_open() -> bool:
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", PORT)) == 0


def ensure_browser():
    """Installed Chrome (what channel="chrome" runs) with its own profile, launched detached and attached over CDP:
    launch_persistent_context would close the window when each 15s command exits."""
    if port_open():
        return
    if not os.path.exists(CHROME):
        out("error: Google Chrome not found at " + CHROME, 1)
    flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP: survives this command
    args = [CHROME, f"--user-data-dir={PROFILE}", f"--remote-debugging-port={PORT}", "--no-first-run",
            "--no-default-browser-check", "--autoplay-policy=no-user-gesture-required", "--start-maximized",
            "--hide-crash-restore-bubble"]
    try:
        subprocess.Popen(args + [HOME], creationflags=flags | 0x01000000)  # + BREAKAWAY_FROM_JOB when allowed
    except OSError:
        subprocess.Popen(args + [HOME], creationflags=flags)
    for _ in range(40):
        if port_open():
            return
        time.sleep(0.2)
    out("error: Chrome did not start", 1)


def yt_page(browser):
    ctx = browser.contexts[0]
    pages = [p for p in ctx.pages if "youtube.com" in p.url] or ctx.pages
    page = pages[-1] if pages else ctx.new_page()
    page.bring_to_front()
    return page


def video(page, js: str):
    return page.evaluate("v => { const e = document.querySelector('video'); if (!e) return null; " + js + " }", None)


def status(page) -> str:
    s = video(page, "const mp = document.querySelector('#movie_player'); return {p: e.paused, t: e.currentTime, "
                    "d: e.duration, v: e.volume, m: e.muted, ad: !!(mp && mp.classList.contains('ad-showing'))};")
    ubol = "ubol on" if ubol_on() else "ubol off"
    if page.evaluate("() => !!document.querySelector('ytd-masthead a[href*=\"ServiceLogin\"], #masthead a[href*=\"accounts.google.com\"]')"):
        ubol += " | SIGNED OUT: sign in once in the yt Chrome window"
    if s is None:
        return f"no video on page ({ubol}): " + page.url[:80]
    title = page.title().removesuffix(" - YouTube")
    d = f"{int(s['d']) // 60}:{int(s['d']) % 60:02d}" if s["d"] and s["d"] == s["d"] else "?"
    return (f"{'paused' if s['p'] else 'playing'}{' AD' if s['ad'] else ''} | {title[:70]} | "
            f"{int(s['t']) // 60}:{int(s['t']) % 60:02d}/{d} | vol {round(s['v'] * 100)}{' muted' if s['m'] else ''} | {ubol}")


def play(page, url: str) -> str:
    page.goto(url, wait_until="domcontentloaded", timeout=9000)
    page.wait_for_selector("video", timeout=6000)
    video(page, "e.muted = false; e.play(); return true;")
    page.wait_for_function("() => { const e = document.querySelector('video'); return e && !e.paused && e.currentTime > 0; }",
                       timeout=4000)  # report only once playback really advances
    return status(page)


def first_watch_link(page, sel: str, ms: int):
    """First video link: YouTube's current markup first, then (if a redesign broke it) any /watch?v= link in
    the main column, so it degrades to 'some top video' instead of failing. Ads and Shorts shelves are skipped."""
    generic = "#primary a[href*='/watch?v='], #contents a[href*='/watch?v=']"
    for s, t in ((sel, ms), (generic, 2500)):
        try:
            page.wait_for_selector(s, timeout=t, state="attached")  # first match may be hidden; JS picks a visible one
        except Exception:
            continue
        href = page.evaluate("""s => {
            const L = [...document.querySelectorAll(s)].filter(a => a.href.includes('/watch?v=') && !a.closest(
                'ytd-ad-slot-renderer, ytd-in-feed-ad-layout-renderer, ytd-reel-shelf-renderer, ytd-rich-shelf-renderer, ' +
                'ytd-video-masthead-ad-v3-renderer, #masthead-ad, #player, .ytp-chrome-top'));
            return ((L.find(a => a.offsetParent !== null) || L[0]) || {}).href || null; }""", s)
        if href:
            return href
    return None


def yt_pids() -> list:
    """PIDs of chrome.exe running on our yt-profile (never the user's main Chrome)."""
    r = subprocess.run(["powershell", "-NoProfile", "-Command",
                        "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
                        "? { $_.CommandLine -like '*jarvis\\yt-profile*' } | % ProcessId"],
                       capture_output=True, text=True, timeout=8)
    return [int(x) for x in r.stdout.split() if x.isdigit()]


def stop(p) -> str:
    graceful = False
    if port_open():  # Browser.close lets Chrome save the profile (sign-in, uBOL) before exiting
        try:
            p.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}", timeout=4000).new_browser_cdp_session().send("Browser.close")
        except Exception:
            pass
        for _ in range(32):
            time.sleep(0.25)
            if not port_open():
                graceful = True
                break
    left = yt_pids()
    for pid in left:  # anything still on yt-profile after the graceful close
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    after = yt_pids()
    if after:
        return f"error: {len(after)} yt-profile chrome.exe still running"
    return ("ok: Chrome stopped" + (" cleanly" if graceful else "") +
            (f", killed {len(left)} leftover process(es)" if left else "") + ", 0 yt-profile processes left")


def main():
    cmd, arg = (sys.argv[1] if len(sys.argv) > 1 else "status"), " ".join(sys.argv[2:]).strip()
    with sync_playwright() as p:
        if cmd == "stop":
            out(stop(p), 0)
        if cmd not in ("play_url", "play_home", "search", "pause", "resume", "toggle", "next", "volume", "status"):
            out(f"error: unknown command {cmd!r}", 1)  # before launching Chrome for nothing
        ensure_browser()
        page = yt_page(p.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}", timeout=5000))
        if cmd == "play_url":
            if not arg.startswith(("https://www.youtube.com/", "https://youtube.com/", "https://youtu.be/", "https://m.youtube.com/")):
                out("error: play_url needs a youtube.com or youtu.be URL", 1)
            out(play(page, arg))
        if cmd == "play_home":
            page.goto(HOME, wait_until="domcontentloaded", timeout=9000)
            href = first_watch_link(page, "ytd-rich-item-renderer a[href*='/watch?v=']", 5000)
            if not href:
                out("error: home feed is empty (this profile has no sign-in/history); use search", 1)
            out(play(page, href))
        if cmd == "search":
            if not arg:
                out("error: search needs a query", 1)
            page.goto(HOME + "results?search_query=" + urllib.parse.quote_plus(arg), wait_until="domcontentloaded", timeout=9000)
            href = first_watch_link(page, "ytd-video-renderer a[href*='/watch?v=']", 6000)
            out(play(page, href) if href else f"error: no results for {arg!r}", 0 if href else 1)
        if cmd == "next":
            # Next button's link, else the first related video (live streams have no Next link)
            href = page.evaluate("""() => { const a = document.querySelector('.ytp-next-button');
                if (a && a.href && a.href.includes('/watch')) return a.href;
                const cur = new URL(location.href).searchParams.get('v');
                const r = [...document.querySelectorAll('#related a[href*="/watch?v="], #secondary a[href*="/watch?v="]')]
                    .find(x => new URL(x.href).searchParams.get('v') !== cur);
                return r ? r.href : null; }""")
            out(play(page, href) if href else "error: no next video", 0 if href else 1)
        js = {"pause": "e.pause(); return true;", "resume": "e.play(); return true;",
              "toggle": "e.paused ? e.play() : e.pause(); return true;"}
        if cmd in js:
            if video(page, js[cmd]) is None:
                out("error: no video on page", 1)
            time.sleep(0.4)
            if cmd == "pause" or (cmd == "toggle" and video(page, "return e.paused;")):
                for _ in range(3):  # YouTube's player can restart a video that is still starting up; pause until it sticks
                    time.sleep(0.8)
                    if video(page, "return e.paused;"):
                        break
                    video(page, "e.pause(); return true;")
            out(status(page))
        if cmd == "volume":
            if not arg.isdigit() or int(arg) > 100:
                out("error: volume needs 0-100", 1)
            video(page, f"e.muted = false; e.volume = {int(arg) / 100}; return true;")
            out(status(page))
        if cmd == "status":
            out(status(page))
        out(f"error: unknown command {cmd!r}", 1)


try:
    main()
except Exception as e:
    out(f"error: {type(e).__name__}: {str(e).splitlines()[0][:150]}", 1)
