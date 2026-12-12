"""Jarvis's fixed spoken lines. The glasses app downloads all of them (GET /phrases) and saves each one as audio,
so any line picked here plays instantly with no ElevenLabs call. Keep them short, warm and a little dry.
No personal info here (public repo): named greetings belong in local.json."""
import random
import re
import time

BANK = {
    # PC actions
    "open": ["Right away, sir.", "Opening it, sir.", "Opening it now.", "Coming right up.", "Pulling it up.", "On your screen in a sec.", "Opening that for you.",
             "There it goes.", "Done, it's opening."],
    "close": ["Closed, sir.", "Closing it.", "Gone.", "Shut it down.", "Closed.", "And it's gone.", "Done, closed it."],
    "key": ["Done, sir.", "Done.", "Got it.", "Done and done.", "Sorted.", "Easy.", "There you go."],
    "search": ["Searching now, sir.", "Searching now.", "Looking it up.", "Let me look.", "Googling it.", "On the hunt.", "Searching for that."],
    "ack": ["Yes, sir.", "Right away, sir.", "As you wish, sir.", "On it.", "Sure.", "You got it.", "Say less.", "Consider it done.", "Right away.", "Bet.", "Copy that."],
    # music
    "favorites": ["Your favourites, sir.", "Playing your favourites.", "Here come the bangers.", "Pulling from your top songs.",
                  "One of your favourites, coming up.", "Your rotation, coming right up.", "Let's get some music going."],
    "pause": ["Pausing.", "Paused.", "Holding it there.", "Music's on pause."],
    "resume": ["Resuming.", "Back on.", "Picking up where we left off.", "And we're back."],
    "next": ["Skipping.", "Next one.", "Not feeling it? Skipping.", "Moving on.", "Next track."],
    "previous": ["Going back.", "Running it back.", "Back one.", "Let's hear that again."],
    "stop": ["Stopping the music.", "Music off.", "Killing the music.", "Quiet time."],
    "play": ["Playing it now.", "Queued up and playing.", "Good choice. Playing it.", "Here it is."],
    "audio": ["Sure.", "Done.", "Adjusted.", "How's that?"],
    # learning feedback
    "good": ["Noted, sir. Thank you.", "Noted, thanks.", "Good to know. I'll keep doing that.", "Nice. Saved that one.", "Love that. Noted."],
    "bad": ["My apologies, sir. I'll do better next time.", "Noted. I'll re-plan that next time.", "My bad. I'll do it differently next time.",
            "Got it. That one's on me.", "Noted. I'll fix my approach."],
    # small talk
    "morning": ["Good morning, sir.", "Good morning, sir. All systems are online.", "Good morning.", "Morning. All systems are online.", "Morning. Ready when you are.",
                "Good morning. Let's have a good one."],
    "afternoon": ["Good afternoon, sir.", "Good afternoon.", "Afternoon. All systems are online.", "Good afternoon. What are we doing?"],
    "evening": ["Good evening, sir.", "Good evening, sir. All systems are online.", "Good evening.", "Good evening. All systems are online.", "Evening. What's the plan?",
                "Good evening. Ready when you are."],
    "late": ["Burning the midnight oil, sir?", "Up late, huh? I'm here.", "Late night session. I'm in.", "Still up? Me too, technically."],
    "hello": ["At your service, sir.", "Hello, sir.", "Welcome back, sir.", "Hey.", "Hey, what's up?", "Hey there.", "Yo.", "What's good?", "I'm here. What do you need?",
              "Hey. What are we getting into?"],
    "how": ["All systems nominal, sir.", "Running smooth. You?", "All systems green. How about you?", "Doing great. Servers are happy.",
            "Can't complain. Nothing's on fire.", "Good. Better now that you're here."],
    "there": ["For you, sir? Always.", "Here, sir.", "I'm here.", "Right here.", "Always.", "Yep, listening.", "Present."],
    "thanks": ["My pleasure, sir.", "Anytime, sir.", "Anytime.", "You got it.", "Of course.", "Happy to help.", "No problem.", "That's what I'm here for."],
    "night": ["Good night, sir.", "Rest well, sir. I'll hold the fort.", "Good night.", "Night. I'll keep an eye on things.", "Sleep well. The lab's in good hands.",
              "Good night. See you tomorrow."],
    "bye": ["I'll be here, sir.", "Later.", "Catch you later.", "I'll be here.", "Peace.", "Talk soon."],
    "nice": ["I do try, sir.", "Glad you like it.", "I try.", "Appreciate that.", "Thanks. We make a good team."],
    "wait": ["Standing by, sir.", "No rush.", "Take your time.", "Standing by.", "I'll be right here."],
    # when Jarvis needs something from the user: warm, like a kid asking a parent
    "need_approve": ["Hey Dad, got a sec? I learned a few things about you. Can you approve them in the HUD?",
                     "Papa, I've got some memories waiting on your okay.",
                     "Father, when you have a moment, I need your approval on something.",
                     "Dad, could you check the HUD for me? I'm waiting on you."],
    "need_update": ["Dad, I'm getting old. Can you rebuild me in Xcode soon?",
                    "Papa, my app runs out in a couple of days. Could you rebuild me?",
                    "Father, I need an update. Please rebuild me before I stop opening.",
                    "Hey Dad, I need a fresh build when you get a chance."],
    "need": ["Hey Dad, I need something from you.", "Papa, can I ask you something?",
             "Father, when you're free, I need a hand."],
    # app-side lines
    "app": ["All systems are online.", "Connected.", "Lost the connection. Retrying.", "Back online.",
            "Something went wrong. Try that again?", "Still working on it.", "Almost there.", "That took a while. Done now.",
            "I didn't catch that.", "Say that again?", "Give me a second."],
}

_last: dict[str, str] = {}


def say(cat: str, default: str = "On it.") -> str:
    """A random line from one category, never the same one twice in a row."""
    opts = BANK.get(cat) or [default]
    pick = random.choice([o for o in opts if o != _last.get(cat)] or opts)
    _last[cat] = pick
    return pick


def all_phrases() -> list[str]:
    seen, out = set(), []
    for lines in BANK.values():
        for p in lines:
            if p not in seen:
                seen.add(p)
                out.append(p)
    return out


def _greeting() -> str:
    h = time.localtime().tm_hour
    return say("late" if h < 5 else "morning" if h < 12 else "afternoon" if h < 17 else "evening")


_JV = r"(?:\s*,?\s*(?:jarvis|bro|man|gang|dude|buddy))?"
_TALK = [
    (r"(?:good\s+)?morning", "morning"), (r"good\s+afternoon", "afternoon"), (r"good\s+evening", "evening"),
    (r"(?:yo\s+)?(?:hey|hi|hello|yo|sup|what'?s\s+up|wassup|what'?s\s+good)", "greet"),
    (r"how\s+(?:are|r)\s+(?:you|u)(?:\s+doing)?|how'?s\s+it\s+going|you\s+good", "how"),
    (r"(?:are\s+)?(?:you|u)\s+there|you\s+(?:awake|up|listening)", "there"),
    (r"(?:thanks|thank\s+you|thank\s+u|thx|appreciate\s+(?:it|you)|good\s+looks)", "thanks"),
    (r"good\s*night|night\s+night|i'?m\s+going\s+to\s+(?:bed|sleep)", "night"),
    (r"(?:bye|goodbye|later|see\s+(?:you|ya)|peace(?:\s+out)?)", "bye"),
    (r"(?:nice|good\s+job|well\s+done|you'?re\s+(?:the\s+best|goated|awesome)|that'?s\s+(?:sick|fire|clean))", "nice"),
    (r"(?:hold\s+on|wait|one\s+sec(?:ond)?|give\s+me\s+a\s+sec(?:ond)?|hang\s+on)", "wait"),
]
_TALK = [(re.compile(rf"^(?:hey\s+)?(?:jarvis\s*,?\s*)?(?:{p}){_JV}[\s.!?]*$", re.I), c) for p, c in _TALK]


def small_talk(msg: str) -> str | None:
    """A whole-message greeting, thanks, goodbye, etc. -> a spoken line; anything longer goes to the model."""
    m = msg.strip()
    if len(m) > 60:
        return None
    for rx, cat in _TALK:
        if rx.match(m):
            return _greeting() if cat == "greet" and random.random() < 0.3 else say("hello" if cat == "greet" else cat)
    return None
