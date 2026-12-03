"""Autopilot. One tick per SCHEDULER_SECONDS for every tenant:
  1. approved posts -> earliest free calendar slots (cadence per channel, tenant timezone)
  2. approved DMs / meeting proposals / profile updates -> sent now (funnel stage moves)
  3. scheduled posts that are due -> published
  4. autopilot: content buffer under 7 days (or, without content, a week since the last cycle) -> new cycle,
     only once the founder has confirmed the brief and nothing is open
Every send goes through channels.publish(), which refuses anything not approved."""
import logging
import os
import threading
import time

from . import db, graph
from .channels import publish, slots

log = logging.getLogger("growth.scheduler")
BUFFER_DAYS = 7
NEXT_STAGE = {"outreach": "contacted", "meeting_proposal": "meeting_proposed"}


def _send(tid: str, item: dict, now: float):
    ext = publish(item)
    db.update("items", tid, item["id"], status="published", external_id=ext, scheduled_at=item.get("scheduled_at") or now)
    db.event(tid, "publish", item["id"], channel=item["channel"], item_kind=item["kind"], external_id=ext)
    if item.get("lead_id") and item["kind"] in NEXT_STAGE:
        db.update("leads", tid, item["lead_id"], stage=NEXT_STAGE[item["kind"]])


def tick_tenant(t: dict, now: float | None = None):
    now, tid = now or time.time(), t["id"]
    items = db.rows("items", tid, order="created")
    # 1 + 2: route approved items
    taken = {ch: {i["scheduled_at"] for i in items if i["channel"] == ch and i["kind"] == "post"
                  and i["status"] in ("scheduled", "published") and i["scheduled_at"]} for ch in t["channels"] or []}
    for it in (i for i in items if i["status"] == "approved"):
        if it["kind"] == "post":
            free = [s for s in slots((t["cadence"] or {}).get(it["channel"], {}), t["timezone"] or "UTC", now, 60)
                    if s not in taken.setdefault(it["channel"], set())]
            if free:
                taken[it["channel"]].add(free[0])
                db.update("items", tid, it["id"], status="scheduled", scheduled_at=free[0])
        else:
            _send(tid, it, now)
    # 3: publish what is due
    for it in db.rows("items", tid, status="scheduled"):
        if it["scheduled_at"] and it["scheduled_at"] <= now:
            _send(tid, it, now)
    # 4: keep a week of content queued
    if needs_cycle(t, now):
        run = db.insert("runs", tid, status="running", services=t["services"], summary="Started by autopilot")
        graph.dispatch(graph.start, tid, run["id"], t["services"])


def buffer_days(t: dict, now: float) -> float:
    future = [i["scheduled_at"] for i in db.rows("items", t["id"], status="scheduled") if i["scheduled_at"] > now]
    return (max(future) - now) / 86400 if future else 0.0


def needs_cycle(t: dict, now: float) -> bool:
    """Autopilot trigger. Content clients: keep a week of posts queued. Others: one cycle a week."""
    if not (t["settings"] or {}).get("autopilot") or not t["services"]:
        return False
    brief = db.latest_brief(t["id"])
    if not brief or not brief["confirmed"]:
        return False  # never act before the founder has confirmed who they are
    runs = db.rows("runs", t["id"])
    if any(r["status"] in ("running", "completing", "awaiting_approval") for r in runs) or \
            any(now - r["created"] < 86400 for r in runs):  # at most one autopilot cycle per day
        return False
    if "content" in t["services"]:
        if any(i["status"] in ("pending", "approved") for i in db.rows("items", t["id"], kind="post")):
            return False  # drafts are waiting on the founder; nudge, don't pile on
        return buffer_days(t, now) < BUFFER_DAYS
    return not any(now - r["created"] < 7 * 86400 for r in runs)  # brand / lead gen: weekly


def tick(now: float | None = None):
    for t in db.list_tenants():
        try:
            tick_tenant(t, now)
        except Exception:  # one tenant's problem never stops the others' calendars
            log.exception("scheduler tick failed for tenant %s", t["id"])


def start_loop():
    interval = int(os.getenv("SCHEDULER_SECONDS", "60"))

    def loop():
        while True:
            tick()
            time.sleep(interval)

    threading.Thread(target=loop, daemon=True, name="scheduler").start()
