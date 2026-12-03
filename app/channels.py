"""Channel registry + calendar slots + the publish adapter (the approval gate's last line).
Add a channel (Threads, Bluesky, newsletter...) = one entry in CHANNELS, then its real API in publish()."""
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Channel:
    key: str
    name: str
    post_limit: int                 # max chars per post
    dm_limit: int                   # max chars for a first-touch DM / connection note
    style: str                      # house style the content agent must follow
    profile_fields: dict = field(default_factory=dict)  # field -> char limit (brand agent)
    cadence: dict = field(default_factory=dict)          # default {per_week, days[0=Mon], time}


CHANNELS = {
    "linkedin": Channel(
        "linkedin", "LinkedIn", 3000, 300,
        "Hook in line 1 (under 12 words). Short paragraphs, one idea, a concrete story or number. "
        "End with a question. Max 3 hashtags at the end. No emoji walls.",
        {"headline": 220, "about": 2600},
        {"per_week": 3, "days": [0, 2, 4], "time": "09:00"}),
    "x": Channel(
        "x", "X", 280, 1000,
        "One punchy standalone post under 280 characters. Opinionated and specific. No hashtags, no threads.",
        {"bio": 160},
        {"per_week": 5, "days": [0, 1, 2, 3, 4], "time": "12:00"}),
}


def clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rsplit(" ", 1)[0] + "…"


def limit_for(item: dict) -> int:
    """Max length for an item, by kind (profile fields have their own limits)."""
    ch = CHANNELS[item["channel"]]
    return {"post": ch.post_limit, "outreach": ch.dm_limit, "meeting_proposal": 1000,
            "profile_update": ch.profile_fields.get(item.get("theme") or "", 2600)}.get(item["kind"], ch.post_limit)


def default_cadence(channels: list[str]) -> dict:
    return {c: dict(CHANNELS[c].cadence) for c in channels}


def slots(cadence: dict, tz: str, start: float, days: int = 21) -> list[float]:
    """Epoch times of the planned posting slots for one channel over the next `days` days."""
    zone = ZoneInfo(tz)
    hh, mm = map(int, cadence.get("time", "09:00").split(":"))
    wanted = sorted(set(cadence.get("days") or range(7)))[: cadence.get("per_week", 3)]
    day0 = datetime.fromtimestamp(start, zone).replace(hour=hh, minute=mm, second=0, microsecond=0)
    out = []
    for i in range(days):
        d = day0 + timedelta(days=i)
        if d.weekday() in wanted and d.timestamp() > start:
            out.append(d.timestamp())
    return out


def publish(item: dict) -> str:
    """Send one item to its channel. Refuses anything a human has not approved.
    ponytail: stub — returns a deterministic id (idempotent per item). Real posting needs per-tenant OAuth
    (LinkedIn Community Management API / X API v2) with retries + rate limits; LinkedIn profile fields
    have no write API, so profile_update items are a hand-off to the agency team."""
    if item["status"] not in ("approved", "scheduled"):
        raise PermissionError(f"approval gate: item {item['id']} is {item['status']}")
    if item["channel"] not in CHANNELS:
        raise ValueError(f"unknown channel {item['channel']}")
    return f"{item['channel']}_{item['id'][:12]}"


if __name__ == "__main__":
    s = slots({"per_week": 3, "days": [0, 2, 4], "time": "09:00"}, "UTC", 1767225600)  # Thu 2026-01-01
    assert [datetime.fromtimestamp(t, ZoneInfo("UTC")).weekday() for t in s[:3]] == [4, 0, 2], s
    assert clip("a " * 200, 11).endswith("…") and len(clip("a " * 200, 11)) <= 11
    try:
        publish({"id": "x", "status": "pending", "channel": "x"}); raise SystemExit("gate failed")
    except PermissionError:
        pass
    print("channels ok")
