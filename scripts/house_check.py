"""House check: does the house match what it is supposed to be? Read-only.

Compares intended state (house mode, schedule switch, set points, offsets, the
knob's nudge) with what the devices report, and collects what went wrong since
the last check: failed automation runs, cloud fallbacks, integration errors,
unavailable devices, the bridge and the knob. Prints one JSON report.

    cd house_knob && set -a && . ../.envrc && set +a
    uv run python ../scripts/house_check.py            # report since the last check
    uv run python ../scripts/house_check.py --hours 24 # report over a fixed window

The time of each check is kept in checks/state.json (git-ignored).
"""
import argparse
import asyncio
import datetime as dt
import json
import os
import re
from pathlib import Path

import aiohttp
import yaml

ROOT = Path(__file__).resolve().parent.parent
URL = os.environ["HA_URL"].rstrip("/")
TOKEN = os.environ["HA_TOKEN"]
ADDON = "3d021660_house_knob"
STATE = ROOT / "checks" / "state.json"
WATCHED_LOGGERS = re.compile(r"tuya|gree|velux|hue|netatmo|house_knob|automation|script", re.I)
IP = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
DOWN = ("unavailable", None)


def num(states, eid, default=None):
    try:
        return float(states[eid]["state"])
    except (KeyError, ValueError, TypeError):
        return default


def expected_floors(cfg, states, nudge, now):
    """{local entity: expected setpoint} from house mode, schedule switch and helpers."""
    indoors = next(c for c in cfg["climate"] if c["id"] == "indoors")
    sched = indoors["schedule"]
    hm = cfg["house_mode"]
    away = states.get(hm["entity"], {}).get("state") == hm["away"]
    schedule_on = states.get(sched["switch"], {}).get("state") == "on"
    if away:
        period, base = "away", num(states, sched["away"])
    elif schedule_on:
        period = "wake" if 6 <= now.hour < 23 else "sleep"
        base = num(states, sched[period])
    else:
        period, base = "off", float(indoors["heat"]["off_temperature"])
    out = {}
    for ent, helper in sched["offsets"].items():
        offset = num(states, helper, 0.0) if period != "off" else 0.0
        extra = nudge if (schedule_on and not away) else 0.0
        out[ent] = None if base is None else base + offset + extra
    return period, out


async def main(hours):
    now = dt.datetime.now().astimezone()
    last = None
    if hours is None and STATE.exists():
        last = dt.datetime.fromisoformat(json.loads(STATE.read_text())["checked_at"])
    since = now - dt.timedelta(hours=hours) if hours else (last or now - dt.timedelta(hours=24))
    cfg = yaml.safe_load((ROOT / "house_knob" / "knob.yaml").read_text())
    repo_version = yaml.safe_load((ROOT / "house_knob" / "config.yaml").read_text())["version"]
    findings = []

    def find(severity, area, text, **extra):
        findings.append({"severity": severity, "area": area, "text": text, **extra})

    headers = {"Authorization": "Bearer " + TOKEN}
    async with aiohttp.ClientSession(headers=headers, timeout=aiohttp.ClientTimeout(total=60)) as s:
        states = {x["entity_id"]: x for x in await (await s.get(URL + "/api/states")).json()}
        async with s.ws_connect(URL.replace("http", "ws", 1) + "/api/websocket", max_msg_size=0) as ws:
            await ws.receive_json()
            await ws.send_json({"type": "auth", "access_token": TOKEN})
            await ws.receive_json()
            n = 0

            async def call(kind, **kw):
                nonlocal n
                n += 1
                await ws.send_json({"id": n, "type": kind, **kw})
                while True:
                    m = await ws.receive_json()
                    if m.get("id") == n:
                        return m.get("result") if m.get("success") else {"error": m.get("error")}

            # ── the bridge and the knob ─────────────────────────────────────
            info = await call("supervisor/api", endpoint=f"/addons/{ADDON}/info", method="get")
            bridge = {"state": info.get("state"), "version": info.get("version"),
                      "repo_version": repo_version, "dry_run": (info.get("options") or {}).get("dry_run")}
            host = URL.split("//")[1].split(":")[0]
            nudge = 0.0
            try:
                health = await (await s.get(f"http://{host}:8765/healthz")).json()
                panel = await (await s.get(f"http://{host}:8765/panel/state?rev=0")).json()
                bridge.update(knobs=health.get("knobs"), ha=panel.get("ha"))
                ind = next(c for c in panel["controls"] if c["id"] == "indoors")
                bridge["indoors"] = {k: ind.get(k) for k in ("mode", "value", "primary", "warning", "available")}
                if ind.get("mode") == "heat":
                    nudge = float(ind.get("value") or 0.0)
                if not panel.get("ha"):
                    find("high", "bridge", "the bridge is not connected to Home Assistant")
                history = health.get("history")
                bridge["history"] = history
                if not history:
                    find("high", "history", "the bridge is not keeping a history")
                elif now.timestamp() - (history.get("last") or 0) > 2 * 3600:
                    find("high", "history", "the bridge has written no history for over two hours "
                                            "(Home Assistant only remembers about ten days)")
                if health.get("knobs") == 0:
                    find("low", "knob", "no knob is connected to the bridge (unplugged, off WiFi, or asleep)")
            except Exception as e:  # noqa: BLE001 - any failure here is the finding
                find("high", "bridge", f"the bridge does not answer on :8765 ({type(e).__name__})")
            if info.get("state") != "started":
                find("high", "bridge", f"add-on state is {info.get('state')}")
            if info.get("version") != repo_version:
                find("low", "bridge", f"add-on runs {info.get('version')}, repo is at {repo_version}")
            if bridge["dry_run"]:
                find("medium", "bridge", "the bridge is in dry run: the knob moves nothing")

            # ── intended vs actual: floors ──────────────────────────────────
            period, expected = expected_floors(cfg, states, nudge, now)
            floors = []
            for local, want in expected.items():
                room = local.split(".")[1].split("_local_")[0]
                cloud = f"climate.{room}"
                got = (states.get(local) or {}).get("attributes", {}).get("temperature")
                got_cloud = (states.get(cloud) or {}).get("attributes", {}).get("temperature")
                heating = (states.get(f"sensor.{room}_local_{room}_heating_state") or {}).get("state")
                floor_t = num(states, f"sensor.{room}_local_{room}_floor_temperature")
                floors.append({"room": room, "expected": want, "local": got, "cloud": got_cloud,
                               "heating": heating, "floor_temp": floor_t})
                if (states.get(local) or {}).get("state") in DOWN:
                    find("high", "floors", f"{room}: local thermostat entity is unavailable")
                elif want is not None and (got is None or abs(got - want) > 0.26):
                    find("high", "floors", f"{room}: setpoint is {got}°, should be {want}° ({period})")
                if got is not None and got_cloud is not None and abs(got - got_cloud) > 0.26:
                    find("low", "floors", f"{room}: local says {got}°, cloud says {got_cloud}°")

            # ── devices the knob controls ───────────────────────────────────
            watched = set()
            for c in cfg["climate"]:
                for mode in ("heat", "cool"):
                    for m in c[mode]["entities"]:
                        watched.add(m if isinstance(m, str) else m["entity"])
                watched.add(c["sensor"])
            watched |= {x["entity"] for x in cfg["lights"]}
            for c in cfg["covers"]:
                watched |= set(c["entities"])
            down = sorted(e for e in watched if (states.get(e) or {}).get("state") in DOWN)
            for e in down:
                find("medium", "devices", f"{e} is unavailable")

            # ── what failed since the last check ────────────────────────────
            runs = []
            for domain in ("automation", "script"):
                for t in await call("trace/list", domain=domain) or []:
                    start = dt.datetime.fromisoformat(t["timestamp"]["start"])
                    if start < since or t.get("script_execution") in ("finished", "failed_conditions",
                                                                    "failed_single", "aborted", None):
                        continue
                    full = await call("trace/get", domain=domain, item_id=t["item_id"], run_id=t["run_id"])
                    steps = [f"{p}: {st['error'][:160]}" for p, sts in (full.get("trace") or {}).items()
                             for st in sts if st.get("error")]
                    runs.append({"item": f"{domain}.{t['item_id']}", "at": start.astimezone().isoformat(timespec="minutes"),
                                 "result": t.get("script_execution"), "error": (t.get("error") or "")[:200],
                                 "steps": steps[:6]})
            for r in runs:
                find("high", "automations", f"{r['item']} failed at {r['at']}: {r['error'] or r['steps']}")

            logs = []
            for entry in await call("system_log/list") or []:
                when = dt.datetime.fromtimestamp(entry["timestamp"]).astimezone()
                if when < since or not WATCHED_LOGGERS.search(entry["name"]):
                    continue
                msg = entry["message"][0] if isinstance(entry["message"], list) else str(entry["message"])
                logs.append({"logger": entry["name"], "level": entry["level"], "count": entry.get("count", 1),
                             "last": when.isoformat(timespec="minutes"), "message": IP.sub("<ip>", msg)[:240]})
            for entry in logs:
                if entry["logger"] == "house_knob.floors":
                    find("medium", "floors", f"cloud fallback used x{entry['count']}: {entry['message']}")
                elif entry["level"] == "ERROR":
                    find("medium", "log", f"{entry['logger']} x{entry['count']}: {entry['message']}")

    report = {
        "checked_at": now.isoformat(timespec="seconds"),
        "since": since.isoformat(timespec="seconds"),
        "house_mode": states.get(cfg["house_mode"]["entity"], {}).get("state"),
        "period": period,
        "bridge": bridge,
        "floors": floors,
        "unavailable": down,
        "failed_runs": runs,
        "log": logs,
        "findings": findings,
    }
    if hours is None:
        STATE.parent.mkdir(exist_ok=True)
        STATE.write_text(json.dumps({"checked_at": report["checked_at"]}))
    print(json.dumps(report, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, help="look back this many hours instead of since the last check")
    asyncio.run(main(ap.parse_args().hours))
