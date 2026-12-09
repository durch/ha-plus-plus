"""One floor's Tuya rejection must not stop the floors after it.

Adds continue_on_error to every floor set_temperature step in the four
automations that walk the floors. Idempotent; backs up first.
"""
import datetime as dt
import json
import os
import urllib.request
from pathlib import Path

U = os.environ["HA_URL"]
H = {"Authorization": "Bearer " + os.environ["HA_TOKEN"], "Content-Type": "application/json"}
IDS = ["indoors_floor_wake", "indoors_floor_sleep",
       "house_mode_away_underfloor_dormant", "house_mode_home_underfloor_restore"]
FLOORS = {"climate." + f for f in ["dnevni", "dnevni_2", "hodnik", "klinci_soba",
                                   "kupaona", "klinci_kupaona", "spavaca"]}


def call(path, body=None):
    req = urllib.request.Request(U + path, headers=H,
                                 data=json.dumps(body).encode() if body is not None else None)
    return json.load(urllib.request.urlopen(req))


def mark(node):
    n = 0
    if isinstance(node, list):
        return sum(mark(x) for x in node)
    if isinstance(node, dict):
        ent = (node.get("target") or {}).get("entity_id")
        if node.get("action") == "climate.set_temperature" and ent in FLOORS \
                and not node.get("continue_on_error"):
            node["continue_on_error"] = True
            n += 1
        n += sum(mark(v) for v in node.values())
    return n


backup = Path("backups") / f"continue-{dt.date.today()}"
backup.mkdir(parents=True, exist_ok=True)
for i in IDS:
    cfg = call(f"/api/config/automation/config/{i}")
    (backup / f"{i}.json").write_text(json.dumps(cfg, indent=2))
    n = mark(cfg)
    if n:
        call(f"/api/config/automation/config/{i}", cfg)
    print(i, "steps marked:", n)
