"""Keeps the house's history: Home Assistant forgets detail after about ten days.

Once a minute, every series in `record:` (an entity's state, or `entity#attribute`)
is written to SQLite if its value changed. Once an hour, and after every (re)connect,
everything is written regardless (a keyframe), so a stretch with no keyframe means
the bridge was not watching. A new database is first filled from HA's own history.

    samples(series, ts, num, txt)   ts = unix seconds (start of the minute)
                                    num = the value when it is a number, else NULL
                                    txt = the value when it is not ("Heating", "Away",
                                          "unavailable"), else NULL
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import sqlite3
import time
from pathlib import Path

log = logging.getLogger("record")
EVERY_S = 60
KEYFRAME_S = 3600
BACKFILL_DAYS = 11
GONE = "unavailable"

SCHEMA = """
CREATE TABLE IF NOT EXISTS series (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS samples (
    series INTEGER NOT NULL, ts INTEGER NOT NULL, num REAL, txt TEXT,
    PRIMARY KEY (series, ts)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def split(name: str) -> tuple[str, str | None]:
    entity, _, attr = name.partition("#")
    return entity, attr or None


def value_of(state: dict | None, attr: str | None) -> tuple[float | None, str | None]:
    """(num, txt) for one series from an HA state object (full or compressed form)."""
    if not state:
        return None, GONE
    raw = state.get("state", state.get("s"))
    if attr:
        if raw == GONE:
            return None, GONE
        raw = (state.get("attributes") or state.get("a") or {}).get(attr)
    if raw is None:
        return None, "none"
    if isinstance(raw, bool):
        return None, str(raw).lower()
    try:
        return float(raw), None
    except (TypeError, ValueError):
        return None, str(raw)[:64]


class Recorder:
    def __init__(self, path: Path, names: list[str]):
        self.names = list(dict.fromkeys(names))
        self.entities = {split(n)[0] for n in self.names}
        self.db = sqlite3.connect(path)
        self.db.executescript(SCHEMA)
        self.db.executemany("INSERT OR IGNORE INTO series (name) VALUES (?)", [(n,) for n in self.names])
        self.db.commit()
        self.ids = dict(self.db.execute("SELECT name, id FROM series"))
        self.last: dict[str, tuple] = {}
        self._keyframe_at = 0.0

    def meta(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def sample(self, states: dict[str, dict], now: float, keyframe: bool = False) -> int:
        """Write the series whose value changed (all of them on a keyframe)."""
        ts = int(now) // EVERY_S * EVERY_S
        keyframe = keyframe or now - self._keyframe_at >= KEYFRAME_S
        rows = []
        for name in self.names:
            entity, attr = split(name)
            value = value_of(states.get(entity), attr)
            if keyframe or self.last.get(name) != value:
                rows.append((self.ids[name], ts, *value))
                self.last[name] = value
        if rows:
            self.db.executemany("INSERT OR REPLACE INTO samples VALUES (?, ?, ?, ?)", rows)
            self.db.commit()
        if keyframe:
            self._keyframe_at = now
        return len(rows)

    def load_history(self, name: str, points: list[dict]) -> int:
        """Store one series from HA history (oldest first): at most one value a minute,
        only when it changed. Never overwrites what is already recorded."""
        _, attr = split(name)
        rows, previous = {}, object()
        for p in points:
            when = p.get("lu", p.get("lc"))
            if when is None:
                continue
            value = value_of(p, attr)
            ts = int(when) // EVERY_S * EVERY_S
            if value != previous or ts in rows:
                rows[ts] = value
            previous = value
        self.db.executemany("INSERT OR IGNORE INTO samples VALUES (?, ?, ?, ?)",
                            [(self.ids[name], ts, *v) for ts, v in rows.items()])
        self.db.commit()
        return len(rows)

    async def backfill(self, ha) -> None:
        """A series the database has not yet met gets what HA still remembers of it."""
        todo = [n for n in self.names if not self.meta(f"backfilled:{n}")]
        if not todo:
            return
        start = (dt.datetime.now(dt.UTC) - dt.timedelta(days=BACKFILL_DAYS)).isoformat()
        total = 0
        for name in todo:
            entity, attr = split(name)
            try:
                got = await ha._send({"type": "history/history_during_period", "start_time": start,
                                      "entity_ids": [entity], "minimal_response": False,
                                      "no_attributes": attr is None,
                                      "significant_changes_only": False}, timeout=180)
            except Exception as e:  # noqa: BLE001 - try again on the next connect
                log.warning("history of %s not loaded: %s", name, e)
                continue
            total += self.load_history(name, (got or {}).get(entity) or [])
            self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)",
                            (f"backfilled:{name}", str(int(time.time()))))
            self.db.commit()
        log.info("history: %d series filled from Home Assistant, %d values", len(todo), total)

    async def run(self, ha) -> None:
        was_connected = False
        while True:
            await ha.connected.wait()
            try:
                if not was_connected and not getattr(ha, "fake", False):
                    await self.backfill(ha)
                self.sample(ha.states, time.time(), keyframe=not was_connected)
                was_connected = True
            except Exception:   # the recorder must never take the bridge down
                log.exception("recording failed")
            await asyncio.sleep(EVERY_S - time.time() % EVERY_S)
            if not ha.connected.is_set():
                was_connected = False

    def status(self) -> dict:
        """When the last value was written and how much there is: lets a check notice a dead recorder."""
        last, rows = self.db.execute("SELECT MAX(ts), COUNT(*) FROM samples").fetchone()
        return {"last": last, "rows": rows, "series": len(self.names)}

    def copy_to(self, path: Path) -> None:
        """A consistent copy of the database, safe to hand out while recording goes on."""
        out = sqlite3.connect(path)
        with out:
            self.db.backup(out)
        out.close()
