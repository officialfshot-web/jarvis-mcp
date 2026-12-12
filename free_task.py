"""free_task: do a job on the user's PC with free models only (Groq gpt-oss-120b / qwen, Gemini Flash). No Anthropic APIs.

PLAN: Gemini (fallback Groq) turns the short goal into a detailed spec and picks the mode.
BUILD (the spec lists files): Groq gpt-oss -> Groq qwen -> Gemini write every file as JSON; Gemini reviews once
  (only if time and token budget allow) and its fixes are applied; Jarvis uploads each file base64-chunked through
  the pc_run_powershell path, decodes it with [IO.File]::WriteAllBytes, then opens the result in Chrome. 15 min.
ACTION (no files): the model plans PowerShell steps, Jarvis runs them and loops until done. 5 min.
design_rules.md goes into plan/build/review of visual jobs, code_rules.md into build/review; action jobs get neither.
Every job (spec, files, even partial ones, tokens, result) is saved to ~/jarvis/jobs/<timestamp>/.
Stdlib only. Keys: GROQ_API_KEY / GEMINI_API_KEY in /etc/jarvis-mcp.env.
"""
import base64
import contextvars
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import localbrain as brain
import uimatch
import recipematch

MAX_STEPS = 15
ACTION_SECONDS = 110  # action jobs stop themselves before the 120s AI cap
AI_SECONDS = 120  # do_task never blocks longer; a longer build keeps running and lands in last_result()
RAW_SECONDS = 30
BUSY = threading.Lock()  # one AI job at a time (a repeated call used to start a second copy)
LAST: dict = {}  # "w": front window (title | url) after the last UI step; keys/typing refuse if it changed
SEEN: dict = {}  # last locate: x, y, window title, pixel fingerprint of that spot; consumed by the next click
FP_TOL = 22  # mean grey-level difference (0-255) of the spot allowed between locate and click
FP = ("\ndef fp(x,y):\n im=g.screenshot(region=(max(0,x-40),max(0,y-20),80,40)).convert('L').resize((16,8))\n"
      " return list(im.tobytes())\n"
      "def diff(a,b):\n return sum(abs(p-q) for p,q in zip(a,b))/max(1,len(a))\n")
CANCEL = threading.Event()  # set by cancel_task(): the running AI job stops at its next step
PLAN_CALL = 25  # max seconds per plan-stage model call (Gemini overloads used to eat 150s here)
YT_INTENTS = [  # (pattern on the lowercased goal, yt.py command, group holding the argument or 0)
    (r"^(?:play|search(?: for)?|put on|find)\s+(.+?)\s+on (?:youtube|yt)$", "search", 1),
    (r"^(?:youtube|yt)\s+(?:search(?: for)?|play)\s+(.+)$", "search", 1),
    (r"^play (?:me )?(?:one of |some(?:thing)? (?:of |from )?)?my (?:fav(?:ou?rite)?s?|recap)(?: songs?| music)?$"
     r"|^play (?:me )?something i like$|^(?:youtube|yt) favorites$", "favorites", 0),
    (r"^play (?:my )?(?:youtube|yt)(?: home(?:page)?| feed)?$|^(?:youtube|yt) play_home$", "play_home", 0),
    (r"^(?:pause|stop playing) (?:the |my |this )?(?:youtube|yt|video|music|song)(?: on .+)?$"
     r"|^stop (?:the |my |this )?(?:music|song|video)(?: on .+)?$"
     r"|^(?:youtube|yt) pause$|^pause$", "pause", 0),
    (r"^(?:resume|unpause|continue|keep playing) (?:the |my )?(?:youtube|yt|video|music|song)(?: on .+)?$"
     r"|^(?:youtube|yt) resume$|^(?:resume|unpause)$", "resume", 0),
    (r"^(?:next|skip)(?: (?:this|the|current|currently playing))*(?: (?:youtube|yt))?(?: video| song| track)?"
     r"(?: (?:on|in) .+)?$|^(?:youtube|yt) next$|^(?:play )?(?:the )?next (?:song|video|track)$", "next", 0),
    (r"^(?:open |go to )?(?:youtube|yt)(?: music)? and play (?:me )?(?:a |one of |some )?(?:my |the user'?s? |user )?"
     r"fav(?:ou?rite)?s?(?: songs?| music)?$", "favorites", 0),
    (r"^(?:open |go to )?(?:youtube|yt)(?: music)? and (?:play|search(?: for)?) (.+)$", "search", 1),
    (r"^(?:youtube |yt )?volume (?:to )?(\d{1,3})%?$", "volume", 1),
    (r"^(?:stop|close|quit) (?:the )?(?:youtube|yt)(?: music)?(?: tab)?$|^(?:youtube|yt) stop$"
     r"|^close (?:the )?music tab$", "stop", 0),
    (r"^(?:what'?s playing|(?:youtube|yt) status|what (?:song|video) is (?:this|playing)|what'?s this song"
     r"|what song is on)\??$", "status", 0),
]

_YT_RX = [(re.compile(p), c, g) for p, c, g in YT_INTENTS]  # compiled once at import


_APPS = {"notepad": "notepad", "calculator": "calc", "calc": "calc", "paint": "mspaint", "explorer": "explorer",
         "file explorer": "explorer", "files": "explorer", "task manager": "taskmgr", "settings": "ms-settings:",
         "spotify": "spotify:", "control panel": "control", "command prompt": "cmd", "cmd": "cmd",
         "powershell": "powershell", "terminal": "wt", "snipping tool": "ms-screenclip:", "chrome": "chrome"}
_SITES = {"youtube": "https://www.youtube.com", "youtube music": "https://music.youtube.com", "yt music": "https://music.youtube.com",
          "gmail": "https://mail.google.com", "my email": "https://mail.google.com", "google": "https://www.google.com",
          "github": "https://github.com", "netflix": "https://www.netflix.com", "claude": "https://claude.ai",
          "chatgpt": "https://chatgpt.com", "roblox": "https://www.roblox.com", "amazon": "https://www.amazon.com",
          "instagram": "https://www.instagram.com", "maps": "https://maps.google.com", "google maps": "https://maps.google.com",
          "drive": "https://drive.google.com", "google drive": "https://drive.google.com", "twitch": "https://www.twitch.tv",
          "reddit": "https://www.reddit.com"}
try:  # the owner's own sites (HUD, domain, school/government portals) come from git-ignored local.json
    import local_cfg as _lc
    if _lc.DOMAIN and _lc.DOMAIN != "example.com":
        _SITES.update({"the hud": f"https://hud.{_lc.DOMAIN}", "hud": f"https://hud.{_lc.DOMAIN}",
                       "my site": f"https://{_lc.DOMAIN}", _lc.DOMAIN.split(".")[0]: f"https://{_lc.DOMAIN}"})
    _SITES.update({str(k).lower(): str(v) for k, v in dict(_lc.C.get("sites") or {}).items()})
except Exception:
    pass
_KILL = {"notepad": "notepad", "calculator": "CalculatorApp", "calc": "CalculatorApp", "paint": "mspaint",
         "spotify": "Spotify", "task manager": "Taskmgr", "roblox": "RobloxPlayerBeta", "roblox studio": "RobloxStudioBeta",
         "discord": "Discord", "steam": "steam", "fortnite": "FortniteClient-Win64-Shipping", "epic games": "EpicGamesLauncher",
         "voicemeeter": "voicemeeterpro", "command prompt": "cmd", "cmd": "cmd", "obs": "obs64", "vlc": "vlc",
         "word": "WINWORD", "excel": "EXCEL", "settings": "SystemSettings"}  # never chrome: he keeps important tabs
_APPS.update({"discord": "discord:", "steam": "steam:", "roblox studio": "roblox-studio:", "word": "winword",
              "excel": "excel", "voicemeeter": "voicemeeterpro", "obs": "obs64", "camera": "microsoft.windows.camera:",
              "clock": "ms-clock:", "store": "ms-windows-store:", "microsoft store": "ms-windows-store:"})
_OPEN_RX = re.compile(r"^(?:open|launch|start|pull up|bring up|go to|take me to)\s+(?:up\s+)?(?:the\s+|my\s+|a\s+|an\s+)?(.+?)"
                      r"(?:\s+(?:app|application|program|website|site|page|window))?"
                      r"(?:\s+(?:in|on)\s+(?:chrome|the browser|a new tab|my pc|the pc|my computer|lenovo))?$")
_URL_RX = re.compile(r"^(?:https?://)?(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d+)?(?:/\S*)?$")
_NEWTAB_RX = re.compile(r"^(?:open |make )?(?:a )?new (?:chrome |browser )?tab(?: (?:in|on) (?:chrome|the browser))?(?: (?:and )?(?:go to|open) (.+))?$")
_CLOSE_RX = re.compile(r"^(?:close|quit|exit|kill|shut)\s+(?:down\s+)?(?:the\s+|my\s+)?(.+?)(?:\s+app)?$")
_SEARCH_RX = re.compile(r"^(?:google|search(?: google)?(?: for)?|look up)\s+(.+?)(?:\s+on google)?$")
_INFO = [  # (regex on the cleaned goal, PowerShell that prints the answer)
    (r"\b(?:what|which) (?:version of )?windows\b|\bwindows version\b",
     "$o=Get-CimInstance Win32_OperatingSystem; \"$($o.Caption) version $($o.Version) build $($o.BuildNumber)\""),
    (r"\b(?:screen|display|monitor) resolution\b|\bresolution of (?:this|the|my) (?:screen|computer|pc|monitor)\b",
     "Add-Type -AssemblyName System.Windows.Forms; [System.Windows.Forms.Screen]::AllScreens | ForEach-Object "
     "{ \"$($_.DeviceName): $($_.Bounds.Width)x$($_.Bounds.Height)$(if($_.Primary){' (primary)'})\" }"),
    (r"\b(?:name of (?:this|the|my) (?:computer|pc)|(?:computer|pc)(?:'s)? name)\b", "\"Computer name: $env:COMPUTERNAME\""),
    (r"\b(?:how much )?(?:memory|ram)\b.*\b(?:have|got|free|left|used|is there)\b|\bhow much (?:memory|ram)\b",
     "$o=Get-CimInstance Win32_OperatingSystem; 'RAM: {0:N1} GB free of {1:N1} GB' -f ($o.FreePhysicalMemory/1MB),($o.TotalVisibleMemorySize/1MB)"),
    (r"\b(?:disk|drive|storage|free) space\b|\bspace (?:on|left on|does) (?:the )?(?:c|drive c)\b|\bhow full is (?:my|the) (?:c|drive|disk)\b",
     "Get-PSDrive -PSProvider FileSystem | Where-Object Used | ForEach-Object { '{0}: {1:N0} GB free of {2:N0} GB' -f $_.Name,($_.Free/1GB),(($_.Used+$_.Free)/1GB) }"),
    (r"\bhow long (?:has )?(?:this|the|my) (?:computer|pc)(?: been)? (?:on|up|running)\b|\buptime\b",
     "$u=(Get-Date)-(Get-CimInstance Win32_OperatingSystem).LastBootUpTime; 'Up {0} days {1} h {2} min' -f $u.Days,$u.Hours,$u.Minutes"),
    (r"\b(?:battery|charge) (?:level|percent(?:age)?|left|status)\b|\bhow much battery\b",
     "$b=Get-CimInstance Win32_Battery; if($b){\"Battery $($b.EstimatedChargeRemaining)%\"}else{'No battery (desktop PC)'}"),
    (r"\b(?:my |the |this pc'?s? )?(?:local )?ip(?: address)?\b.*\b(?:what|show|tell)\b|\bwhat(?:'s| is) my ip\b",
     "(Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254*' }).IPAddress -join ', '"),
    (r"\bwhat(?:'s| is) using (?:the most )?(?:cpu|memory|ram)\b|\btop processes\b",
     "Get-Process | Sort-Object WorkingSet64 -Descending | Select-Object -First 5 | ForEach-Object { '{0} {1:N0} MB' -f $_.ProcessName,($_.WorkingSet64/1MB) }"),
    (r"^lock (?:the |my |this )?(?:pc|computer|screen|laptop)$", "rundll32.exe user32.dll,LockWorkStation; 'locked'"),
    (r"^(?:show (?:the |my )?desktop|minimi[sz]e (?:all|everything)(?: windows)?)$",
     "(New-Object -ComObject Shell.Application).MinimizeAll(); 'minimized all windows'"),
    (r"^(?:empty|clear) (?:the )?recycle bin$", "Clear-RecycleBin -Force -ErrorAction SilentlyContinue; 'recycle bin emptied'"),
]
_INFO = [(re.compile(p), ps) for p, ps in _INFO]
_CHROME_KEYS = [  # keys sent to the front Chrome window (only after AppActivate finds Chrome)
    (re.compile(r"^close (?:this |the |current |the current )?(?:chrome |browser )?tab$"), "^w", "closed the current tab"),
    (re.compile(r"^(?:reopen|restore|undo close)(?: the)? (?:last |closed )*tab$"), "^+t", "reopened the last tab"),
    (re.compile(r"^(?:refresh|reload)(?: the| this)?(?: page| tab)?$"), "{F5}", "refreshed"),
    (re.compile(r"^(?:go )?back(?: a page)?$"), "%{LEFT}", "went back"),
    (re.compile(r"^(?:go )?forward(?: a page)?$"), "%{RIGHT}", "went forward"),
    (re.compile(r"^(?:next|switch to the next) tab$"), "^{TAB}", "next tab"),
    (re.compile(r"^(?:previous|prev|last|switch to the previous) tab$"), "^+{TAB}", "previous tab"),
    (re.compile(r"^(?:full ?screen|go full ?screen|exit full ?screen)$"), "{F11}", "toggled full screen"),
]


def _clean_goal(goal: str) -> str:
    """Lowercase, drop voice/polite prefixes ("the user asked by voice from their glasses:", "please", "jarvis")."""
    g = _AU_PREFIX.sub("", goal.strip().lower()).strip()
    g = re.sub(r"\s+(?:please|for me|now|right now)$", "", re.sub(r"[.!?]+$", "", g)).strip()
    return re.sub(r"^(?:please |can you |could you |would you |go ahead and |i want you to )+", "", g)


def _q(x: str) -> str:
    return x.replace("'", "''")


def _chrome(url: str) -> str:
    url = url if re.match(r"^[a-z]+://", url) else "https://" + url
    return f"Start-Process chrome -ArgumentList '--profile-directory=Default','{_q(url)}'; 'opened {_q(url)}'"


def quick_intent(goal: str):
    """(kind, PowerShell) for commands with one fixed answer: open app/site/URL, new/close tab, close an app,
    Google search, PC info, lock, show desktop. None = not a plain command. No AI, ~0.5 s."""
    g = _clean_goal(goal)
    if not g or " and " in g.replace("and go to", "").replace("and open", "") or " then " in g:
        return None  # multi-step jobs go to the planner
    m = _NEWTAB_RX.match(g)
    if m:
        dest = (m.group(1) or "").strip()
        dest = _SITES.get(dest) or (dest if _URL_RX.match(dest) else "")
        return ("open", _chrome(dest or "chrome://newtab")) if dest or not m.group(1) else None
    for rx, ps in _INFO:
        if rx.search(g):
            return "info", ps
    for rx, keys, msg in _CHROME_KEYS:
        if rx.match(g):
            return "key", (f"$w=New-Object -ComObject WScript.Shell; if($w.AppActivate('Google Chrome')){{Start-Sleep -m 150; "
                           f"$w.SendKeys('{keys}'); '{msg}'}} else {{'error: no Chrome window found'}}")
    m = _OPEN_RX.match(g)
    if m:
        x = m.group(1).strip()
        url = _SITES.get(x) or (x if _URL_RX.match(x) else None)
        if url:
            return "open", _chrome(url)
        if x in _APPS:
            return "open", f"Start-Process '{_APPS[x]}'; 'opened {x}'"
        return None
    m = _CLOSE_RX.match(g)
    if m and m.group(1) in _KILL:
        n = _KILL[m.group(1)]
        return "close", (f"$p=Get-Process -Name '{n}' -ErrorAction SilentlyContinue; if($p){{$p | Stop-Process -Force; "
                         f"'closed {m.group(1)}'}} else {{'{m.group(1)} was not running'}}")
    m = _SEARCH_RX.match(g)
    if m and not re.search(r"\b(?:youtube|yt|my files|my computer|the pc|folder)\b", g):
        import urllib.parse
        return "search", _chrome("https://www.google.com/search?q=" + urllib.parse.quote_plus(m.group(1)))
    return None


def open_intent(goal: str):
    q = quick_intent(goal)
    return q[1] if q else None


def yt_intent(goal: str):
    """(command, arg) when the goal is a plain YouTube request, else None."""
    g = re.sub(r"^(?:played|plays|playing)\b", "play", _clean_goal(goal))  # speech-to-text often mishears "play"
    if re.search(r"\bplay\b", g) and re.search(r"\b(?:my|one of my|some of my|user'?s?) fav(?:ou?rite)?s?\b", g) \
            and not re.search(r"\b(?:spotify|then|after that|playlist named)\b", g):
        return "favorites", ""
    for pat, cmd, grp in _YT_RX:
        m = pat.match(g)
        if m:
            return cmd, (m.group(grp) if grp else "")
    return None


_AU_PREFIX = re.compile(r"^(?:the user asked by voice from their glasses:?\s*|(?:please|jarvis|hey|can you|could you|"
                        r"use powershell to|on (?:my |the |this )?(?:pc|computer|lenovo))[,\s]+)+")
_AU_WORD = re.compile(r"\b(?:volume|sound|audio|mute|unmute|louder|quieter|speakers?|headphones?|outputs?|soundbar)\b")
_AU_GENERIC = set("the my a to audio sound output outputs device devices default windows system speaker speakers "
                  "headphone headphones play playing through on use switch change set make it".split())
_AU_LEVELS = {"max": 100, "maximum": 100, "full": 100, "half": 50, "low": 20, "quiet": 15}


UI_KINDS = {"url", "click", "type", "key", "locate", "focus"}
VERIFY_SYS = ("You check whether a PC job really worked, from what is on screen NOW. Reply ONLY JSON "
              '{"achieved": "yes" | "no" | "unsure", "why": "<one short line>"}. '
              "no = the screen clearly shows the goal was NOT done (wrong page, wrong item, error). "
              "unsure = the screen text cannot tell. Never say yes without evidence on screen.")


def _verify(goal: str, claim: str, title: str, screen: str, job: dict) -> tuple:
    """Independent check of a claimed UI success against the live screen. -> (verdict, why)."""
    try:
        d = _call(["groq", "qwen", "gemini", "gemini2", "openrouter", "ollama"],
                  [{"role": "system", "content": VERIFY_SYS},
                   {"role": "user", "content": f"Goal: {goal}\nThe job says: {claim}\nFront window title: {title}\n"
                                               f"Text on screen (OCR):\n{screen[:3500]}"}],
                  time.time() + 25, job, "verify", cap=8, escalate=False)
        v = str(d.get("achieved", "unsure")).lower()
        return (v if v in ("yes", "no", "unsure") else "unsure"), str(d.get("why", ""))[:160]
    except Exception as e:
        return "unsure", f"verifier unavailable: {str(e)[:80]}"


_ERR_RX = re.compile(r"(?im)^\s*(?:error|failed|failure)\b|Traceback \(most recent|TimeoutError|Exception:")


def _step_error(out: str) -> bool:
    """True when a step's output reports an error even though the process exited 0."""
    return bool(_ERR_RX.search(out or ""))


def misses(top: int = 25) -> list:
    """Most common commands that still needed the AI (from [miss] log lines): turn the repeats into regex rules."""
    from collections import Counter
    try:
        lines = LOG.read_text(errors="replace").splitlines()
    except OSError:
        return []
    c = Counter(m.group(1) for l in lines for m in [re.search(r"\[miss\] '(.*)'$", l)] if m)
    return c.most_common(top)


def _proof(outcomes: list) -> str:
    """Why a claimed success is NOT backed by the job's own steps ('' = backed). outcomes: ok True/False per action
    step, in order. 9 of 72 AI successes in the log had no successful step or ended on a failed one."""
    if not any(outcomes):
        return "no step in this job succeeded"
    if not outcomes[-1]:
        return "the last step FAILED and nothing after it succeeded"
    return ""


def audio_intent(goal: str):
    """(audio.ps1 command, arg) for a plain PC volume/mute/output request, else None. YouTube's own player volume
    and requests that combine several things go elsewhere (the AI is told to use audio.ps1 too)."""
    g = _AU_PREFIX.sub("", re.sub(r"[.!?]+$", "", goal.strip().lower())).strip()
    if not _AU_WORD.search(g) or re.search(r"\b(?:youtube|yt|spotify|chrome|discord|game)\b|\band\b", g):
        return None
    if re.match(r"^(?:what(?:'s| is| are)?|which|list|show)\b.*\b(?:outputs?|devices?|speakers)\b", g):
        return "list", ""
    if re.match(r"^(?:what(?:'s| is)|how loud|check)\b.*\b(?:volume|sound)\b", g):
        return "get", ""
    m = re.match(r"^(?:switch|change|set|move|send)\b.*?\b(?:output|audio|sound|speakers?)\s+(?:to|on|through)\s+(.+)$"
                 r"|^(?:play|use)\s+(?:audio|sound)\s+(?:on|through|from)\s+(.+)$|^use (?:the )?(.+?) (?:speakers?|headphones?|soundbar)$", g)
    if m:
        name = next(x for x in m.groups() if x)
        words = [w for w in name.split() if w not in _AU_GENERIC]
        return "output", " ".join(words) or name
    if re.match(r"^unmute\b|^turn (?:the )?(?:sound|volume|audio) (?:back )?on$", g):
        return "unmute", ""
    if re.match(r"^(?:mute|silence)\b|^turn (?:the )?(?:sound|volume|audio) off$", g):
        return "mute", ""
    if not re.search(r"\b(?:volume|sound|audio|louder|quieter)\b", g):
        return None
    n = re.search(r"\b(\d{1,3})\s*(?:%|percent\b)?", g)
    level = next((v for k, v in _AU_LEVELS.items() if re.search(rf"\b{k}\b", g)), None)
    if n and re.search(r"\bto\s+\d", g) and int(n.group(1)) <= 100:  # "up to 50" / "down to 10" = a level
        return "set", n.group(1)
    if re.search(r"\b(?:up|louder|increase|raise|higher|boost)\b", g):
        return "up", n.group(1) if n else "10"
    if re.search(r"\b(?:down|quieter|lower|decrease|reduce|less)\b", g):
        return "down", n.group(1) if n else "10"
    if n and int(n.group(1)) <= 100:
        return "set", n.group(1)
    if level is not None:
        return "set", str(level)
    return None


RAW_CMD = re.compile(r"^\s*(?:[&.$]|[a-z]+-[a-z]+\b|(?:ping|ipconfig|dir|ls|cd|echo|cat|winget|git|py|python|"
                     r"npm|node|tasklist|taskkill|whoami|hostname|systeminfo|netstat|nslookup|curl|choco)\b)", re.I)
OPEN_URL = r"""
import pygetwindow as w,subprocess,time,os,webbrowser
B=lambda:{x._hWnd:x for x in w.getAllWindows() if x.title.endswith(('Google Chrome','Edge','Firefox'))}
a=B();u=URL
import winreg
try:  # the user's default browser (its profile is the signed-in one), in a new window we can find and focus
  pid=winreg.QueryValueEx(winreg.OpenKey(winreg.HKEY_CURRENT_USER,r'Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice'),'ProgId')[0]
  cmd=winreg.QueryValue(winreg.HKEY_CLASSES_ROOT,pid+r'\shell\open\command')
  exe=cmd.split('"')[1] if cmd.startswith('"') else cmd.split()[0]
except OSError: exe=''
ch=os.path.expandvars(r'%ProgramFiles%\Google\Chrome\Application\chrome.exe')
if os.path.exists(ch): exe=ch  # always Chrome (never Edge), on the F-shot profile so the profile picker never eats the link
subprocess.Popen([exe,'--profile-directory=Default','--force-renderer-accessibility',u]) if exe.lower().endswith('chrome.exe') else (subprocess.Popen([exe,u]) if exe.lower().endswith(('msedge.exe','brave.exe')) else webbrowser.open(u,new=2))
n=None
for _ in range(40):
  time.sleep(0.25);d=[v for h,v in B().items() if h not in a]
  if d: n=d[0];break
n=n or (list(B().values()) or [None])[0]
if n:
  g.press('alt')
  try: n.activate()
  except Exception: pass
  try: n.maximize()
  except Exception: pass
  time.sleep(0.5)
print('opened; front window:',w.getActiveWindowTitle())
"""
# click coords are 0-1000 of the screen; on the lock screen every UI step stops with one clear line
# defines _where(): front window title plus, for Chrome/Edge, the page URL
WHERE_PY = ("import pygetwindow as _w,time\ndef _where():\n t=str(_w.getActiveWindowTitle());u=''\n"
            " if not t.endswith(('Chrome','Edge','Brave')): return t\n"  # URL lookup searches the UI tree: ~0.9 s wasted elsewhere
            " try:\n  import uiautomation as a\n  e=a.ControlFromHandle(a.GetForegroundWindow())"
            ".EditControl(searchDepth=15,Name='Address and search bar')\n"
            "  u=e.GetValuePattern().Value if e.Exists(0.5,0.1) else ''\n except Exception: pass\n"
            " return t+(' | '+u if u else '')\n")
# prints the front window title and the named on-screen controls of the front window + taskbar as
# [name, x, y] with x,y the center on a 0-1000 scale (normalized by UIA's own screen size, so DPI scaling cancels)
UIA_LIST_PY = ("import uiautomation as a,json,time\n"
               "K={'ButtonControl','HyperlinkControl','EditControl','MenuItemControl','ListItemControl','CheckBoxControl',"
               "'TabItemControl','ComboBoxControl','RadioButtonControl','TreeItemControl','SplitButtonControl','TextControl'}\n"
               "SW,SH=a.GetScreenSize()\n"
               "def walk(root,budget):\n t0=time.time();out=[]\n"
               " for c,_ in a.WalkControl(root,maxDepth=80):\n"
               "  if time.time()-t0>budget: break\n"
               "  try:\n   n=(c.Name or '').strip()\n"
               "   if c.ControlTypeName in K and n and not c.IsOffscreen:\n"
               "    r=c.BoundingRectangle\n"
               "    if r.right>r.left and r.bottom>r.top: out.append([n[:60],round((r.left+r.right)/2/SW*1000),round((r.top+r.bottom)/2/SH*1000),c.ControlTypeName[:-7]])\n"
               "  except Exception: pass\n return out\n"
               "import pygetwindow as _w;print('TITLE:'+str(_w.getActiveWindowTitle()))\n"  # same source as locate's later check
               "fg=a.ControlFromHandle(a.GetForegroundWindow())\n"
               "els=walk(fg,2.5);tb=a.PaneControl(searchDepth=1,ClassName='Shell_TrayWnd')\n"
               "if tb.Exists(0,0): els+=walk(tb,0.8)\n"
               "print('SCREEN:%d,%d'%(SW,SH));print('UIA:'+json.dumps(els[:250]))\n")
UI_PY = ("import pyautogui as g,sys,ctypes;U=ctypes.windll.user32;U.OpenInputDesktop.restype=ctypes.c_void_p;"
         "U.SwitchDesktop.argtypes=[ctypes.c_void_p];_d=U.OpenInputDesktop(0,0,256);"
         "_d and U.SwitchDesktop(_d) or (print('failed: the PC is locked, sign in on the Lenovo first'),sys.exit(1));"
         "g.FAILSAFE=False;g.PAUSE=0.02;W,H=g.size()\n"
         # pygetwindow raises NameError when no window has focus (e.g. after Explorer relaunches): treat as ''
         "import pygetwindow as _pw\ndef _safe_title(_f=_pw.getActiveWindowTitle):\n try: return _f()\n"
         " except Exception: return ''\n_pw.getActiveWindowTitle=_safe_title\n")
BUILD_SECONDS = 900
FEED_CHARS = 500
CHUNK = 6000  # base64 chars per call: the agent wraps commands (~3x) and Windows caps a command line at 32k
LOG = Path.home() / "jarvis" / "logs" / "free_task.log"
STATS = LOG.with_name("free_task_stats.json")
JOBS = Path.home() / "jarvis" / "jobs"
DOCTOR = Path.home() / "work" / "data" / "doctor_queue.jsonl"  # failed jobs for the daily Claude doctor; it clears what it fixed
WORKER = r"$env:USERPROFILE\jarvis-worker"
# Groq models in preference order, from /etc/jarvis-mcp.env; the first two that Groq's live list serves are used
GROQ_PREFS = [m.strip() for m in os.environ.get(
    "FREE_TASK_GROQ_MODELS", os.environ.get("FREE_TASK_GROQ_MODEL", "openai/gpt-oss-120b")).split(",") if m.strip()]
_GROQ_LIVE: list = []  # resolved [primary, second]; cleared on a 404 so the next call re-resolves
GEMINI_MODEL = os.environ.get("FREE_TASK_GEMINI_MODEL", "gemini-flash-latest")
GEMINI2_MODEL = os.environ.get("FREE_TASK_GEMINI2_MODEL", "gemini-flash-lite-latest")  # own daily quota on the free tier
MAX_OUT = {"openrouter": 16384, "ollama": 4096, "groq": 65536, "qwen": 16384, "gemini": 65536, "gemini2": 65536, "claude": 32000}  # each model's max output tokens (Groq rejects qwen above 16384 with HTTP 400)
# shortcut: free-tier daily token caps are hardcoded; update them if Groq/Google change their limits
DAILY_TOKENS = {"openrouter": 1_000_000, "ollama": 10**12, "groq": 200_000, "qwen": 500_000, "gemini": 2_000_000, "gemini2": 2_000_000, "claude": 10**12}
NEAR_LIMIT = 0.9  # skip a provider once it has used this share of its daily tokens
UI_EXT = (".html", ".htm", ".css", ".svg", ".jsx", ".tsx", ".vue")
UI_WORDS = re.compile(r"\b(page|site|website|dashboard|hud|ui|app|landing|html|css|design|game|portfolio|"
                      r"interface|screen|widget|chart|visual)", re.I)

PLAN_SYS = """You are a senior product designer and front-end architect. Turn the user's short goal for their
Windows PC into a precise spec. Reply with ONLY a JSON object, no prose, no code fences:
{"mode": "build" | "edit" | "action", "ui": true | false, "style_ref": "<one real-world style reference or empty>",
 "spec": "<markdown spec>", "files": ["<exact absolute Windows path>", ...],
 "open": "<file path or URL to open in Chrome when done, or empty>",
 "edit": ["<exact absolute path of an EXISTING file to change>", ...], "check": "<command from the goal that verifies the edit, or empty>", "cwd": "<folder to run check in>"}
- "build" when the goal means creating files (pages, apps, scripts, documents): list every file in "files".
  "action" when it only means operating the PC (open apps, type, click, run commands): "files" is [].
  "edit" when the goal changes files that ALREADY exist (never "build" or "action" for those: build rewrites
  whole files): list them in "edit", "files" is [], put the goal's verify command in "check", folder in "cwd".
  "ui" is true when the result is something people look at (page, app, dashboard, game).
- User profile: {home}. Desktop: {desktop}. Use exact full paths inside the profile only (a new folder on the
  Desktop for multi-file projects). Prefer ONE self-contained HTML file (inline CSS/JS, opens from file://,
  no build step, no dependencies except Google Fonts) unless the goal truly needs more.
- For ui builds, name ONE real-world style reference in "style_ref" (e.g. "like Linear's docs", "like a Teenage
  Engineering product page", "like a Bloomberg terminal") and commit to it. The spec opens with one paragraph
  stating that reference, the visual direction, exact hex palette, font pairing and layout.
- Build spec sections: Purpose; Direction (that paragraph); Layout (regions, grid, hierarchy, responsive);
  Features; Interactions and states; Content (real, specific copy and data relevant to the user, never lorem
  ipsum); Files (what each holds). Be detailed: the builder only sees your spec.
- Action spec: a short numbered list of what to do on the PC."""

BUILD_SYS = """You are an expert front-end engineer. Build exactly what the spec describes, complete, working and
polished. Reply with ONLY a JSON object, no prose, no code fences:
{"files": [{"path": "<exact Windows path from the spec>", "content": "<full file content>"}],
 "open": "<path or URL to open in Chrome>", "summary": "<one line: what was built and where>"}
- Build at FULL length: every feature in the spec, finished and rich. Never shorten, abbreviate or skip parts;
  long output is fine (if you get cut off you will be asked to continue).
- Every file in full: no TODOs, no placeholders, no "rest of code here", no lorem ipsum.
- Must work by double-clicking the file (file:// URL): no server, no build step, no modules from local paths.
- No console errors. Escape the JSON strings correctly."""

REVIEW_SYS = """You are a strict senior front-end reviewer. Compare the files against the plan/spec and every rule
below: JS errors, broken or missing features, layout and visual problems, accessibility basics, rule violations.
Reply with ONLY a JSON object, no prose, no code fences:
{"ok": true, "notes": "<one line>"} when nothing important needs fixing, otherwise
{"ok": false, "notes": "<one line: what you fixed>", "files": [{"path": "...", "content": "<full corrected file>"}]}
with ONLY the changed files, each written in full (never shortened)."""

SYSTEM = """You control a Windows PC by planning PowerShell steps. Reply with ONLY a JSON object, no prose:
{"steps": [STEP, ...]}  where each STEP is one of
  {"type": "ps", "command": "<one PowerShell command or short script>"}
  {"type": "recipe", "name": "<saved recipe name>", "args": "<text args or empty>"}
  {"type": "url", "url": "<https://...>"}   opens it in the default browser on the user's desktop
  {"type": "locate", "what": "<the control's VISIBLE name or text, e.g. 'the Sign in button', 'Spotify on the taskbar'>"}
      finds that named control (or its text on screen) and returns its center as x,y on a 0-1000 scale; it
      reports not found rather than guess, so use the exact words shown on screen
  {"type": "click", "x": <0-1000>, "y": <0-1000>, "clicks": 1}   real mouse click; ONLY at the x,y the LAST locate returned
  {"type": "focus", "app": "<window title or program name>"}   brings that window to the front (launches it if needed)
  {"type": "type", "app": "<window or program>", "text": "<text>", "enter": false}   focuses it, pastes text (newlines kept)
  {"type": "type", "text": "<text>"}   types into whatever already has focus (prefer the app form above)
  {"type": "key", "keys": "<enter | space | k | ctrl+l | alt+tab ...>"}   presses a key or shortcut
  {"type": "wait", "seconds": <1-10>}
  {"type": "title"}   returns the title of the front window (use it to verify, e.g. a playing YouTube video's tab)
  {"type": "done", "ok": true|false, "summary": "<one line: what happened, plus any file path or URL>"}
Rules:
- Shell/PowerShell commands ALWAYS go in a ps step: its output comes back to you. Never open a terminal, Run box or
  Notepad to type commands, and never paste the clipboard. As soon as a step's output answers the goal, send done
  with that output in summary.
- Runs as the logged-in user, no admin. url/locate/click/type/key act on the REAL interactive desktop (pyautogui):
  use them for any UI work (never SendKeys/WScript tricks). locate before clicking anything whose position you
  don't know; wait 3-5s after opening a page.
  Before "done" ok=true for UI goals, verify (title or locate); never claim success you did not check. ps steps must never wait for input or open blocking editors.
- NO BLIND CLICKS: every click must come right after a locate of that exact thing, using the x,y it returned.
  A click is refused if no locate came first, the x,y differ, the front window changed, or the screen at that
  spot changed since the locate. One locate = one click; locate again before the next click.
- Every UI result ends with "front window: <title>". Read it before every next step. If it is not the app/page the
  goal needs, focus the right window or open the right URL first; if you cannot get there, send done ok=false.
  Keys and typing without "app" are refused if the front window or page changed since your last step.
  If locate says "not found", do not guess coordinates: scroll, wait, or send done ok=false.
- Return 1-3 steps at a time. After they run you get their output (trimmed) and plan the next ones.
- Prefer a saved recipe when one fits. Use the url step for web pages.
- Never format disks, delete system folders or registry keys, or reboot, unless the goal explicitly allows it.
- When the goal is achieved (or impossible), send a single "done" step. Put any created file path or URL in summary.
- Open web pages ONLY with the url step (it brings the browser to the front). Open other apps with Start-Process. Never run interactive programs (cmd, powershell, notepad, python) directly; they block and hang the job.
"""

# Destructive patterns: blocked unless the goal contains "allow destructive".
_SYS_DIR = r"(?:[a-z]:\\?(?:\s|$|['\"])|[a-z]:\\(?:windows|program files|programdata|users\\?(?:\s|$|['\"]))|\$env:(?:windir|systemroot|programfiles|systemdrive)|system32)"
BLOCK = [
    (r"\bformat(?:-volume)?\b\s+[a-z]:|\bformat-volume\b|\bclear-disk\b|\binitialize-disk\b|\bdiskpart\b", "disk format/wipe"),
    (r"\b(?:remove-item|rm|del|erase|rd|rmdir|ri)\b[^|;]*(?:-r(?:ecurse)?\b|/s\b)[^|;]*" + _SYS_DIR, "recursive delete of a system folder"),
    (r"\b(?:remove-item|rm|del|erase|rd|rmdir|ri)\b[^|;]*" + _SYS_DIR + r"[^|;]*(?:-r(?:ecurse)?\b|/s\b)", "recursive delete of a system folder"),
    (r"\breg(?:\.exe)?\s+delete\b|\bremove-item(?:property)?\b[^|;]*\b(?:hklm|hkcu|hkcr|hku|hkcc|registry)::?", "registry delete"),
    (r"\bbcdedit\b|\bvssadmin\b[^|;]*\bdelete\b|\bcipher\b[^|;]*/w|\bstop-computer\b|\brestart-computer\b|\bshutdown(?:\.exe)?\b", "system-level destructive command"),
]

# All BLOCK patterns as one compiled regex (one C-level pass); group bN tells which rule hit.
_BLOCK_RX = re.compile("|".join(f"(?P<b{i}>{p})" for i, (p, _) in enumerate(BLOCK)), re.IGNORECASE)


def _log(line: str) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n")
    except OSError:
        pass


def _stats() -> dict:
    try:
        return json.loads(STATS.read_text()) if STATS.exists() else {}
    except (OSError, ValueError):
        return {}


def _count(model: str, limited: bool = False, tokens: int = 0) -> None:
    """Bump today's call, rate-limit and token counters for a provider. Keeps the last 14 days."""
    try:
        d = _stats()
        day = d.setdefault(time.strftime("%Y-%m-%d"), {})
        day[model] = day.get(model, 0) + 1
        if limited:
            day[model + "_429"] = day.get(model + "_429", 0) + 1
        if tokens:
            day[model + "_tok"] = day.get(model + "_tok", 0) + tokens
        STATS.parent.mkdir(parents=True, exist_ok=True)
        STATS.write_text(json.dumps({k: d[k] for k in sorted(d)[-14:]}))
    except (OSError, ValueError):
        pass


def _near_limit(name: str) -> bool:
    used = _stats().get(time.strftime("%Y-%m-%d"), {}).get(name + "_tok", 0)
    return used >= NEAR_LIMIT * DAILY_TOKENS[name]


def _jobs_today() -> list:
    out = []
    for d in JOBS.glob(time.strftime("%Y%m%d") + "-*"):
        try:
            out.append(json.loads((d / "result.json").read_text()))
        except (OSError, ValueError):
            pass
    return out


def stats_line() -> str:
    """One line for lab_status: today's free-model calls, tokens, rate-limit hits and jobs."""
    day = _stats().get(time.strftime("%Y-%m-%d"), {})
    jobs = _jobs_today()
    build = sum(j.get("mode") == "build" for j in jobs)
    prov = ", ".join(f"{n} {day.get(n, 0)} calls/{day.get(n + '_tok', 0) // 1000}k tok"
                     + (f"/{day[n + '_429']}x429" if day.get(n + "_429") else "") for n in DAILY_TOKENS)
    return (f"Free models today: {prov}; jobs {len(jobs)} ({build} build, {len(jobs) - build} action, "
            f"{sum(bool(j.get('ok')) for j in jobs)} ok)")


EDIT_SYS = """You edit existing files on a Windows PC. Reply with ONLY a JSON object, no prose, no code fences:
{"edits": [{"path": "<exact path from the file list>", "old": "<text copied exactly from the file>", "new": "<replacement>"}],
 "summary": "<one line: what changed>"}
- "old" is copied character for character from the CURRENT file and appears exactly once in it; add surrounding
  lines until it is unique. To replace a whole function, put its full current text in "old".
- Change only what the goal asks and keep every other line. Reuse the file's own helpers, names, constants and
  patterns; never invent functions, opcodes or APIs the file does not already use or define.
- Write complete code: no placeholders, no "..." and no TODOs.
- When a check failed, its output follows the files: fix the cause with new edits against the current text."""
EDIT_ROUNDS = 3  # edit -> check -> feed the error back; after the last round the original is restored
READ_CHUNK = 16000  # base64 chars read from the PC per call
EDIT_WORDS = re.compile(r"\b(edit|modify|replace|rewrite|fix|update|change)\b", re.I)


def _apply(text: str, edits: list) -> tuple[str, list]:
    """Apply {old, new} edits in order. One whose old text is missing or not unique is skipped and reported."""
    bad = []
    for e in edits:
        old, new = str(e.get("old", "")), str(e.get("new", ""))
        n = text.count(old) if old else 0
        if n != 1:
            bad.append(f"old text {'not found' if n == 0 else f'found {n} times'}: {old[:80]!r}")
            continue
        text = text.replace(old, new)
    return text, bad


def _blocked(cmd: str, goal: str) -> str | None:
    if "allow destructive" in goal.lower():
        return None
    m = _BLOCK_RX.search(cmd)
    return BLOCK[int(m.lastgroup[1:])][1] if m else None


def _post(url: str, body: dict, headers: dict, timeout: int) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) jarvis-free-task/1.0", **headers}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


HERE = Path(__file__).parent


def _rules(sys_txt: str, *names: str) -> str:
    """Append rule files like design_rules.md (re-read every call so edits apply at once); skip missing ones."""
    for n in names:
        try:
            sys_txt += f"\n\n{n.upper()} RULES (mandatory):\n" + (HERE / f"{n}_rules.md").read_text().strip()
        except OSError:
            pass
    return sys_txt


def _groq(messages: list, timeout: int, json_mode: bool = True, max_tokens: int = 8192,
          temperature: float = 0.1, model: str = "") -> tuple[str, bool, int]:
    """Returns (text, cut_off, tokens_used)."""
    key = os.environ.get("GROQ_API_KEY", "")
    if not key:
        raise RuntimeError("GROQ_API_KEY not set")
    model = model or _groq_models()[0]
    body = {"model": model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens}
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    if "qwen" in model:
        body["reasoning_format"] = "hidden"  # keep <think> text out of the JSON
    try:
        r = _post("https://api.groq.com/openai/v1/chat/completions", body, {"Authorization": f"Bearer {key}"}, timeout)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            _GROQ_LIVE.clear()  # model retired: re-check the live list next call
        raise
    c = r["choices"][0]
    return (c["message"].get("content") or "", c.get("finish_reason") == "length",
            int(r.get("usage", {}).get("total_tokens", 0)))


def _qwen(messages: list, timeout: int, json_mode: bool = True, max_tokens: int = 8192,
          temperature: float = 0.1) -> tuple[str, bool, int]:
    if not os.environ.get("GROQ_API_KEY"):
        raise RuntimeError("GROQ_API_KEY not set")
    m = _groq_models()
    if len(m) < 2:
        raise RuntimeError("no second Groq model from FREE_TASK_GROQ_MODELS is live")
    return _groq(messages, timeout, json_mode, max_tokens, temperature, m[1])


def _groq_models() -> list:
    """Configured Groq models that Groq currently serves, in preference order (cached until a 404)."""
    if not _GROQ_LIVE:
        r = urllib.request.Request("https://api.groq.com/openai/v1/models", headers={
            "Authorization": f"Bearer {os.environ.get('GROQ_API_KEY', '')}", "User-Agent": "jarvis-free-task/1.0"})
        with urllib.request.urlopen(r, timeout=10) as f:
            live = {m["id"] for m in json.loads(f.read()).get("data", [])}
        _GROQ_LIVE[:] = [m for m in GROQ_PREFS if m in live][:2]
        if not _GROQ_LIVE:
            raise RuntimeError(f"none of FREE_TASK_GROQ_MODELS is live on Groq: {', '.join(GROQ_PREFS)}"[:150])
    return _GROQ_LIVE


def _gemini(messages: list, timeout: int, json_mode: bool = True, max_tokens: int = 8192,
            temperature: float = 0.1, model: str = "") -> tuple[str, bool, int]:
    """Returns (text, cut_off, tokens_used)."""
    key = os.environ.get("GEMINI_API_KEY", "")
    if not key:
        raise RuntimeError("GEMINI_API_KEY not set")
    sys_txt = "\n".join(m["content"] for m in messages if m["role"] == "system")
    contents = [{"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
                for m in messages if m["role"] != "system"]
    cfg = {"temperature": temperature, "maxOutputTokens": max_tokens}
    if json_mode:
        cfg["responseMimeType"] = "application/json"
    r = _post(f"https://generativelanguage.googleapis.com/v1beta/models/{model or GEMINI_MODEL}:generateContent",
              {"systemInstruction": {"parts": [{"text": sys_txt}]}, "contents": contents, "generationConfig": cfg},
              {"x-goog-api-key": key}, timeout)
    cand = r["candidates"][0]
    text = "".join(p.get("text", "") for p in cand.get("content", {}).get("parts", []) if not p.get("thought"))
    return text, cand.get("finishReason") == "MAX_TOKENS", int(r.get("usageMetadata", {}).get("totalTokenCount", 0))


def _gemini2(messages: list, timeout: int, json_mode: bool = True, max_tokens: int = 8192,
             temperature: float = 0.1) -> tuple[str, bool, int]:
    return _gemini(messages, timeout, json_mode, max_tokens, temperature, GEMINI2_MODEL)


OLLAMA_MODEL = os.environ.get("FREE_TASK_OLLAMA_MODEL", "qwen2.5:1.5b")
OLLAMA_RESERVE = 60  # seconds; measured ~8 s for a short plan on this 2-core VM


def _ollama(messages: list, timeout: int, json_mode: bool = True, max_tokens: int = 4096,
            temperature: float = 0.2, model: str = None):
    """Local last-resort model on the VM: never rate-limited, slower."""
    body = {"model": model or OLLAMA_MODEL, "messages": messages, "stream": False,
            "options": {"temperature": temperature, "num_predict": min(max_tokens, 4096)}}
    if json_mode:
        body["format"] = "json"
    r = _post("http://127.0.0.1:11434/api/chat", body, {}, timeout)
    return (r.get("message", {}).get("content", ""), r.get("done_reason") == "length",
            int(r.get("prompt_eval_count", 0)) + int(r.get("eval_count", 0)))


def _openrouter(messages: list, timeout: int, json_mode: bool = True, max_tokens: int = 8192,
                temperature: float = 0.2, model: str = None):
    """OpenRouter free model (OpenAI-compatible)."""
    key = os.environ.get("OPENROUTER_API_KEY", "")
    if not key:
        raise RuntimeError("OPENROUTER_API_KEY not set")
    body = {"model": model or os.environ.get("OPENROUTER_MODEL", ""), "messages": messages,
            "temperature": temperature, "max_tokens": min(max_tokens, 16384)}
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    r = _post("https://openrouter.ai/api/v1/chat/completions", body, {"Authorization": f"Bearer {key}"}, timeout)
    c = r["choices"][0]
    return c["message"].get("content") or "", c.get("finish_reason") == "length", int(r.get("usage", {}).get("total_tokens", 0))


PROVIDERS = {"groq": _groq, "qwen": _qwen, "gemini": _gemini, "gemini2": _gemini2, "openrouter": _openrouter, "ollama": _ollama}


CLAUDE_BIN = "/home/jarvis/.local/bin/claude"


def _claude(messages: list, timeout: int, json_mode: bool = True, max_tokens: int = 16384,
            temperature: float = 0.2, model: str = None):
    """Escalation when every free model failed: Claude Code CLI (the owner's subscription), no tools, prompt only.
    Its steps are saved as a recipe once they work, so the free models never struggle with that goal again."""
    import subprocess
    sys_txt = "\n\n".join(m["content"] for m in messages if m.get("role") == "system")
    convo = "\n\n".join(f"{m['role'].upper()}: {m['content']}" for m in messages if m.get("role") != "system")
    prompt = (sys_txt + "\n\n" + convo + ("\n\nReply with ONLY the JSON object, no prose, no code fences."
                                          if json_mode else ""))
    r = subprocess.run([CLAUDE_BIN, "-p", "--output-format", "json", "--tools", ""], input=prompt,
                       capture_output=True, text=True, timeout=max(30, timeout))
    if r.returncode != 0:
        raise RuntimeError(f"claude cli rc={r.returncode}: {(r.stderr or r.stdout)[:150]}")
    d = json.loads(r.stdout)
    if d.get("is_error"):
        raise RuntimeError(f"claude: {str(d.get('result'))[:150]}")
    u = d.get("usage") or {}
    return d.get("result", ""), False, int(u.get("input_tokens", 0)) + int(u.get("output_tokens", 0))


PROVIDERS["claude"] = _claude
ESCALATE = ["claude"]  # tried only after every free model (incl. local Ollama) has failed


def _total_failure(stage: str, errors: list):
    """Every free model, local Ollama AND Claude failed: abnormal. Log loudly, push a high-priority phone alert,
    and raise an error that says exactly that, so the owner knows to look."""
    detail = "; ".join(errors) or "no provider available"
    msg = f"JARVIS TOTAL FAILURE ({stage}): every model failed, Claude included. Check this. {detail}"
    _log("!!! " + msg)
    try:
        topic = os.environ.get("NTFY_TOPIC", "")
        if topic:
            urllib.request.urlopen(urllib.request.Request(
                f"https://ntfy.sh/{topic}", data=msg[:3000].encode(), method="POST",
                headers={"Title": "Jarvis: everything failed, even Claude", "Priority": "urgent",
                         "Tags": "rotating_light", "Click": f"https://hud.{__import__('local_cfg').DOMAIN}"}), timeout=10).read()
    except Exception as e:
        _log(f"total-failure alert not sent: {e}")
    raise RuntimeError(msg)


def _json(text: str) -> dict:
    """Parse a model's JSON reply, tolerating code fences and prose around it."""
    t = re.sub(r"```(?:json)?", "", text)
    dec = json.JSONDecoder(strict=False)
    i = t.find("{")
    while i >= 0:  # first complete JSON object; text or a second object after it is ignored
        try:
            data, _ = dec.raw_decode(t, i)
            if isinstance(data, dict):
                return data
        except ValueError:
            pass
        i = t.find("{", i + 1)
    raise ValueError("no JSON object in reply")


def _http_err(e: urllib.error.HTTPError) -> tuple[float, str]:
    """(retry_after_seconds, short message) from a provider's error reply."""
    try:
        ra = float(e.headers.get("Retry-After") or 5)
    except (TypeError, ValueError):
        ra = 5.0
    try:
        raw = e.read()
        msg = json.loads(raw).get("error", {}).get("message", "") or raw.decode(errors="ignore")
    except Exception:
        msg = ""
    return ra, f"HTTP {e.code} {msg.strip()[:110]}"


def _new_job() -> dict:
    return {"files": {}, "tokens": {}, "providers": {}, "partial": {}, "info": {}}


COLLEGE = Path("/home/jarvis/work/data/college.jsonl")  # every decision: who made it (local/model), input, output


def college(cap: str, by: str, inp: str = "", out: str = "", **extra) -> None:
    """Training log for later local models: one JSON line per decision. Trimmed to its newer half past 2 MB."""
    try:
        COLLEGE.parent.mkdir(parents=True, exist_ok=True)
        with COLLEGE.open("a") as f:
            f.write(json.dumps({"t": round(time.time()), "cap": cap, "by": by, "in": str(inp)[:400],
                                "out": str(out)[:400], **extra}) + "\n")
        if COLLEGE.stat().st_size > 2_000_000:
            L = COLLEGE.read_text().splitlines()
            COLLEGE.write_text("\n".join(L[len(L) // 2:]) + "\n")
    except Exception:
        pass


def wilson_low(k: int, n: int, z: float = 1.96) -> float:
    """95% lower bound on a success rate from k of n: a few lucky agreements can't fake readiness."""
    if not n:
        return 0.0
    a = k / n
    return (a + z * z / (2 * n) - z * ((a * (1 - a) + z * z / (4 * n)) / n) ** 0.5) / (1 + z * z / n)


HEALTH: dict = {}  # provider -> latency EMA m, variance v, last 10 outcomes r, last failure time tf


def _health(name: str, ok: bool, secs: float = 0.0) -> None:
    """Same moving-average math as alerts.py: m += a*d, v = (1-a)(v + a*d^2), a = 0.1."""
    h = HEALTH.setdefault(name, {"m": None, "v": 0.0, "r": [], "tf": 0.0})
    h["r"] = (h["r"] + [ok])[-10:]
    if not ok:
        h["tf"] = time.time()
    elif h["m"] is None:
        h["m"] = secs
    else:
        d = secs - h["m"]
        h["m"] += 0.1 * d
        h["v"] = 0.9 * (h["v"] + 0.1 * d * d)


def _sick(name: str) -> bool:
    """Over half of the last 3-10 calls failed, the latest within 10 min: try it last, not first."""
    h = HEALTH.get(name)
    return bool(h) and len(h["r"]) >= 3 and h["r"].count(False) / len(h["r"]) > 0.5 and time.time() - h["tf"] < 600


def _order(names) -> list:
    """Healthy providers first, keeping the given preference order; sick ones go last (never dropped)."""
    return sorted(names, key=_sick)


def _step_timeout(name: str, given: int) -> int:
    """Short action replies: a hung provider is cut at m + 4 sigma (floor 10s) instead of the full budget."""
    h = HEALTH.get(name)
    if not h or h["m"] is None or len(h["r"]) < 5:
        return given
    return int(max(10, min(given, h["m"] + 4 * h["v"] ** 0.5 + 1)))


class Progress:
    """Loop guard. Fingerprint each step as hash(front window, step, result with digits blanked).
    Stop when one fingerprint occurs 3 times, or 2 model rounds in a row bring nothing new."""

    def __init__(self):
        self.seen, self.stale, self.fresh = {}, 0, False

    def step(self, where: str, step: dict, out: str):
        body = {k: v for k, v in step.items() if k not in ("why", "reason", "note")}
        fp = hashlib.sha1(json.dumps([where, body, re.sub(r"\d+", "#", out or "")[:400]],
                                     sort_keys=True, default=str).encode()).hexdigest()[:12]
        self.seen[fp] = self.seen.get(fp, 0) + 1
        self.fresh |= self.seen[fp] == 1
        if self.seen[fp] >= 3:
            return f"going in circles: the same step gave the same result 3 times ({step.get('type')})"
        return None

    def round(self):
        self.stale = 0 if self.fresh else self.stale + 1
        self.fresh = False
        return "going in circles: 2 rounds in a row with nothing new" if self.stale >= 2 else None


def _call(order: list, messages: list, deadline: float, job: dict, stage: str,
          temperature: float = 0.2, cap: int = 600, escalate: bool = True, mayday: bool = True) -> dict:
    """Long JSON reply from the first provider that works, rotating on errors and skipping providers near
    their daily token cap. A 429 waits Retry-After (if <= 20s) and retries that provider once. Cut-off replies
    are continued and stitched (up to 3 times). Tokens and the provider used are recorded in job."""
    errors = []
    for name in _order([n for n in order if n not in ESCALATE]) + (ESCALATE if escalate else []):
        if _near_limit(name):
            errors.append(f"{name}: near daily token limit")
            continue
        fn, msgs, out, retried = PROVIDERS[name], list(messages), "", False
        # local Ollama always gets a last turn: a slow cloud model must not use up the whole window
        dl = max(deadline, time.time() + OLLAMA_RESERVE) if name == "ollama" else deadline
        try:
            for _ in range(5):
                left = dl - time.time()
                if left < 15:
                    raise TimeoutError("out of time")
                try:
                    # JSON mode only on a fresh reply: a continuation is a fragment, not an object
                    t1 = time.time()
                    text, cut, tok = fn(msgs, int(min(left, cap)), not out, MAX_OUT[name], temperature)
                    _log(f"  {stage} {name} {time.time() - t1:.1f}s")
                except urllib.error.HTTPError as e:
                    _count(name, limited=e.code == 429)
                    ra, msg = _http_err(e)
                    if e.code == 429 and not retried and ra <= 20 and deadline - time.time() > ra + 30:
                        retried = True
                        time.sleep(ra)
                        continue
                    raise RuntimeError(msg) from None
                _count(name, tokens=tok)
                _health(name, True, time.time() - t1)
                job["tokens"][name] = job["tokens"].get(name, 0) + tok
                out += text
                if not cut:
                    job["providers"][stage] = name
                    college(stage, "model", messages[-1].get("content", ""), out, provider=name)
                    return _json(out)
                msgs = list(messages) + [{"role": "assistant", "content": out}, {"role": "user", "content":
                        "Your reply was cut off. Continue EXACTLY where it stopped: no repetition, no preamble, "
                        "no code fences."}]
            raise RuntimeError("reply still cut off after 3 continuations")
        except Exception as e:
            if "out of time" not in str(e):  # our deadline, not the provider's fault
                _health(name, False)
            if out:
                job["partial"][f"{stage}_{name}"] = out
            errors.append(f"{name}: {type(e).__name__}: {str(e)[:130]}")
    if not escalate or not mayday:  # helper calls (screen check, post-mortem): no Mayday alert
        raise RuntimeError("; ".join(errors) or "no provider available")
    _total_failure(stage, errors)


def _ask(messages: list, job: dict, timeout: int) -> list:
    """Action mode: next steps from the first provider that works. Returns a list of step dicts."""
    errors = []
    names = ESCALATE if job.get("force_claude") else _order([n for n in PROVIDERS if n not in ESCALATE]) + ESCALATE
    for name in names:
        if job.get(name + "_off") or _near_limit(name):
            continue
        try:
            try:
                t1 = time.time()
                text, _, tok = PROVIDERS[name](messages, _step_timeout(name, timeout))
                _health(name, True, time.time() - t1)
            except urllib.error.HTTPError as e:
                _count(name, limited=e.code == 429)
                if e.code == 429:
                    job[name + "_off"] = True  # rate limited: skip it for the rest of this job
                raise RuntimeError(_http_err(e)[1]) from None
            _count(name, tokens=tok)
            job["tokens"][name] = job["tokens"].get(name, 0) + tok
            data = _json(text)
            steps = data.get("steps")
            if not isinstance(steps, list) or not steps:
                raise ValueError("no steps in reply")
            messages.append({"role": "assistant", "content": json.dumps({"steps": steps})})
            job["model"] = job["providers"]["action"] = name
            college("action", "model", messages[-2].get("content", ""), json.dumps(steps), provider=name)
            return steps
        except Exception as e:
            _health(name, False)
            errors.append(f"{name}: {type(e).__name__}: {str(e)[:120]}")
    _total_failure("action", errors)


def _clean(s: str) -> str:
    s = re.sub(r"<[^>]+>|_x000D__x000A_|#< CLIXML", " ", s or "")
    return s.strip()


def _trim(s: str, n: int = FEED_CHARS) -> str:
    s = s.strip()
    return s if len(s) <= n else f"...[{len(s) - n} chars cut]...\n" + s[-n:]


def _safe_path(p, home: str) -> str | None:
    """Model-chosen paths must be absolute Windows paths inside the user's profile."""
    p = str(p or "").strip().replace("/", "\\")
    if not home or ".." in p or not re.match(r"^[A-Za-z]:\\", p):
        return None
    return p if p.lower().startswith(home.rstrip("\\").lower() + "\\") else None


def _files(data: dict, home: str) -> dict:
    """{path: content} from a model reply, keeping only safe paths."""
    out = {}
    for f in data.get("files") or []:
        if isinstance(f, dict) and isinstance(f.get("content"), str):
            p = _safe_path(f.get("path"), home)
            if p:
                out[p] = f["content"]
    return out


def _tok(job: dict) -> int:
    return sum(job["tokens"].values())


def _save_job(jid: str, goal: str, spec: str, job: dict, result: dict) -> Path:
    """Save spec, files (also partial ones and cut-off raw replies) and result.json."""
    d = JOBS / jid
    try:
        (d / "files").mkdir(parents=True, exist_ok=True)
        (d / "spec.md").write_text(f"# Goal\n{goal}\n\n{spec}\n")
        for i, (p, c) in enumerate(job["files"].items()):
            (d / "files" / f"{i}_{p.split(chr(92))[-1]}").write_text(c)
        for k, raw in job["partial"].items():
            (d / f"partial_{k}.txt").write_text(raw)
        (d / "result.json").write_text(json.dumps(
            {"goal": goal, **result, "providers": job["providers"], "tokens": job["tokens"], **job["info"]}, indent=1))
    except OSError as e:
        _log(f"[{jid}] could not save job: {e}")
    return d


PC_RECIPES = Path("/home/jarvis/work/data/pc_recipes.json")


_FILLER = {"please", "jarvis", "can", "you", "could", "for", "me", "hey", "the", "a", "now", "up"}


def _rkey(goal: str) -> str:
    words = re.sub(r"[^a-z0-9 ]", "", goal.lower()).split()
    return " ".join(w for w in words if w not in _FILLER)


def _recipe_key(goal: str):
    """The saved recipe name this goal would replay (same match as _recipe_get), else None."""
    try:
        f = recipematch.find(_rkey(goal), json.loads(PC_RECIPES.read_text()), raw=goal)
        return f[0] if f else None
    except Exception:
        return None


_BRAIN: dict = {}  # cached router (rebuilt when recipes/examples change) and mode model


def _college_rows(n: int = 600) -> list:
    try:
        return [json.loads(x) for x in COLLEGE.read_text().splitlines()[-n:] if x.strip()]
    except Exception:
        return []


def _router():
    stamp = tuple(f.stat().st_mtime if f.exists() else 0 for f in (PC_RECIPES, brain.EXAMPLES))
    if _BRAIN.get("rstamp") != stamp:
        try:
            rec = list(json.loads(PC_RECIPES.read_text()))
        except Exception:
            rec = []
        _BRAIN["router"], _BRAIN["rstamp"] = brain.Router(brain.examples(rec)), stamp
    return _BRAIN["router"]


def _mode_model():
    if "mode" not in _BRAIN:
        try:
            lab = brain.labels_from_log(LOG.read_text(errors="replace").splitlines())
        except Exception:
            lab = []
        _BRAIN["mode"] = brain.Mode(lab)
    return _BRAIN["mode"]


def _route_check(goal: str, pred: str, cos: float = None) -> None:
    """Router claimed a goal the regex/recipes did not: one tiny free-model yes/no labels it (precision sample);
    a yes also becomes a new router example (online k-NN)."""
    try:
        d = _call(["groq", "qwen", "gemini"], [{"role": "user", "content":
                  f'A voice assistant got the command: "{goal[:300]}"\nDoes it mean exactly this: '
                  f'"{brain.describe(pred)}"? Reply only JSON {{"yes": true}} or {{"yes": false}}'}],
                  time.time() + 40, _new_job(), "route_check", temperature=0.0, cap=20)
        yes = d.get("yes") is True
        college("route", "shadow", goal, pred, actual="checked", agree=yes, cos=cos)
        if yes:
            brain.learn_example(pred, goal)
    except Exception as e:
        _log(f"[route] check failed: {e}"[:200])


def _route(goal: str, yt):
    """Shadow-runs the TF-IDF router next to the regex/recipes and logs agreement. Once the 95% Wilson lower bound
    of its precision clears brain.READY it also handles YouTube commands the regex missed (no model call)."""
    try:
        rows = _college_rows()
        pred, cos, gap = _router().route(goal, brain.tau_from(rows))
        rk = None if yt else _recipe_key(goal)
        actual = f"yt:{yt[0]}" if yt else (f"recipe:{rk}" if rk else "ai")
        agree = None if pred == "ai" or actual == "ai" else pred == actual  # precision: only when it claims something
        college("route", "shadow", goal, pred, actual=actual, cos=cos, gap=gap, agree=agree)
        if pred != "ai" and actual == "ai":
            if brain.shadow_ready(rows, "route")[0] and pred.startswith("yt:"):
                _log(f"[route] local router took {goal[:80]!r} -> {pred} (cos {cos})")
                return pred[3:], ""
            threading.Thread(target=_route_check, args=(goal, pred, cos), daemon=True).start()
    except Exception as e:
        _log(f"[route] error: {e}"[:200])
    return None


def _recipes() -> dict:
    try:
        return json.loads(PC_RECIPES.read_text())
    except Exception:
        return {}


def _recipe_get(key: str, raw: str = "", fill_ins=None):
    """-> (matched key, steps, how) via recipematch (exact / paraphrase / fill-in, abstains when unsure), else None."""
    try:
        return recipematch.find(key, _recipes(), raw=raw, fill_ins=fill_ins)
    except Exception:
        return None


LAST_JOB = Path("/home/jarvis/work/data/last_job.json")
APPROVALS = Path("/home/jarvis/work/data/approved_jobs.jsonl")
_FB_YES = re.compile(r"^(?:yes |yeah |yep )?(?:that|it|this) (?:worked|works)(?: (?:great|perfectly|fine|thanks?|thank you))?$"
                     r"|^(?:good|nice|great|perfect|awesome) (?:job|work)\b|^(?:perfect|nailed it)$"
                     r"|^thanks?(?: you)?,? (?:that|it) worked")
_FB_NO = re.compile(r"^(?:no,? )?(?:that|it|this) (?:didn'?t|did not|doesn'?t|does not) work"
                    r"|^you didn'?t (?:do it|do that|work)|^(?:no,? )?(?:that'?s|that is) wrong$|^(?:it|that) failed$")


def feedback_intent(goal: str):
    """True = the user says the last job worked, False = it didn't, None = not feedback."""
    g = _clean_goal(goal)
    return True if _FB_YES.search(g) else False if _FB_NO.search(g) else None


def _feedback(ok: bool) -> str:
    """Grade the last job: its recipe gets a double-weight outcome, approved runs are kept as memory."""
    try:
        last = json.loads(LAST_JOB.read_text())
    except (OSError, ValueError):
        return "noted, but I have no recent job to grade"
    if time.time() - last.get("t", 0) > 3600:
        return "noted, but the last job was over an hour ago, so I didn't grade it"
    goal = last["goal"]
    rec = _recipes()
    key = _rkey(goal) if _rkey(goal) in rec else _recipe_key(goal)
    if key:
        recipematch.approve(recipematch.load_stats(), key, ok)
    with APPROVALS.open("a") as f:
        f.write(json.dumps({"t": round(time.time()), "goal": goal, "recipe": key, "ok": ok}) + "\n")
    college("feedback", "user", goal, "worked" if ok else "failed", ok=ok, recipe=key or "")
    _log(f"[feedback] {'WORKED' if ok else 'FAILED'} {goal[:80]!r} recipe={key!r}")
    what = f"'{_clean_goal(goal)[:60]}'"
    if ok:
        return f"got it, {what} marked as worked" + (" and its saved steps now count double" if key else "")
    return f"got it, {what} marked as failed" + (" and its saved steps will be re-planned" if key else "")


def _recipe_put(key: str, steps: list) -> None:
    try:
        d = json.loads(PC_RECIPES.read_text())
    except Exception:
        d = {}
    d[key] = steps
    PC_RECIPES.parent.mkdir(parents=True, exist_ok=True)
    PC_RECIPES.write_text(json.dumps(d, indent=1))
    recipematch.forget(recipematch.load_stats(), key)


LEARNED = Path("/home/jarvis/work/data/learned_rules.md")


# hotkeys that rearrange the whole desktop: kept in a recipe only when the goal asks for that
_DESKTOP_KEYS = re.compile(r"^(win\+(d|m|tab|up|down|left|right|shift\+m|home)|alt\+tab|alt\+f4)$")
_DESKTOP_WORDS = {"desktop", "minimize", "minimise", "maximize", "maximise", "switch", "snap", "close", "windows"}


def _recipe_steps(steps: list, goal: str = "") -> list:
    """Steps to save as a recipe. A click keeps no coordinates: on replay it clicks wherever the locate before it
    finds the control then, so a moved window or button still works (locate is token-free and never guesses).
    Steps the goal did not ask for are left out, so a replay can't repeat a detour (e.g. Win+D before a locate)."""
    words = set(re.findall(r"[a-z]+", goal.lower()))
    no = set(re.findall(r"\bno (click|key|typing|type)", goal.lower()))
    out = []
    for st in steps:
        k = st.get("type")
        if k == "key" and _DESKTOP_KEYS.match(str(st.get("keys", "")).lower().replace(" ", "")) and not words & _DESKTOP_WORDS:
            continue
        if k == "title" or (k == "click" and "click" in no) or (k == "key" and "key" in no) or (k == "type" and no & {"typing", "type"}):
            continue
        out.append({"type": "click", "at": "located", "clicks": int(st.get("clicks", 1))} if k == "click" else st)
    return out


def _recipe_drop(key: str) -> None:
    try:
        d = json.loads(PC_RECIPES.read_text())
        if d.pop(key, None) is not None:
            PC_RECIPES.write_text(json.dumps(d, indent=1))
    except Exception:
        pass


PROFILE = Path("/home/jarvis/work/data/owner_profile.md")
FORM_WORDS = re.compile(r"\b(form|fill|apply|application|sign ?up|register|checkout|my (name|address|phone|email|details|info))", re.I)


def _profile(goal: str) -> str:
    """The owner's form-filling profile, only for jobs that fill something in (keeps it out of every other prompt)."""
    if not FORM_WORDS.search(goal):
        return ""
    try:
        return "\n\nTHE OWNER'S DETAILS for filling forms (use exactly; anything missing is left for the owner):\n" + PROFILE.read_text()[:8000]
    except OSError:
        return ""


def _learned() -> str:
    try:
        t = LEARNED.read_text().strip()
        return "\n\nLessons from past failed jobs (follow them):\n" + t if t else ""
    except Exception:
        return ""


def _diagnose(goal: str, summary: str, msgs: list) -> dict:
    """Post-mortem of a failed PC job from its real step log: where it failed, why, and a rule so it never
    happens again. Free models first, Claude if they can't (never a Mayday). The rule is saved right away."""
    trace = []
    for m in (msgs or [])[2:]:
        trace.append(f"{m.get('role')}: {str(m.get('content'))[:700]}")
    trace = "\n".join(trace)[-6000:]
    try:
        d = _call(["groq", "gemini", "gemini2", "openrouter", "qwen", "ollama"], [
            {"role": "system", "content": "You debug a failed Windows PC automation job from its step log. Reply ONLY JSON "
             '{"where": "<the step that went wrong>", "cause": "<why, one line>", '
             '"fix": "<exactly what to do differently on the retry, one or two lines>", '
             '"rule": "<one short GENERAL tip so this kind of failure never happens again>"}'},
            {"role": "user", "content": f"Goal: {goal[:400]}\nFinal result: {summary[:300]}\nStep log:\n{trace or '(none)'}"}],
            time.time() + 120, _new_job(), "diagnose", cap=90, mayday=False)
    except Exception as e:
        return {"where": "?", "cause": f"diagnosis failed: {str(e)[:120]}", "fix": "", "rule": ""}
    r = str(d.get("rule", "")).strip().replace("\n", " ")[:200]
    if r:
        try:
            old = LEARNED.read_text().splitlines() if LEARNED.exists() else []
            if not any(r.lower()[:60] in o.lower() for o in old):
                LEARNED.write_text("\n".join((old + ["- " + r])[-30:]) + "\n")
        except Exception:
            pass
    return {k: str(d.get(k, ""))[:300] for k in ("where", "cause", "fix", "rule")}


def _learn(goal: str, summary: str) -> None:
    """After a failed job, a free model writes one short general lesson (max 30 kept, no duplicates)."""
    try:
        d = _call(["groq", "gemini", "gemini2", "openrouter"], [{"role": "user", "content":
            "A Windows PC automation job failed.\nGoal: " + goal[:300] + "\nResult: " + summary[:300] +
            '\nReply only JSON {"rule": "<one short general tip that would avoid this next time, or empty if none>"}'}],
            time.time() + 60, _new_job(), "learn")
        r = str(d.get("rule", "")).strip().replace("\n", " ")[:200]
        if not r:
            return
        old = LEARNED.read_text().splitlines() if LEARNED.exists() else []
        if any(r.lower()[:60] in o.lower() for o in old):
            return
        LEARNED.write_text("\n".join((old + ["- " + r])[-30:]) + "\n")
    except Exception:
        pass


def register(mcp, pc, kill: Path, use_pc=lambda name: None):
    """pc(path, payload, timeout) -> dict is server._pc (the pc_run_powershell path, kill switch included)."""

    def run_ps(command: str, timeout: int) -> tuple[bool, str]:
        r = pc("/run", {"command": command, "timeout": timeout}, timeout=timeout + 15)
        if "error" in r:
            return False, f"error: {r['error']}"
        out = _clean(r.get("stdout", ""))
        err = _clean(r.get("stderr", ""))
        code = r.get("exit_code")
        text = f"exit {code}\n{out}" + (f"\nSTDERR: {err}" if err else "")
        return code in (0, None), text

    def pyui(code: str, timeout: int = 20) -> tuple[bool, str]:
        """Run pyautogui code on the PC. The agent lives in the user's interactive session, so this is the real desktop."""
        b = base64.b64encode((UI_PY + code).encode()).decode()
        # fastest: the agent hands the code straight to the worker (no powershell.exe start at all)
        r = pc("/py", {"code": b, "timeout": timeout}, timeout=timeout + 10)
        if "error" not in r:
            return r.get("exit_code") in (0, None), f"exit {r.get('exit_code')}\n{_clean(r.get('stdout', ''))}"
        if not re.search(r"noworker|unknown endpoint|HTTP 500", str(r["error"])):
            return False, f"error: {r['error']}"  # timeout/unreachable: never re-run a step that may have happened
        # next: the resident pyworker.py (modules already loaded) answers in ~2 ms instead of a 2.4 s `py -c` start
        ok, out = run_ps("$d=\"$env:USERPROFILE\\jarvis\"; $k=Get-Content \"$d\\pyworker.key\" -EA SilentlyContinue; "
                         "try { $r=Invoke-WebRequest -UseBasicParsing -Uri http://127.0.0.1:8769/ -Method POST "
                         f"-Headers @{{'X-Key'=\"$k\"}} -Body '{b}' -TimeoutSec {timeout}; [Console]::Out.Write($r.Content); "
                         "exit [int]([string]$r.Headers['X-Exit']) } catch { "
                         "if (-not (Get-NetTCPConnection -LocalPort 8769 -State Listen -EA SilentlyContinue)) { "
                         "Remove-Item \"$d\\pyworker.key\" -EA SilentlyContinue; "
                         "Start-Process py -ArgumentList \"`\"$d\\pyworker.py`\"\" -WindowStyle Hidden; 'NOWORKER'; exit 99 }; "
                         "'error: UI step timed out in the worker: ' + $_.Exception.Message; exit 1 }",
                         timeout + 5)
        if "NOWORKER" not in out:
            return ok, out
        return run_ps(f"py -c \"import base64;exec(base64.b64decode('{b}'))\" 2>&1", timeout)  # worker starting: old path once

    def winctl(*args: str, timeout: int = 25) -> tuple[bool, str]:
        """focus/type via %USERPROFILE%\\jarvis\\winctl.py in the user's session; it self-heals by relaunching the app."""
        b = [a if a == "enter" else base64.b64encode(a.encode()).decode() for a in args[1:]]
        ok, out = run_ps(f'py "$env:USERPROFILE\\jarvis\\winctl.py" {args[0]} {" ".join(b)} 2>&1', timeout)
        line = out.strip().splitlines()[-1] if out.strip() else out
        return ok and line.startswith("ok"), line

    def ps_heal(cmd: str, timeout: int) -> tuple[bool, str]:
        """Run PowerShell; if `python` is missing on the PC (only `py` works), retry once with py."""
        ok, out = run_ps(cmd, timeout)
        if not ok and re.search(r"\bpython3?\b", cmd) and re.search(r"Python was not found|python3?\S* is not recognized", out, re.I):
            ok, out = run_ps(re.sub(r"\bpython3?\b", "py", cmd), timeout)
            out = "(python not found, retried with py) " + out
        return ok, out

    def front() -> str:
        ok, out = pyui("import pygetwindow as w;print('FRONT:'+str(w.getActiveWindowTitle()))", 15)
        m = re.search(r"FRONT:(.*)", out)
        return m.group(1).strip() if m else "unknown"

    def where() -> str:
        """Front window title plus, for Chrome/Edge, the page URL."""
        ok, out = pyui(WHERE_PY + "print('FRONT:'+_where())", 20)
        m = re.search(r"FRONT:(.*)", out)
        return m.group(1).strip() if m else "unknown"

    def ui(step: dict) -> tuple[bool, str]:
        k = step.get("type")
        # keys/typing go to whatever is in front: refuse if it is not the window+page the model last saw
        if k == "key" or (k == "type" and not step.get("app")):
            prev = LAST.get("w") or ""
            if k == "key":
                keys = [x.strip().lower() for x in str(step.get("keys", "")).split("+") if x.strip()]
                act = f"g.hotkey(*{keys!r});print('pressed')"
            else:
                act = f"g.write({str(step.get('text', ''))!r},interval=0.01);print('typed')"
            ok, out = pyui(WHERE_PY + f"_b=_where()\nif {prev!r} and _b!={prev!r}:\n print('CHANGED:'+_b)\n"
                           f"else:\n {act}\n time.sleep(0.15)\n print('FRONT:'+_where())\n", 60)
            m = re.search(r"CHANGED:(.*)", out)
            if m:
                LAST["w"] = m.group(1).strip()
                return False, f"refused: front window changed since your last step (was {prev!r}); nothing typed\nfront window: {LAST['w']}"
            m = re.search(r"FRONT:(.*)", out)
            LAST["w"] = m.group(1).strip() if m else where()
            return ok, re.sub(r"\n?FRONT:.*", "", out).strip() + f"\nfront window: {LAST['w']}"
        ok, out = _ui(step)
        if k in ("url", "focus", "type", "wait", "click", "locate"):
            m = re.search(r"FRONT:(.*)", out)  # url/click/locate report it from their own Python run
            LAST["w"] = m.group(1).strip() if m else where()
            out = re.sub(r"\n?FRONT:.*", "", out).strip()
            if "front window:" not in out:
                out = f"{out}\nfront window: {LAST['w']}"
        return ok, out

    def _ui(step: dict) -> tuple[bool, str]:
        k = step.get("type")
        if k == "url":
            url = str(step.get("url", ""))
            if not url.lower().startswith(("http://", "https://")):
                return False, "url must start with http(s)://"
            return pyui(WHERE_PY + OPEN_URL.replace("URL", repr(url)) + "\nprint('FRONT:'+_where())", 25)
        if k == "wait":
            time.sleep(max(0.0, min(10.0, float(step.get("seconds", 2)))))
            return True, "waited"
        if k == "title":
            return pyui("import pygetwindow as w;print(w.getActiveWindowTitle())")
        if k == "click":
            x, y, n = float(step.get("x", 500)), float(step.get("y", 500)), int(step.get("clicks", 1))
            seen = dict(SEEN)
            SEEN.clear()  # one locate = one click
            if not seen:
                return False, "refused: blind click. Run a locate for the thing first, then click its x,y."
            if step.get("at") == "located":  # recipe replay: click where locate just found it
                x, y = float(seen["x"]), float(seen["y"])
            if abs(x - seen["x"]) > 15 or abs(y - seen["y"]) > 15:
                return False, (f"refused: click x={x:.0f} y={y:.0f} is not where locate found "
                               f"'{seen['what']}' (x={seen['x']} y={seen['y']}). Locate again.")
            code = (FP + f"import pygetwindow as w,time\nt=str(w.getActiveWindowTitle())\n"
                    f"x,y=int({x}/1000*W),int({y}/1000*H)\n"
                    f"if t!={seen['title']!r}: print('REFUSED: front window is now '+repr(t)+', locate was on '+{seen['title']!r})\n"
                    f"else:\n d=diff(fp(x,y),{seen['fp']!r})\n"
                    f" if d>{FP_TOL}: print('REFUSED: the screen at that spot changed since locate (diff %d), locate again'%d)\n"
                    f" else:\n  g.click(x,y,clicks={max(1, min(3, n))});time.sleep(1.2)\n"
                    f"  print('clicked '+{seen['what'][:60]!r}+chr(10)+'front window: '+str(w.getActiveWindowTitle()))\n")
            ok, out = pyui(WHERE_PY + code + "print('FRONT:'+_where())\n", 25)
            if "REFUSED" in out or "clicked" not in out:
                return False, out.replace("REFUSED", "refused")
            return ok, out
        if k == "focus":
            return winctl("focus", str(step.get("app", "")))
        if k == "type" and step.get("app"):
            return winctl("type", str(step["app"]), str(step.get("text", "")), *(["enter"] if step.get("enter") else []))
        if k == "type":
            return pyui(f"g.write({str(step.get('text', ''))!r},interval=0.01);print('typed')", 60)
        if k == "key":
            keys = [x.strip().lower() for x in str(step.get("keys", "")).split("+") if x.strip()]
            return pyui(f"g.hotkey(*{keys!r});print('pressed')")
        # locate: named control or on-screen text -> 0-1000 coords, then remember window + what the spot looks like
        SEEN.clear()
        what = str(step.get("what", ""))
        # Token-free: (1) match the description to named controls (UI Automation) locally, (2) else find its words
        # as text with Windows OCR, (3) else report not found. Never guesses: a wrong click costs more than a miss.
        # Measured (perf/eval_locate.py, 71 labeled cases): 68 right, 3 not-found, 0 wrong; ~2 ms, 0 tokens.
        t0, res = time.time(), ""
        ok, out = pyui(UIA_LIST_PY, 20)
        m = re.search(r"TITLE:(.*)", out)
        before = m.group(1).strip() if m else front()
        m = re.search(r"UIA:(.*)", out)
        els = json.loads(m.group(1)) if m else []
        try:
            i, top, lead = uimatch.match(what, els)
        except Exception as e:  # a matcher bug must fail this step, not hang the job thread
            _log(f"[locate] matcher error: {e!r}")
            i, top, lead = -1, 0.0, 0.0
        if i >= 0:
            res = f"x={els[i][1]} y={els[i][2]}"
            _log(f"[locate] {what[:50]!r} -> {els[i][0]!r} {res} (score {top}, lead {lead}, {len(els)} controls, {time.time() - t0:.1f}s)")
        else:
            words = [w for w in uimatch._words(re.sub(r"[(].*?[)]", " ", what)) if w not in uimatch.FILLER | uimatch.WEAK]
            sc = re.search(r"SCREEN:(\d+),(\d+)", out)
            # shortcut: OCR takes the first line holding these words; a repeated word could pick the wrong copy
            if words and sc and any(len(w) >= 3 for w in words):
                o = ocr("find", " ".join(words[:4]))
                m = re.search(r"at (\d+),(\d+)", o)
                if o.startswith("ok found") and m:
                    res = f"x={round(int(m.group(1)) / int(sc.group(1)) * 1000)} y={round(int(m.group(2)) / int(sc.group(2)) * 1000)}"
            _log(f"[locate] {what[:50]!r} -> {res or 'not found'} (best control score {top}, lead {lead}; OCR {' '.join(words[:4])!r})")
            if not res:
                return False, (f"not found: no control or on-screen text matches {what!r}. Describe it by its visible "
                               f"name or text, or check the right window is in front.\nfront window: {before}")
        m = re.match(r"x=(\d+) y=(\d+)", res)
        if not m:
            return False, f"{res}\nfront window: {before}"
        x, y = int(m.group(1)), int(m.group(2))
        ok, out = pyui(WHERE_PY + FP + "import pygetwindow as w,json\n"
                       f"print('SEEN:'+json.dumps({{'t':str(w.getActiveWindowTitle()),'f':fp(int({x}/1000*W),int({y}/1000*H))}}))\n"
                       "print('FRONT:'+_where())", 20)
        m2 = re.search(r"SEEN:(.*)", out)
        if not m2:
            return False, f"locate could not check the screen: {_trim(out, 150)}"
        d = json.loads(m2.group(1))
        if d["t"] != before and d["t"] and before:  # '' = no window had focus: can't tell, the click re-checks anyway
            return False, f"window changed while locating ({before!r} -> {d['t']!r}); locate again\nfront window: {d['t']}"
        SEEN.update(x=x, y=y, title=d["t"], fp=d["f"], what=what)
        m3 = re.search(r"FRONT:.*", out)
        return True, f"{res}\nfront window: {d['t']}" + (f"\n{m3.group(0)}" if m3 else "")

    def upload(path: str, content: str, jid: str, deadline: float) -> int:
        """Write a file on the PC: base64 chunks into a temp file, then decode with WriteAllBytes.
        File content never appears in a command, only base64 text. Returns the size on disk."""
        data = content.encode("utf-8")
        b64 = base64.b64encode(data).decode()
        tmp = f"$env:TEMP\\jarvis-{jid}.b64"

        def step(cmd: str, what: str) -> str:
            left = deadline - time.time()
            if left < 5:
                raise TimeoutError(f"hit the time limit while writing {path}")
            ok, out = run_ps(cmd, int(min(60, left)))
            if not ok:
                raise RuntimeError(f"{what} failed: {out[-150:]}")
            return out

        for i in range(0, max(len(b64), 1), CHUNK):
            step(f"[IO.File]::{'WriteAllText' if i == 0 else 'AppendAllText'}(\"{tmp}\", '{b64[i:i + CHUNK]}')",
                 "upload chunk")
        q = path.replace("'", "''")
        out = step(f"$t=\"{tmp}\"; $p='{q}'; New-Item -ItemType Directory -Force -Path (Split-Path $p) | Out-Null; "
                   f"[IO.File]::WriteAllBytes($p, [Convert]::FromBase64String([IO.File]::ReadAllText($t))); "
                   f"Remove-Item $t; (Get-Item -LiteralPath $p).Length", f"write of {path}")
        size = out.strip().splitlines()[-1].strip()
        if not size.isdigit() or int(size) != len(data):
            raise RuntimeError(f"write of {path} came out wrong: {out[-150:]}")
        return len(data)

    def download(path: str, deadline: float) -> str:
        """Read a file from the PC as base64 in chunks (no output-size or encoding surprises)."""
        get = "$b=[Convert]::ToBase64String([IO.File]::ReadAllBytes('" + path.replace("'", "''") + "')); "
        b64, i, n = "", 0, None
        while n is None or i < n:
            if deadline - time.time() < 10:
                raise TimeoutError(f"hit the time limit while reading {path}")
            ok, out = run_ps(get + f'"$($b.Length):" + $b.Substring({i}, [Math]::Min({READ_CHUNK}, $b.Length - {i}))', 60)
            body = "".join(x.strip() for x in out.split("\n")[1:]).split(":", 1)
            if not ok or len(body) != 2 or not body[0].isdigit():
                raise RuntimeError(f"read of {path} failed: {out[-150:]}")
            n, b64, i = int(body[0]), b64 + body[1], i + READ_CHUNK
        return base64.b64decode(b64).decode("utf-8")

    def edit(goal: str, plan: dict, home: str, t0: float, jid: str, job: dict) -> tuple[bool, str]:
        """Change existing files with exact find/replace edits, run the goal's check and feed failures back
        (EDIT_ROUNDS times). A backup <file>.jarvis-bak is written first; if the check never passes, the
        original is restored. Never rewrites a whole file from memory."""
        deadline = t0 + BUILD_SECONDS
        paths = [p for p in (_safe_path(x, home) for x in plan.get("edit") or []) if p]
        if not paths:
            return False, "plan listed no existing files inside the user profile"
        check = str(plan.get("check") or "").strip()
        why = _blocked(check, goal) if check else None
        if why:
            return False, f"check command blocked ({why})"
        cwd = (_safe_path(plan.get("cwd"), home) or paths[0].rsplit("\\", 1)[0]).replace("'", "''")
        raw = {p: download(p, deadline) for p in paths}
        crlf = {p: "\r\n" in c for p, c in raw.items()}
        orig = {p: c.replace("\r\n", "\n") for p, c in raw.items()}
        for p, c in raw.items():
            upload(p + ".jarvis-bak", c, jid, deadline)  # the user's copy is safe whatever happens next
        put = lambda p, c: upload(p, c.replace("\n", "\r\n") if crlf[p] else c, jid, deadline)
        name = lambda p: p.rsplit("\\", 1)[-1]
        cur, sent, note, out = dict(orig), dict(orig), "", ""
        for rnd in range(1, EDIT_ROUNDS + 1):
            body = "\n\n".join(f"=== {p} ===\n{c}" for p, c in cur.items())
            data = _call(["gemini", "groq", "qwen", "gemini2", "openrouter"], [
                {"role": "system", "content": _rules(EDIT_SYS, "code") + _learned()},
                {"role": "user", "content": f"Goal: {goal}\n\nSpec:\n{plan.get('spec', '')}\n\nFiles:\n{body}{note}"}],
                deadline - 90, job, "edit", temperature=0.2)
            bad = []
            for e in data.get("edits") or []:
                want = str(e.get("path", "")).replace("/", "\\").lower()
                p = next((k for k in cur if k.lower() == want), paths[0] if len(paths) == 1 else None)
                if not p:
                    bad.append(f"unknown path {e.get('path')!r}")
                    continue
                cur[p], b = _apply(cur[p], [e])
                bad += b
            for p in cur:
                if cur[p] != sent[p]:
                    put(p, cur[p])
                    sent[p] = cur[p]
            _log(f"[{jid}] EDIT round {rnd} via {job['providers'].get('edit')}: "
                 f"{len(data.get('edits') or [])} edit(s), {len(bad)} skipped")
            ok, out = run_ps(f"Set-Location -LiteralPath '{cwd}'; {check}; if (-not $?) {{ exit 1 }}", 120) \
                if check else (True, "no check given")
            if ok and cur != orig:
                job["files"] = {p: c for p, c in cur.items() if c != orig[p]}
                job["info"]["summary"] = str(data.get("summary", ""))[:200]
                return True, (f"edited {', '.join(map(name, job['files']))} in {rnd} round(s) via "
                              f"{job['providers'].get('edit')}, {'check passed' if check else 'no check'}"
                              + (f", {len(bad)} edit(s) skipped" if bad else "") + "; backup *.jarvis-bak")
            note = (f"\n\nRound {rnd} result (the files above are the current text):\n"
                    + "".join(b + "\n" for b in bad[:8]) + ("No change was applied.\n" if cur == orig else "")
                    + (f"Check `{check}` failed:\n{_trim(out, 1500)}" if not ok else ""))
        for p in cur:
            if sent[p] != orig[p]:
                put(p, orig[p])
        return False, f"check still failing after {EDIT_ROUNDS} rounds; original restored ({_trim(out, 120)})"

    def build(goal: str, plan: dict, home: str, t0: float, jid: str, job: dict) -> tuple[bool, str]:
        deadline = t0 + BUILD_SECONDS
        spec, want = str(plan.get("spec", "")), [p for p in plan.get("files", []) if _safe_path(p, home)]
        if not want:
            return False, "plan listed no files inside the user profile"
        ui = bool(plan.get("ui")) or any(p.lower().endswith(UI_EXT) for p in want)
        rules = ("design", "code") if ui else ("code",)
        info = job["info"]
        info["style_ref"] = str(plan.get("style_ref", ""))[:120]
        data = _call(["groq", "qwen", "gemini", "gemini2", "openrouter", "ollama"], [
            {"role": "system", "content": _rules(BUILD_SYS, *rules)},
            {"role": "user", "content": f"Goal: {goal}\n\nSpec:\n{spec}\n\nFiles to create (exact paths):\n"
                                        + "\n".join(want) + f"\nOpen when done: {plan.get('open') or want[0]}"}],
            deadline - 120, job, "build", temperature=0.4)
        files = job["files"] = _files(data, home)
        _log(f"[{jid}] BUILD via {job['providers']['build']}: "
             + ", ".join(f"{p} ({len(c)} chars)" for p, c in files.items()))
        if not files:
            return False, f"{job['providers']['build']} returned no usable files"
        info["summary"], info["review"], short = str(data.get("summary", ""))[:200], "skipped", "skipped"
        order = ["gemini", "groq", "qwen", "gemini2", "openrouter", "ollama"]
        if deadline - time.time() < 150 or all(_near_limit(n) for n in order):
            info["review"] = "skipped (no time or token budget left)"
        else:
            try:
                body = "\n\n".join(f"=== {p} ===\n{c}" for p, c in files.items())
                rev = _call(order, [
                    {"role": "system", "content": _rules(REVIEW_SYS, *rules)},
                    {"role": "user", "content": f"Plan/spec:\n{spec}\n\nFiles:\n{body}"}], deadline - 60, job, "review")
                fixes = {p: c for p, c in _files(rev, home).items() if p.lower() in {k.lower() for k in files}}
                for p, c in fixes.items():
                    files[next(k for k in files if k.lower() == p.lower())] = c
                short = f"fixed {len(fixes)}" if fixes else "ok"
                info["review"] = f"{job['providers']['review']}: {short} - {str(rev.get('notes', ''))[:150]}"
            except Exception as e:
                info["review"] = f"skipped ({str(e)[:150]})"  # never fail the job over the review
            _log(f"[{jid}] REVIEW {info['review']}")
        sizes = {p: upload(p, c, jid, deadline) for p, c in files.items()}
        target = str(data.get("open") or plan.get("open") or next(iter(files)))
        if not target.lower().startswith(("http://", "https://")) and not _safe_path(target, home):
            target = next(iter(files))
        q = target.replace("'", "''")
        opened, _ = run_ps(f"Start-Process chrome -ArgumentList '--profile-directory=Default','{q}'", 30)
        if not opened:
            opened, _ = run_ps(f"Start-Process '{q}'", 30)
        info.update(files=[{"path": p, "size": s} for p, s in sizes.items()], open=target, opened=opened)
        main = next(iter(sizes))
        return True, (f"built {len(sizes)} file(s): {main} ({sizes[main] / 1024:.1f} KB) via "
                      f"{job['providers']['build']}, review {short}, "
                      f"{'opened in Chrome' if opened else 'could not open it'}, {_tok(job) / 1000:.1f}k tokens")

    def action(goal: str, spec: str, recipes: str, t0: float, tid: str, job: dict) -> tuple[bool, str]:
        messages = [{"role": "system", "content": SYSTEM + _learned() + _profile(goal)},
                    {"role": "user", "content": f"Goal: {goal}\nPlan:\n{spec or '(none)'}\nSaved recipes: {recipes or '(none)'}"}]
        steps_run = 0
        job["msgs"] = messages  # the step log, for the post-mortem if this job fails
        SEEN.clear()
        LAST.clear()
        key, done_steps, guard = _rkey(goal), [], Progress()
        outcomes, refused = [], 0  # every action step's ok, for _proof

        def _replay(saved: list, name: str = "") -> bool:
            stats, i = recipematch.load_stats(), 0
            while i < len(saved):
                st = saved[i]
                if kill.exists() or CANCEL.is_set():
                    return False
                nxt = saved[i + 1] if i + 1 < len(saved) else {}
                if name and st.get("type") == "wait" and nxt.get("type") in recipematch.RECOVERABLE:
                    w0, slot = max(0.0, min(10.0, float(st.get("seconds", 2)))), f"{name}#{i}"
                    v = recipematch.pick_wait(stats, slot, w0)  # tuned wait; too short costs one retry
                    time.sleep(v)
                    ok_r, _ = ui(nxt)
                    if not ok_r and v < w0:
                        time.sleep(w0 - v)
                        ok_r, _ = ui(nxt)
                        if ok_r:
                            recipematch.record_wait(stats, slot, v, False)
                    elif ok_r:
                        recipematch.record_wait(stats, slot, v, True)
                    i += 2
                else:
                    ok_r, _ = ps_heal(st.get("command", ""), 60) if st.get("type") == "ps" else ui(st)
                    i += 1
                if not ok_r:
                    return False
            return True

        fresh = "fresh" in goal.lower()
        hit = None if fresh else (_recipe_get(key, goal) or _recipe_get(key, goal, fill_ins=True))
        if hit and any(st.get("type") == "click" and st.get("at") != "located" for st in hit[1]):
            _recipe_drop(hit[0])  # old recipe with fixed-coordinate clicks
            hit = None
        stats, shadow = recipematch.load_stats(), None
        if hit:  # Bayes: replay only when P(right recipe) * P(it works) clears the bar (recipematch.verdict)
            v = recipematch.verdict(hit, _recipes(), stats)
            if v == "retire":
                _recipe_drop(hit[0])
                _log(f"[{tid}] recipe retired (P(works) < {recipematch.RETIRE}): {hit[0][:60]!r}")
                hit = None
            elif v == "shadow":  # not trusted yet: the AI plans, and its steps grade this guess afterwards
                shadow, hit = hit, None
        if hit:
            cached = hit[1]
            how = "" if hit[2] == "exact" else f", {hit[2]} of {hit[0][:60]!r}"
            ok_r = _replay(cached, hit[0])
            if ok_r and any(st.get("type") in UI_KINDS for st in cached) and not recipematch.approved(hit[0]):
                try:
                    title = ui({"type": "title"})[1]
                    screen = str(globals().get("PC", {}).get("ocr", lambda *a, **k: "")("read"))
                except Exception:
                    title, screen = "?", ""
                v, vwhy = _verify(goal, "replayed a saved recipe", title, screen, job)
                _log(f"[{tid}] VERIFY recipe {v}: {vwhy}")
                if v == "no":
                    ok_r = False
                    hit = (hit[0], hit[1], "exact")  # count it against the recipe itself
                    _log(f"[{tid}] recipe {hit[0][:60]!r} marked as failing (screen check)")
            if ok_r or hit[2] == "exact":  # a near match failing says nothing about the saved recipe itself
                recipematch.record(stats, "recipe", hit[0], ok_r)
            if hit[2] != "exact":
                recipematch.record(stats, "how", hit[2], ok_r)
            if ok_r:
                _log(f"[{tid}] recipe replayed ({len(cached)} steps, 0 tokens{how})")
                return True, f"recipe replayed ({len(cached)} steps, 0 tokens{how})"
            _log(f"[{tid}] recipe replay failed{how}, using AI")
        while True:
            left = ACTION_SECONDS - (time.time() - t0)
            if left <= 5:
                return False, f"timed out after {steps_run} steps"
            if kill.exists() or CANCEL.is_set():
                return False, f"stopped (cancel_task or kill switch) after {steps_run} steps"
            t1 = time.time()
            try:
                plan = _ask(messages, job, timeout=int(min(PLAN_CALL, left)))
            except Exception as e:
                return False, f"all free models failed: {e}"[:300]
            _log(f"[{tid}] PLAN via {job.get('model')} {time.time() - t1:.1f}s: {json.dumps(plan)[:600]}")
            results = []
            for step in plan:
                if not isinstance(step, dict):
                    results.append("ignored a malformed step")
                    continue
                kind = step.get("type")
                if kind == "done":
                    ok_d = bool(step.get("ok", True))
                    why = _proof(outcomes) if ok_d else ""
                    if why:  # a success must be backed by this job's own steps
                        refused += 1
                        said = str(step.get("summary", "")).strip()[:120]
                        _log(f"[{tid}] DONE REFUSED #{refused} ({why}): {said!r}")
                        if refused >= 2:
                            return False, f"not done: {why} (the AI claimed: {said})"
                        results.append(f"REFUSED your done: {why}. Run the step that actually achieves the goal and "
                                       "check its output, or send done with ok=false.")
                        break
                    if ok_d and any(st.get("type") in UI_KINDS for st in done_steps):
                        said = str(step.get("summary", "")).strip()[:200]
                        try:
                            title = ui({"type": "title"})[1]
                        except Exception:
                            title = "?"
                        try:
                            screen = str(globals().get("PC", {}).get("ocr", lambda *a, **k: "")("read"))
                        except Exception:
                            screen = ""
                        urls = [st for st in done_steps if st.get("type") in UI_KINDS]
                        if urls and all(st.get("type") == "url" for st in urls) and title and title != "?" \
                                and not re.search(r"^(?:new tab|untitled)|can'?t be reached|not found|error", title, re.I):
                            v, vwhy = "yes", f"page open, window title: {title[:80]} (no model check needed)"
                        else:
                            v, vwhy = _verify(goal, said, title, screen, job)
                        _log(f"[{tid}] VERIFY {v}: {vwhy}")
                        if v == "no":
                            refused += 1
                            if refused >= 2 and not job.get("force_claude"):
                                job["force_claude"], refused = True, 0  # free models got it wrong twice: Claude takes over
                                _log(f"[{tid}] ESCALATE: free models' result failed the screen check twice, Claude takes over")
                            elif refused >= 2:
                                return False, f"not done, checked on screen: {vwhy} (claimed: {said})"
                            results.append(f"REFUSED your done: the screen shows it did NOT work ({vwhy}). "
                                           f"Window: {title}. Fix it, then check again before done.")
                            break
                    if ok_d and done_steps:
                        new = _recipe_steps(done_steps, goal)
                        if shadow:  # would the untrusted guess have done the same? that is its evidence
                            recipematch.record(recipematch.load_stats(), "how", shadow[2],
                                               recipematch.same_steps(shadow[1], new))
                        _recipe_put(key, new)
                    return ok_d, str(step.get("summary", "done")).strip()
                if steps_run >= MAX_STEPS:
                    return False, f"hit the {MAX_STEPS}-step limit"
                left = ACTION_SECONDS - (time.time() - t0)
                if left <= 5:
                    return False, f"timed out after {steps_run} steps"
                if kill.exists() or CANCEL.is_set():
                    return False, f"stopped (cancel_task or kill switch) after {steps_run} steps"
                if kind in ("url", "click", "type", "key", "wait", "locate", "focus"):
                    steps_run += 1
                    t1 = time.time()
                    ok, out = ui(step)
                    _log(f"[{tid}] #{steps_run} {kind} {'ok' if ok else 'FAIL'} {time.time() - t1:.1f}s: "
                         f"{json.dumps(step)[:200]} -> {_trim(out, 200)!r}")
                    results.append(f"step {steps_run} ({kind}) {'ok' if ok else 'FAILED'}: {_trim(out, 300)}")
                    outcomes.append(ok)
                    loop = guard.step(LAST.get("w", ""), step, out)
                    if loop:
                        return False, f"stopped after {steps_run} steps: {loop}"
                    if ok:
                        done_steps.append(step)
                    if not ok or kind == "locate":
                        break  # after locate, replan so clicks use the coordinates it found
                    continue
                if kind == "recipe":
                    name = re.sub(r"[^A-Za-z0-9_-]", "", str(step.get("name", "")))
                    args = str(step.get("args", "")).replace("'", "''")
                    cmd = f"& \"{WORKER}\\recipes\\{name}.ps1\" '{args}' 2>&1"
                    label = f"recipe {name}"
                elif kind == "ps":
                    cmd = str(step.get("command", ""))
                    label = "ps"
                else:
                    results.append(f"unknown step type {kind!r}")
                    continue
                steps_run += 1
                why = _blocked(cmd, goal)
                if why:
                    _log(f"[{tid}] #{steps_run} BLOCKED ({why}): {cmd[:300]}")
                    results.append(f"step {steps_run} BLOCKED ({why}); choose a safer approach")
                    outcomes.append(False)
                    break
                t1 = time.time()
                ok, out = ps_heal(cmd, int(min(60, left - 5)))
                if ok and kind == "recipe" and _step_error(out):
                    ok = False  # recipe ran (exit 0) but reported an error, e.g. yt_next TimeoutError
                _log(f"[{tid}] #{steps_run} {label} {'ok' if ok else 'FAIL'} {time.time() - t1:.1f}s: {cmd[:300]!r} -> {_trim(out, 300)!r}")
                results.append(f"step {steps_run} ({label}) {'ok' if ok else 'FAILED'}:\n{_trim(out)}")
                outcomes.append(ok)
                loop = guard.step(LAST.get("w", ""), {"type": label, "command": cmd}, out)
                if loop:
                    return False, f"stopped after {steps_run} steps: {loop}"
                if ok:
                    done_steps.append({"type": "ps", "command": cmd})
                if not ok:
                    break  # let the model react to the failure
            loop = guard.round()
            if loop:
                return False, f"stopped after {steps_run} steps: {loop}"
            messages.append({"role": "user", "content":
                             f"Results ({steps_run}/{MAX_STEPS} steps used, {int(ACTION_SECONDS - (time.time() - t0))}s left):\n"
                             + "\n\n".join(results) + "\nNext steps, or done?"})

    def _run(goal: str) -> str:
        t0 = time.time()
        jid = time.strftime("%Y%m%d-%H%M%S")
        _log(f"[{jid}] START goal={goal!r}")
        job, mode, spec = _new_job(), "action", ""

        def finish(ok: bool, summary: str) -> str:
            line = f"{'success' if ok else 'failure'}: {summary}"[:200]
            secs = round(time.time() - t0)
            _log(f"[{jid}] END {mode} {line} ({secs}s, tokens {job['tokens']})")
            _save_job(jid, goal, spec, job, {"mode": mode, "ok": ok, "line": line, "seconds": secs})
            college("job", "local" if "recipe replayed" in summary else "model", goal, line, ok=ok, mode=mode,
                    secs=secs, tokens=sum(job["tokens"].values()))
            if not ok and "kill switch" not in summary and "stopped" not in summary:
                try:
                    with DOCTOR.open("a") as fh:
                        fh.write(json.dumps({"t": time.strftime("%F %T"), "jid": jid, "mode": mode, "goal": goal[:500],
                                             "why": line, "log": str(LOG), "job": str(JOBS / jid)}) + "\n")
                except OSError:
                    pass
            if not ok and mode in ("action", "edit") and not job.get("diagnosed") and "kill switch" not in summary and "stopped" not in summary:
                import threading
                threading.Thread(target=_learn, args=(goal, summary), daemon=True).start()
            return line

        def healed(spec_: str) -> tuple:
            """Run the job; if it fails, find where and why, save a rule, retry once with the fix (the screen check
            still escalates to Claude). A working retry is saved as a recipe by action(). Still failing: phone alert."""
            ok_, why_ = action(goal, spec_, recipes, t0, jid, job)
            if ok_ or any(w in why_ for w in ("kill switch", "stopped", "PC not reachable")):
                return ok_, why_
            d = _diagnose(goal, why_, job.get("msgs"))
            job["diagnosed"] = True
            _log(f"[{jid}] DIAGNOSIS where={d['where'][:100]!r} cause={d['cause'][:150]!r} fix={d['fix'][:150]!r} rule={d['rule'][:120]!r}")
            note = (f"\nPREVIOUS ATTEMPT FAILED. Where: {d['where']}. Why: {d['cause']}. Do this instead: {d['fix']}")
            ok2, why2 = action(goal, (spec_ or "") + note, recipes, time.time(), jid, job)
            if ok2:
                return True, f"{why2} (self-healed: first try failed at {d['where'][:60]})"
            try:
                topic = os.environ.get("NTFY_TOPIC", "")
                if topic:
                    msg = (f"Couldn't do it, even after diagnosing and retrying.\nGoal: {goal[:200]}\n"
                           f"Failed at: {d['where'][:150]}\nWhy: {d['cause'][:200]}\nLast result: {why2[:200]}")
                    urllib.request.urlopen(urllib.request.Request(f"https://ntfy.sh/{topic}", data=msg.encode(),
                        method="POST", headers={"Title": "Jarvis job failed twice", "Priority": "high",
                                                "Tags": "warning", "Click": f"https://hud.{__import__('local_cfg').DOMAIN}"}), timeout=10).read()
            except Exception as e:
                _log(f"[{jid}] failure alert not sent: {e}")
            return False, f"{why2} | diagnosed: {d['where'][:80]} - {d['cause'][:120]}"

        if kill.exists() or CANCEL.is_set():
            return finish(False, "kill switch is engaged (resume it in the HUD)")
        t1 = time.time()
        ok, env = run_ps(f"$env:USERPROFILE; [Environment]::GetFolderPath('Desktop'); "
                         f"(Get-ChildItem \"{WORKER}\\recipes\" -Filter *.ps1 -ErrorAction SilentlyContinue).BaseName -join ', '", 30)
        _log(f"[{jid}] PC env check {time.time() - t1:.1f}s")
        if not ok:
            return finish(False, f"PC not reachable ({env[:150]})")
        lines = (env.split("\n", 1)[1] if "\n" in env else "").splitlines() + ["", "", ""]
        home, desktop, recipes = lines[0].strip(), lines[1].strip(), lines[2].strip()
        if "fresh" not in goal.lower() and _recipe_key(goal):  # a saved recipe fits: replay it, no spec call (0 tokens)
            _log(f"[{jid}] SPEC skipped: recipe match")
            return finish(*healed(""))
        pick, pb = brain.mode_pick(_mode_model(), goal)
        local = pick == "action" and not EDIT_WORDS.search(goal) and brain.shadow_ready(_college_rows(), "mode")[0]
        try:
            t1 = time.time()
            if local:  # proved in shadow: skip the spec call for plain action jobs
                plan, job["providers"]["plan"] = {"spec": ""}, "local-bayes"
            else:
                # measured PLAN medians: qwen-on-groq 0.6 s, groq 1.1 s, gemini2 6.2 s, gemini 14-17 s, openrouter 34 s
                plan = _call(["groq", "qwen", "gemini2", "gemini", "openrouter", "ollama"], [
                    {"role": "system", "content": _rules(PLAN_SYS.replace("{home}", home).replace("{desktop}", desktop),
                                                         *(("design",) if UI_WORDS.search(goal) else ()))},
                    {"role": "user", "content": f"Goal: {goal}"}], t0 + 60, job, "plan", temperature=0.5, cap=PLAN_CALL)
        except Exception as e:
            return finish(False, f"plan stage failed ({e})"[:300])
        spec = str(plan.get("spec", ""))
        mode = "edit" if plan.get("edit") else "build" if plan.get("files") else "action"
        if local:
            college("mode", "local", goal, "action", p=pb)
        else:  # shadow: only an "action" pick would skip the call, so that is what gets graded
            college("mode", "shadow", goal, pick, actual=mode, p=pb, agree=(mode == "action") if pick == "action" else None)
            _mode_model().add(goal, "action" if mode == "action" else "build")  # Mode knows 2 classes
        _log(f"[{jid}] SPEC via {job['providers']['plan']} {time.time() - t1:.1f}s mode={mode} ref={plan.get('style_ref')!r} files={plan.get('files')}")
        if mode in ("build", "edit"):
            try:
                return finish(*(edit if mode == "edit" else build)(goal, plan, home, t0, jid, job))
            except Exception as e:
                saved = f"; partial files saved in {JOBS / jid}" if job["files"] or job["partial"] else ""
                return finish(False, f"build failed ({type(e).__name__}: {str(e)[:200]}){saved}")
        return finish(*healed(spec))

    def raw_run(cmd: str) -> str:
        t0 = time.time()
        why = _blocked(cmd, cmd)
        if why:
            return f"failure: blocked ({why})"
        r = pc("/run", {"command": cmd, "timeout": RAW_SECONDS - 5}, timeout=RAW_SECONDS)
        if re.search(r"\bpython3?\b", cmd) and re.search(r"Python was not found|is not recognized",
                                                         str(r.get("stderr", "")) + str(r.get("stdout", ""))):
            cmd = re.sub(r"\bpython3?\b", "py", cmd)  # self-heal: only the py launcher works on this PC
            r = pc("/run", {"command": cmd, "timeout": RAW_SECONDS - 5}, timeout=RAW_SECONDS)
            r["stdout"] = "(python not found, retried with py) " + str(r.get("stdout", ""))
        secs = time.time() - t0
        if "error" in r:
            line = f"failure: {r['error']}"
        else:
            out = _clean((r.get("stdout") or "") + " " + (r.get("stderr") or ""))
            line = f"exit {r.get('exit_code')}: {out}"
        line = line[:200] + f" ({secs:.1f}s)"
        _log(f"[raw] {secs:.1f}s {cmd[:200]!r} -> {line!r}")
        return line

    globals()['DISPATCH'] = lambda g, r=False: dispatch(g, r)

    def dispatch(goal: str, raw: bool) -> str:
        if raw or RAW_CMD.match(goal):
            return raw_run(goal)
        fb = feedback_intent(goal)
        if fb is not None:  # "that worked" / "that didn't work": grade the last job, no model, ~1 ms
            return _feedback(fb)
        try:
            LAST_JOB.write_text(json.dumps({"goal": goal, "t": time.time()}))
        except OSError:
            pass
        au = audio_intent(goal)
        if au:  # PC volume/mute/output: exact Windows audio API, no model, ~0.5 s (audio.ps1 on the PC)
            t0 = time.time()
            ok, out = run_ps(f"& \"$env:USERPROFILE\\jarvis\\audio.ps1\" {au[0]} '{au[1].replace(chr(39), chr(39) * 2)}' 2>&1", 20)
            lines = [re.sub(r" \(VB-Audio Voicemeeter VAIO\)", "", l).strip() for l in out.strip().splitlines()
                     if l.strip() and not l.startswith("exit ")]
            line = ("Outputs (* = current): " + "; ".join(lines) if au[0] == "list" else (lines or ["error: no reply"])[-1])[:400]
            bad = not ok or line.startswith("error")
            _log(f"[audio] {time.time() - t0:.1f}s {goal[:80]!r} -> {au} -> {line[:180]!r}")
            college("job", "local", goal, line, ok=not bad, mode="audio", secs=round(time.time() - t0))
            return ("failed: " if bad else "") + f"{line} (audio, no AI, {time.time() - t0:.1f}s)"
        yt = yt_intent(goal)
        qi = None if yt else quick_intent(goal)
        if qi:  # open app/site, tabs, close app, search, PC info: one PowerShell call, no model
            t0 = time.time()
            ok, out = run_ps(qi[1] + " 2>&1", 20)
            lines = [l.strip() for l in out.strip().splitlines() if l.strip() and not l.startswith("exit ")]
            line = ("; ".join(lines) if qi[0] == "info" else (lines or ["error: no reply"])[-1])[:400]
            bad = not ok or line.startswith("error")
            _log(f"[quick:{qi[0]}] {time.time() - t0:.1f}s {goal[:80]!r} -> {line[:180]!r}")
            college("job", "local", goal, line, ok=not bad, mode="quick", secs=round(time.time() - t0))
            return ("failed: " if bad else "") + f"{line} ({qi[0]}, no AI, {time.time() - t0:.1f}s)"
        yt = _route(goal, yt) or yt
        if yt:  # no model call: saves the free quota for real jobs
            t0 = time.time()
            ycmd = f"& \"{WORKER}\\recipes\\yt_{yt[0]}.ps1\" '{yt[1].replace(chr(39), chr(39) * 2)}' 2>&1"
            ok, out = run_ps(ycmd, 30)
            line = (out.strip().splitlines() or [""])[-1][:180]
            if not ok or _step_error(line):  # e.g. a page timeout: one quick retry before giving up
                ok, out = run_ps(ycmd, 30)
                line = (out.strip().splitlines() or [""])[-1][:180]
            _log(f"[yt] {time.time() - t0:.1f}s {goal[:80]!r} -> {yt} -> {line!r}")
            college("job", "local", goal, line, ok=not line.startswith("error"), mode="yt", secs=round(time.time() - t0))
            return ("failed: " if not ok or _step_error(line) else "") + f"{line} (yt {yt[0]}, no AI, {time.time() - t0:.1f}s)"
        _log(f"[miss] {_clean_goal(goal)[:160]!r}")  # fell through every no-AI path: candidates for new regex rules
        if not BUSY.acquire(blocking=False):
            return "busy: another AI job is running; call cancel_task() to stop just that job, or check last_result() shortly"
        box: list = []

        def go():
            CANCEL.clear()
            try:
                box.append(_run(goal))
            finally:
                CANCEL.clear()
                BUSY.release()
        th = threading.Thread(target=contextvars.copy_context().run, args=(go,), daemon=True)  # keeps the pc= choice
        th.start()
        th.join(AI_SECONDS)
        return box[0] if box else f"still running after {AI_SECONDS}s (build job); check last_result() later"






    def uia(action: str, name: str = "", text: str = "", window: str = "", expect: str = "") -> str:
        b = [base64.b64encode(x.encode()).decode() if x else "-" for x in (name, text, window)]
        ok, out = run_ps(f"$env:JARVIS_EXPECT='{base64.b64encode(expect.encode()).decode()}'; " + f'py "$env:USERPROFILE\\jarvis\\uiclick.py" {action} {b[0]} {b[1]} {b[2]} 2>&1', 40)
        lines = [l for l in out.strip().splitlines() if l.strip() and not l.startswith("exit ")]
        line = lines[-1] if lines else out.strip()
        line = re.sub(r"\s+", " ", re.sub(r"^STDERR: py : |\s+At line:.*$", "", line, flags=re.S))  # drop PowerShell error wrapping
        _log(f"[uia] {action} {name[:60]!r} win={window[:40]!r} -> {line[:200]!r}")
        return ("" if ok else "failed: ") + line[:600]




    def ocr(action: str, text: str = "", window: str = "", double: bool = False, expect: str = "") -> str:
        b = [base64.b64encode(x.encode()).decode() if x else "-" for x in (text, window)]
        ok, out = run_ps(f"$env:JARVIS_EXPECT='{base64.b64encode(expect.encode()).decode()}'; " + f'py "$env:USERPROFILE\\jarvis\\ocrclick.py" {action} {b[0]} {b[1]} {"double" if double else ""} 2>&1', 40)
        lines = [l for l in out.strip().splitlines() if l.strip() and not l.startswith("exit ")]
        line = lines[-1] if lines else out.strip()
        line = re.sub(r"\s+", " ", re.sub(r"^STDERR: py : |\s+At line:.*$", "", line, flags=re.S))  # drop PowerShell error wrapping
        _log(f"[ocr] {action} {text[:60]!r} win={window[:40]!r} -> {line[:200]!r}")
        return ("" if ok else "failed: ") + line[:1500]




    _ns = {**globals(), **locals()}  # each tool lives in tools/<name>.py
    for _n in ['free_task', 'focus_app', 'type_into', 'do_task', 'cancel_task', 'click_text', 'fill_text', 'list_clickables', 'click_screen_text', 'read_screen_text', 'claude_usage', 'last_result', 'wait_for_text', 'run_steps', 'reverse_engineer', 'watch', 'scan_site', 'search']:
        _p = '/opt/jarvis-mcp/tools' + '/' + _n + '.py'
        exec(compile(open(_p).read(), _p, 'exec'), _ns)
    globals()['PC'] = {'ps': run_ps, 'ocr': ocr, 'steps': _ns['run_steps']}  # for autonomy.py rules (no AI)
    globals()['VOICE'] = {k: _ns[k] for k in ('click_text', 'click_screen_text', 'focus_app', 'free_task')}  # glasses voice commands


STEP_TYPES = {"ps", "recipe", "url", "locate", "click", "focus", "type", "key", "wait", "title"}


def teach(goal: str, steps) -> str:
    """Save steps (as worked out by Claude Code, the daily doctor) as the recipe for goal; returns its key.
    Starts with fresh trust stats: the Bayes layer retires it if it fails in use."""
    if not (isinstance(steps, list) and steps and all(isinstance(x, dict) and x.get("type") in STEP_TYPES for x in steps)):
        raise ValueError(f"steps must be a non-empty list of {{'type': one of {sorted(STEP_TYPES)}, ...}}")
    key = _rkey(goal)
    _recipe_put(key, steps)
    _log(f"[doctor] taught recipe {key!r} ({len(steps)} steps)")
    return key


import sys  # noqa: E402
if __name__ == "__main__" and sys.argv[1:2] == ["teach"]:  # python3 free_task.py teach "<goal>" '<json steps>'
    print("saved recipe:", teach(sys.argv[2], json.loads(sys.argv[3])))
    sys.exit(0)
elif __name__ == "__main__":  # self-check: python3 free_task.py
    assert _json('```json\n{"a": "x\ny"}\n```') == {"a": "x\ny"}
    assert _json('sure! {"files": []} ok') == {"files": []}
    assert _json('{"steps": [1]}\n\n{"steps": [2]}') == {"steps": [1]}  # "Extra data" case
    assert _json('x {bad} y ```json\n{"a": {"b": 1}}\n``` z') == {"a": {"b": 1}}
    h = r"C:\Users\kev"
    assert _apply("a b a", [{"old": "b", "new": "c"}]) == ("a c a", [])
    assert _apply("a b a", [{"old": "a", "new": "x"}])[0] == "a b a"  # not unique: skipped
    assert _apply("ab", [{"old": "z", "new": "y"}, {"old": "a", "new": "q"}]) == ("qb", ["old text not found: 'z'"])
    assert _safe_path(r"C:\Users\kev\Desktop\hud.html", h) == r"C:\Users\kev\Desktop\hud.html"
    assert _safe_path(r"C:\Users\kev\..\x.html", h) is None
    assert _safe_path(r"C:\Windows\x.html", h) is None
    assert _safe_path(r"C:\Users\someone\x.html", h) is None
    assert _files({"files": [{"path": h + r"\a.html", "content": "x"}, {"path": "D:\\b", "content": "y"}]}, h) == {h + r"\a.html": "x"}
    assert "CODE RULES" in _rules("x", "design", "code", "missing")
    # rotation: a provider failing (no keys here) falls through to the next and reports all reasons
    os.environ.pop("GROQ_API_KEY", None); os.environ.pop("GEMINI_API_KEY", None)
    j = _new_job()
    try:
        _call(["groq", "qwen", "gemini"], [{"role": "user", "content": "hi"}], time.time() + 60, j, "t")
        raise AssertionError("should fail")
    except RuntimeError as e:
        # groq may say "near daily token limit" instead (budget is checked first): every provider still reports
        assert all(f"{p}:" in str(e) for p in ("groq", "qwen", "gemini")) and str(e).count("not set") >= 2, e
    try:
        teach("x", [{"type": "done"}]); raise AssertionError("done steps are not teachable")
    except ValueError:
        pass
    # an exhausted window still gives local Ollama its turn
    real, PROVIDERS["ollama"] = PROVIDERS["ollama"], lambda m, t, *a: ('{"ok": 1}', False, 1)
    try:
        assert _call(["groq", "ollama"], [{"role": "user", "content": "hi"}], time.time() - 1, _new_job(), "t") == {"ok": 1}
    finally:
        PROVIDERS["ollama"] = real
    assert RAW_CMD.match("Get-Process | select -first 1") and RAW_CMD.match("ipconfig /all")
    assert not RAW_CMD.match("Open youtube and play the first video")
    assert _proof([]) and _proof([False]) and _proof([True, False]) and _proof([False, True, False])
    assert _proof([True]) == "" and _proof([False, True]) == "" and _proof([True, False, True]) == ""
    V = "The user asked by voice from their glasses: "
    for said, want in [
            (V + "set Windows system volume to 10 percent", ("set", "10")),
            (V + "use PowerShell to set Windows system volume to 10 percent", ("set", "10")),
            ("set the volume to 10%", ("set", "10")), ("volume 30", ("set", "30")), ("turn the volume to max", ("set", "100")),
            (V + "use PowerShell to decrease the Windows system volume more", ("down", "10")),
            ("turn the volume down 20", ("down", "20")), ("louder", ("up", "10")), ("turn it up", None),
            ("volume up", ("up", "10")), ("turn the volume down to 15", ("set", "15")), ("mute", ("mute", "")), ("mute the sound", ("mute", "")),
            ("unmute", ("unmute", "")), ("turn the sound back on", ("unmute", "")),
            ("what audio outputs are there", ("list", "")), ("which speakers are working", ("list", "")),
            ("what's the volume", ("get", "")),
            ("switch audio output to the soundbar", ("output", "soundbar")),
            ("use the edifier speakers", ("output", "edifier")), ("play sound through the samsung soundbar", ("output", "samsung soundbar")),
            (V + "change windows audio output device and set volume low", None),  # two things: the AI, told to use audio.ps1
            ("volume 30 on youtube", None), ("pause the music", None), ("open spotify", None)]:
        assert audio_intent(said) == want, (said, audio_intent(said), want)
    assert yt_intent("Play lofi jazz on YouTube.") == ("search", "lofi jazz")
    assert yt_intent("pause youtube") == ("pause", "") and yt_intent("volume 30") == ("volume", "30")
    assert yt_intent("next video") == ("next", "") and yt_intent("play my youtube") == ("play_home", "")
    assert yt_intent("open youtube and summarize the first video") is None
    assert yt_intent("Play me one of my favorite songs") == ("favorites", "") and yt_intent("play my favs") == ("favorites", "")
    g = Progress()  # loop guard: a repeat is allowed twice, the third identical step stops the job
    assert g.step("A", {"type": "key", "keys": "f5"}, "ok 1.2s") is None and g.round() is None
    assert g.step("A", {"type": "key", "keys": "f5", "why": "again"}, "ok 3.4s") is None and g.round() is None
    assert "circles" in (g.step("A", {"type": "key", "keys": "f5"}, "ok 9.9s") or "")
    g = Progress()  # alternating A,B with nothing new: 2 stale rounds stop it before the 3rd repeat
    for _ in range(2):
        g.step("w", {"type": "key", "keys": "a"}, "x"); g.step("w", {"type": "key", "keys": "b"}, "y"); r = g.round()
    assert r is None and g.stale == 1
    g.step("w", {"type": "key", "keys": "c"}, "z"); assert g.round() is None and g.stale == 0  # new step resets
    HEALTH.clear()
    for ok in (False, False, True):
        _health("gemini", ok, 2.0)
    assert _sick("gemini") and _order(["gemini", "groq", "qwen"]) == ["groq", "qwen", "gemini"]
    for x in (1.0, 1.2, 0.9, 1.1, 1.0):
        _health("groq", True, x)
    assert 10 <= _step_timeout("groq", 25) <= 12 and _step_timeout("qwen", 25) == 25
    HEALTH.clear()
    assert wilson_low(0, 0) == 0 and abs(wilson_low(150, 150) - 0.975) < 0.01 and wilson_low(9, 10) < 0.9
    globals()["COLLEGE"] = Path("/tmp/college_selfcheck.jsonl")  # keep test rows out of the real log
    assert _route("pause youtube", ("pause", "")) is None  # shadow: the regex result stands
    _w = [{"type": "key", "keys": "win+d"}, {"type": "locate", "what": "Spotify"}]
    assert _recipe_steps(_w, "locate the Spotify icon on the taskbar, no clicks") == _w[1:]
    assert _recipe_steps(_w, "show the desktop then locate Spotify") == _w
    assert _recipe_steps([{"type": "locate", "what": "x"}, {"type": "click", "x": 1, "y": 1}], "find x, no clicks") == [{"type": "locate", "what": "x"}]
    _r = _recipe_steps([{"type": "locate", "what": "Sign in"}, {"type": "click", "x": 41, "y": 77, "clicks": 2},
                        {"type": "key", "keys": "enter"}])
    assert _r[1] == {"type": "click", "at": "located", "clicks": 2} and _r[0]["what"] == "Sign in" and len(_r) == 3, _r
    print("free_task self-check ok")
