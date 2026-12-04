"""YouTube control for Jarvis recipes. One headed Chromium (profile %USERPROFILE%\\jarvis\\yt-profile) stays open;
each command attaches over CDP, acts on the <video> element with JavaScript, prints one line, exits within 15s.
Usage: py yt.py play_url <url> | play_home | favorites | search <query> | pause | resume | toggle | next | volume <0-100> | status | stop
"""
import json
import os
import random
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
MUSIC = "https://music.youtube.com/"
NOTIFY = os.path.join(os.environ["USERPROFILE"], "jarvis-worker", "recipes", "notify.ps1")
FAV = os.path.join(os.environ["USERPROFILE"], "jarvis", "yt-favorites.json")  # cached Recap playlist id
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
    if code and sys.argv[1:2] == ["play_fav"]:  # detached run: nobody reads stdout, so tell the phone
        try:
            subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", NOTIFY,
                            "Jarvis music failed: " + msg[:150]], timeout=10, capture_output=True)
        except Exception:
            pass
    os._exit(code)  # skip Playwright teardown: the browser must stay open


def spawn(*args: str) -> None:
    """Run this script again, detached and windowless, so it outlives the PC agent's command."""
    flags = 0x00000008 | 0x00000200 | 0x08000000
    cmd = [sys.executable, os.path.abspath(__file__), *args]
    # a detached child has no console: give it real stdio (else print/reconfigure fail and it hangs)
    log = open(os.path.join(os.environ["USERPROFILE"], "jarvis", "yt-bg.log"), "a", encoding="utf-8")
    io = dict(stdin=subprocess.DEVNULL, stdout=log, stderr=log)
    try:
        subprocess.Popen(cmd, creationflags=flags | 0x01000000, **io)  # + BREAKAWAY_FROM_JOB when allowed
    except OSError:
        subprocess.Popen(cmd, creationflags=flags, **io)


def quick_favorite():
    """Voice-speed 'favorites': pick from the cached Recap and answer at once; a detached play_fav run loads the
    page (5-9s). None when nothing is cached yet (then the slow path plays and builds the cache)."""
    try:
        with open(FAV, encoding="utf-8") as f:
            c = json.load(f)
    except (OSError, ValueError):
        return None
    songs = c.get("songs") or [[v, ""] for v in c.get("ids", [])]
    if not songs:
        return None
    if time.time() - c.get("t", 0) > 7 * 86400 or not c.get("songs"):
        spawn("refresh_favorites")
    v, name = random.choice(songs)
    spawn("play_fav", f"{MUSIC}watch?v={v}&list={c.get('id', 'LM')}")
    return f"starting: {name or 'a song'} from {c.get('name', 'your favorites')} (music follows in a few seconds)"


if sys.argv[1:2] == ["favorites"]:
    _msg = quick_favorite()
    if _msg:
        out(_msg)
threading.Timer({"refresh_favorites": 60, "play_fav": 25}.get(sys.argv[1] if len(sys.argv) > 1 else "", 14), lambda: out("error: timed out", 1)).start()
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
    title = page.title().removesuffix(" - YouTube Music").removesuffix(" - YouTube")
    if page.url.startswith(MUSIC):  # YT Music keeps the song in its player bar, not the tab title
        page.wait_for_timeout(800)
        title = page.evaluate("""() => { const b = document.querySelector('ytmusic-player-bar');
            const t = b && b.querySelector('.title'), a = b && b.querySelector('.byline');
            return t && t.innerText ? t.innerText + (a ? ' - ' + a.innerText.split('\\u2022')[0].trim() : '') : null; }""") or title
        title = " ".join(title.split())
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


def refresh_favorites(browser) -> str:
    """Find the newest 'YYYY Recap' playlist in the YouTube Music library and cache its song ids (own tab, so
    playback is untouched). Slow (the playlist page renders 100 rows), so it runs detached from 'favorites'."""
    page = browser.contexts[0].new_page()
    try:
        page.goto(MUSIC + "library/playlists", wait_until="domcontentloaded", timeout=12000)
        page.wait_for_selector("a[href*='list=']", timeout=10000, state="attached")
        best = page.evaluate("""() => [...document.querySelectorAll('a[href*="list="]')]
            .map(a => [((a.innerText || a.title || '').match(/\\b(\\d{4}) Recap\\b/) || [])[1], new URL(a.href).searchParams.get('list')])
            .filter(x => x[0] && x[1]).sort().pop() || null""")
        pid, name = (best[1], best[0] + " Recap") if best else ("LM", "Liked Music")
        page.goto(MUSIC + "playlist?list=" + pid, wait_until="domcontentloaded", timeout=12000)
        page.wait_for_selector("ytmusic-responsive-list-item-renderer a[href*='watch?v=']", timeout=20000, state="attached")
        songs = page.evaluate("""() => { const seen = new Set();
            return [...document.querySelectorAll('ytmusic-responsive-list-item-renderer')].map(r => {
                const a = r.querySelector('a[href*="watch?v="]'); if (!a) return null;
                const f = (r.innerText || '').split('\\n').map(x => x.trim()).filter(x => x && x !== '&');
                return [new URL(a.href).searchParams.get('v'), f[0] + (f[1] ? ' - ' + f[1] : '')];
            }).filter(x => x && x[0] && !seen.has(x[0]) && seen.add(x[0])); }""")
        ids = [x[0] for x in songs]
    finally:
        page.close()
    if not ids:
        return f"error: {name} has no songs"
    with open(FAV, "w", encoding="utf-8") as f:
        json.dump({"id": pid, "name": name, "ids": ids, "songs": songs, "t": time.time()}, f)
    return f"ok: {name}, {len(ids)} songs cached"


def favorites(page) -> str:
    """Random song from the cached Recap list, played inside the playlist so the next songs keep auto-loading.
    Refreshes the cache in the background when it is missing or a week old (picks up next year's Recap)."""
    try:
        with open(FAV, encoding="utf-8") as f:
            c = json.load(f)
    except (OSError, ValueError):
        c = {}
    if not c.get("ids") or time.time() - c.get("t", 0) > 7 * 86400:
        spawn("refresh_favorites")
    pid = c.get("id", "LM")
    if not c.get("ids"):  # first run: start the playlist from the top while the list is cached
        return play(page, f"{MUSIC}watch?list={pid}")
    return play(page, f"{MUSIC}watch?v={random.choice(c['ids'])}&list={pid}")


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
        if cmd == "refresh_favorites":
            ensure_browser()
            out(refresh_favorites(p.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}", timeout=8000)))
        if cmd not in ("play_url", "play_fav", "play_home", "favorites", "search", "pause", "resume", "toggle", "next", "volume", "status"):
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
        if cmd == "play_fav":
            out(play(page, arg))
        if cmd == "favorites":
            out(favorites(page))
        if cmd == "search":
            if not arg:
                out("error: search needs a query", 1)
            page.goto(HOME + "results?search_query=" + urllib.parse.quote_plus(arg), wait_until="domcontentloaded", timeout=9000)
            href = first_watch_link(page, "ytd-video-renderer a[href*='/watch?v=']", 6000)
            out(play(page, href) if href else f"error: no results for {arg!r}", 0 if href else 1)
        if cmd == "next" and page.url.startswith(MUSIC):  # YT Music has its own player bar
            cur = page.url
            page.click("ytmusic-player-bar .next-button", timeout=3000)
            page.wait_for_function("u => location.href !== u", arg=cur, timeout=5000)
            page.wait_for_timeout(1500)
            out(status(page))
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
