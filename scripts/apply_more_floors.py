"""One-off HA migration: four more floor thermostats join the Indoors heat schedule.

Creates an offset helper for each and adds each to every automation step that sets the
Hodnik floor (wake, sleep, Away, Home), with the same set point + its own offset.
Backs the four automations up first. Run from house_knob/ with HA_URL and HA_TOKEN set.
"""

import asyncio
import copy
import datetime as dt
import json
import os
import urllib.request
from pathlib import Path

import aiohttp

B = os.environ["HA_URL"]
H = {"Authorization": "Bearer " + os.environ["HA_TOKEN"], "Content-Type": "application/json"}
NEW = [("climate.klinci_soba", "offset_klinci_soba", "Offset Klinci soba"),
       ("climate.kupaona", "offset_kupaona", "Offset Kupaona"),
       ("climate.klinci_kupaona", "offset_klinci_kupaona", "Offset Klinci kupaona"),
       ("climate.spavaca", "offset_spavaca", "Offset Spavaća")]
AUTOMATIONS = ["indoors_floor_wake", "indoors_floor_sleep",
               "house_mode_away_underfloor_dormant", "house_mode_home_underfloor_restore"]


def req(path, data=None):
    r = urllib.request.Request(B + path, headers=H, data=json.dumps(data).encode() if data is not None else None)
    return json.loads(urllib.request.urlopen(r, timeout=30).read().decode() or "{}")


async def helpers():
    async with aiohttp.ClientSession() as s, s.ws_connect(B.replace("http", "ws", 1) + "/api/websocket") as ws:
        await ws.receive_json()
        await ws.send_json({"type": "auth", "access_token": os.environ["HA_TOKEN"]})
        await ws.receive_json()
        await ws.send_json({"id": 1, "type": "input_number/list"})
        have = {x["id"] for x in (await ws.receive_json())["result"]}
        for i, (_, hid, name) in enumerate(NEW, 2):
            if hid in have:
                continue
            await ws.send_json({"id": i, "type": "input_number/create", "name": name, "min": -8, "max": 8,
                                "step": 0.5, "initial": 0, "unit_of_measurement": "°C", "mode": "box",
                                "icon": "mdi:heating-coil"})
            print("helper", hid, (await ws.receive_json())["success"])


def extend(node) -> int:
    """Wherever a list of steps sets climate.hodnik, add the same step for each new floor."""
    added = 0
    if isinstance(node, dict):
        return sum(extend(v) for v in node.values())
    if not isinstance(node, list):
        return 0
    for item in list(node):
        added += extend(item)
    blob = json.dumps(node)
    for item in list(node):
        if (isinstance(item, dict) and item.get("action") == "climate.set_temperature"
                and item.get("target", {}).get("entity_id") == "climate.hodnik"):
            at = node.index(item)
            for entity, hid, _ in NEW:
                if f'"{entity}"' in blob:
                    continue
                step = json.loads(json.dumps(copy.deepcopy(item)).replace("climate.hodnik", entity)
                                  .replace("offset_hodnik", hid))
                at += 1
                node.insert(at, step)
                added += 1
    return added


def main():
    asyncio.run(helpers())
    backup = Path("../backups") / f"floors-{dt.date.today():%Y%m%d}"
    backup.mkdir(parents=True, exist_ok=True)
    for aid in AUTOMATIONS:
        cfg = req(f"/api/config/automation/config/{aid}")
        if not (backup / f"{aid}.json").exists():
            (backup / f"{aid}.json").write_text(json.dumps(cfg, indent=1))
        n = extend(cfg["actions"])
        if n:
            req(f"/api/config/automation/config/{aid}", cfg)
        print(aid, "steps added:", n)


if __name__ == "__main__":
    main()
