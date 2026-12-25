"""Scheduler: checks each active watch on its interval and alerts on openings/changes."""
from __future__ import annotations

import asyncio
import html
import logging
import random
from datetime import datetime, timedelta, timezone

from . import bms as bms_mod
from . import pvr as pvr_mod
from . import db, messages, notify, parse

log = logging.getLogger("monitor")
MIN_INTERVAL = 60
client = bms_mod.Bms()
pvr_client = pvr_mod.Pvr()


def next_delay(interval_sec: int, jitter_sec: int) -> float:
    """Seconds until the next check: the interval ± a random jitter, never below MIN_INTERVAL.

    e.g. 180 s ± 30 s → anywhere in 150–210 s, different every time."""
    base = max(MIN_INTERVAL, int(interval_sec))
    j = max(0, min(int(jitter_sec), base // 2))
    return max(MIN_INTERVAL, base + random.uniform(-j, j))


def is_due(w: dict) -> bool:
    if not w["active"]:
        return False
    now = datetime.now(timezone.utc)
    if w.get("next_check"):
        return now >= datetime.fromisoformat(w["next_check"])
    if not w["last_checked"]:
        return True
    last = datetime.fromisoformat(w["last_checked"])
    return (now - last).total_seconds() >= max(MIN_INTERVAL, int(w["interval_sec"]))


def compose_alert(w: dict, r: bms_mod.CheckResult, changes: list[dict], first_open: bool) -> tuple[str, str, str]:
    """(title, telegram html, plain text). See app/messages.py for the layout."""
    return messages.alert(w, r, changes, first_open)


_locks: dict[int, asyncio.Lock] = {}


async def run_check(w: dict) -> dict:
    lock = _locks.setdefault(w["id"], asyncio.Lock())
    async with lock:
        fresh = db.get_watch(w["id"])
        if not fresh:
            return {}
        return await _run_check(fresh)


def is_checking(wid: int) -> bool:
    lock = _locks.get(wid)
    return bool(lock and lock.locked())


async def _run_check(w: dict) -> dict:
    s = db.get_settings()
    notify.broadcast("checking", {"watch_id": w["id"]})
    if str(w["event_code"]).startswith("PVR"):
        r = await pvr_mod.check(
            pvr_client, event_code=w["event_code"], city=w["city"], slug=w["slug"], theatre=w["theatre"],
            dates=w["dates"], periods=w["periods"], max_dates=int(s.get("max_dates") or 10),
        )
    else:
        r = await bms_mod.check(
            client, event_code=w["event_code"], city=w["city"], slug=w["slug"], theatre=w["theatre"],
            dates=w["dates"], periods=w["periods"], region=w["region"],
            max_dates=int(s.get("max_dates") or 10), browser_fallback=s.get("browser_fallback", "1") == "1",
            headless=s.get("headless", "1") == "1",
        )
    prev_status, old_state = w["status"], w["state"]
    updates: dict = {"status": r.status, "status_detail": r.detail, "last_checked": db.now_iso(),
                     "checks": w["checks"] + 1}
    delay = next_delay(w["interval_sec"], int(s.get("jitter_sec") or 0))
    updates["next_check"] = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat(timespec="seconds")
    result = {k: v for k, v in r.__dict__.items() if k != "state"}
    updates["last_result"] = result
    if r.movie_name and (w["title"] in (w["event_code"], "Movie", "PVR Seat Layout") or w["title"].startswith(("ET", "PVR"))):
        updates["title"] = r.movie_name

    if r.status != prev_status:
        level = {"open": "success", "blocked": "warning", "error": "error"}.get(r.status, "info")
        db.log_event(w["id"], level, f"{w['title']}: {prev_status} → {r.status}. {r.detail}")

    if r.status in ("open", "not_open"):
        # dates still open but not fetched this time (scan limit): keep what we knew, so their shows
        # don't vanish now and come back later as false "new show" alerts
        still_open = {d["date_code"] for d in r.dates if d["status"] == "BOOKABLE"}
        for k, v in (old_state.get("shows") or {}).items():
            if v.get("date") in still_open and v.get("date") not in set(r.scanned):
                r.state.setdefault("shows", {}).setdefault(k, v)
        changes = parse.detect_change_items(old_state, r.state)
        first_open = r.status == "open" and not old_state.get("shows")
        if first_open or (changes and r.status == "open"):
            title, body_html, body_plain = compose_alert(w, r, changes, first_open)
            out = await notify.send_all(title, body_html, body_plain, r.booking_url)
            updates["alerts_sent"] = w["alerts_sent"] + 1
            db.log_event(w["id"], "alert", f"{title}\n{body_plain}\n→ delivery: {out}")
        updates["state"] = r.state

    db.update_watch(w["id"], **updates)
    w2 = db.get_watch(w["id"]) or {}
    notify.broadcast("watch", {"watch": w2})
    return w2


async def loop() -> None:
    await asyncio.sleep(2)
    while True:
        try:
            for w in db.list_watches():
                if is_due(w) and not is_checking(w["id"]):
                    await run_check(w)
                    await asyncio.sleep(random.uniform(2, 6))  # spread requests out
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("monitor loop error")
        await asyncio.sleep(5)
