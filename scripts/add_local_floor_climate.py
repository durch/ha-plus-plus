"""Add a LocalTuya climate entity (setpoint = DP2, tenths of a degree) to floor thermostats.

Walks the LocalTuya options flow over HA's REST API: edit device -> add entity -> climate.
The device's existing entities and settings are passed back unchanged.

    cd house_knob && set -a && . ../.envrc && set +a
    uv run python ../scripts/add_local_floor_climate.py <tuya device id> "<friendly name>"
"""
import asyncio
import os
import sys

import aiohttp

URL = os.environ["HA_URL"].rstrip("/")
HEADERS = {"Authorization": "Bearer " + os.environ["HA_TOKEN"]}
SETPOINT_DP = "2"


async def localtuya_entry(s):
    entries = await (await s.get(URL + "/api/config/config_entries/entry")).json()
    return next(e["entry_id"] for e in entries if e["domain"] == "localtuya")


def pick(field, dp):
    """The option of a DP select that names datapoint `dp` ("2 (value: 180)")."""
    return next(o[0] for o in field["options"] if o[0].split(" ")[0] == dp)


async def main(device, name):
    async with aiohttp.ClientSession(headers=HEADERS) as s:
        base = URL + "/api/config/config_entries/options/flow"
        r = await (await s.post(base, json={"handler": await localtuya_entry(s)})).json()
        flow = f"{base}/{r['flow_id']}"

        async def step(data, expect):
            r = await (await s.post(flow, json=data)).json()
            if r.get("step_id") != expect and r.get("type") != expect:
                await s.delete(flow)
                raise SystemExit(f"expected {expect}, got {r.get('type')} {r.get('step_id')} "
                                 f"{r.get('errors')} {r.get('reason')}")
            return r

        await step({"action": "edit_device"}, "edit_device")
        r = await step({"selected_device": device}, "configure_device")
        data = {}
        for f in r["data_schema"]:          # keep the device exactly as it is
            desc = f.get("description")
            if isinstance(desc, dict) and "suggested_value" in desc:
                data[f["name"]] = desc["suggested_value"]
            elif "default" in f:
                data[f["name"]] = f["default"]
        if any(e.startswith(SETPOINT_DP + ":") for e in data["entities"]):
            await s.delete(flow)
            raise SystemExit("DP2 already has an entity on this device")
        data["add_entities"] = True
        await step(data, "pick_entity_type")
        r = await step({"platform_to_add": "climate"}, "configure_entity")
        fields = {f["name"]: f for f in r["data_schema"]}
        await step({
            "id": pick(fields["id"], SETPOINT_DP),
            "friendly_name": name,
            "target_temperature_dp": pick(fields["target_temperature_dp"], SETPOINT_DP),
            "temperature_step": 0.5,
            "min_temperature_const": 5,
            "max_temperature_const": 40,
            "precision": 0.1,
            "target_precision": 0.1,
            "temperature_unit": "celsius",
        }, "pick_entity_type")
        r = await step({"platform_to_add": "climate", "no_additional_entities": True}, "create_entry")
        print("added:", name)


asyncio.run(main(sys.argv[1], sys.argv[2]))
