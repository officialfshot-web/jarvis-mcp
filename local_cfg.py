"""Site-specific settings (domain, LAN hosts, owner name, home location) live in local.json next to this file.
local.json is git-ignored so the public repo carries no personal data; local.example.json shows its shape.
Without local.json the placeholders below are used."""
import json
from pathlib import Path

_DEFAULT = {
    "domain": "example.com",  # Cloudflare tunnel zone: jarvis.<domain>, hud.<domain>, <app>.<domain>
    "owner": "there",  # HUD greeting: "Welcome, <owner>."
    "city": "Home",
    "tz": "UTC",  # home time zone (IANA name): deadlines and the morning brief
    "lat": 0.0, "lon": 0.0,  # weather + map beacon
    "nws_station": "",  # US National Weather Service station id, e.g. KXYZ ("" = skip that source)
    "lan": "192.168.1.0/24",
    "router": "192.168.1.1", "pve1": "192.168.1.10", "pve2": "192.168.1.11", "vm": "192.168.1.20",
}
try:
    C = {**_DEFAULT, **json.loads(Path(__file__).with_name("local.json").read_text())}
except (OSError, ValueError):
    C = dict(_DEFAULT)

DOMAIN, OWNER, CITY, TZNAME = C["domain"], C["owner"], C["city"], C["tz"]
LAB = {"router": (C["router"], 8291), "pve1": (C["pve1"], 8006), "pve2": (C["pve2"], 8006), "internet": ("1.1.1.1", 443)}
