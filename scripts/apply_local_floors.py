"""Floors are set over the LAN (LocalTuya), with the Tuya cloud as the fallback.

Creates script.floor_set: write the setpoint to the thermostat's LocalTuya climate
entity, wait for the thermostat to report it back, and only if it does not, write
to the cloud entity. LocalTuya logs a failed write instead of raising it, so the
read-back is the only proof a write landed.

Then repoints every floor step of the four floor automations at that script.
Idempotent; backs the automations up first.

    cd house_knob && set -a && . ../.envrc && set +a
    uv run python ../scripts/apply_local_floors.py
"""
import datetime as dt
import json
import os
import urllib.request
from pathlib import Path

U = os.environ["HA_URL"].rstrip("/")
H = {"Authorization": "Bearer " + os.environ["HA_TOKEN"], "Content-Type": "application/json"}
IDS = ["indoors_floor_wake", "indoors_floor_sleep",
       "house_mode_away_underfloor_dormant", "house_mode_home_underfloor_restore"]
FLOORS = ["dnevni", "dnevni_2", "hodnik", "klinci_soba", "kupaona", "klinci_kupaona", "spavaca"]
LOCAL = {f"climate.{f}": f"climate.{f}_local_{f}_floor" for f in FLOORS}

SCRIPT = {
    "alias": "Floor - set temperature",
    "description": "Sets one floor thermostat over the LAN (LocalTuya); if the thermostat does "
                   "not report the new setpoint within 5 s, sets it through the Tuya cloud. "
                   "(House Knob)",
    "mode": "parallel",
    "max": 20,
    "fields": {
        "local": {"description": "LocalTuya climate entity", "example": "climate.hodnik_local_hodnik_floor"},
        "cloud": {"description": "Tuya cloud climate entity (fallback)", "example": "climate.hodnik"},
        "temperature": {"description": "Setpoint in °C", "example": 22},
    },
    "sequence": [
        {"variables": {"target": "{{ temperature | float }}"}},
        {"action": "climate.set_temperature",
         "target": {"entity_id": "{{ local }}"},
         "data": {"temperature": "{{ target }}"},
         "continue_on_error": True},
        {"wait_template": "{{ (state_attr(local, 'temperature') | float(-99) - target) | abs < 0.3 }}",
         "timeout": "00:00:05",
         "continue_on_timeout": True},
        {"if": [{"condition": "template", "value_template": "{{ not wait.completed }}"}],
         "then": [
             {"action": "system_log.write",
              "data": {"level": "warning", "logger": "house_knob.floors",
                       "message": "{{ local }} did not take {{ target }}° locally; using the cloud"}},
             {"action": "climate.set_temperature",
              "target": {"entity_id": "{{ cloud }}"},
              "data": {"temperature": "{{ target }}"},
              "continue_on_error": True},
         ]},
    ],
}


def call(path, body=None):
    req = urllib.request.Request(U + path, headers=H,
                                 data=json.dumps(body).encode() if body is not None else None)
    return json.load(urllib.request.urlopen(req))


def repoint(node):
    """Turn each cloud set_temperature step of a floor into a script.floor_set step, in place."""
    n = 0
    if isinstance(node, list):
        return sum(repoint(x) for x in node)
    if isinstance(node, dict):
        ent = (node.get("target") or {}).get("entity_id")
        if node.get("action") == "climate.set_temperature" and ent in LOCAL:
            temperature = node["data"]["temperature"]
            node.clear()
            node.update({"action": "script.floor_set",
                         "data": {"local": LOCAL[ent], "cloud": ent, "temperature": temperature},
                         "continue_on_error": True})
            n += 1
        n += sum(repoint(v) for v in node.values())
    return n


states = {s["entity_id"] for s in call("/api/states")}
missing = [e for e in LOCAL.values() if e not in states]
if missing:
    raise SystemExit(f"missing LocalTuya entities (run add_local_floor_climate.py): {missing}")

call("/api/config/script/config/floor_set", SCRIPT)
print("script.floor_set written")

backup = Path("../backups") / f"local-floors-{dt.date.today()}"
backup.mkdir(parents=True, exist_ok=True)
for i in IDS:
    cfg = call(f"/api/config/automation/config/{i}")
    n = repoint(json.loads(json.dumps(cfg)))
    if n:
        (backup / f"{i}.json").write_text(json.dumps(cfg, indent=2))
        repoint(cfg)
        call(f"/api/config/automation/config/{i}", cfg)
    print(i, "floor steps repointed:", n)
print(call("/api/config/core/check_config", {}))
