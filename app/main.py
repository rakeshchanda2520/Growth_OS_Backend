"""Growth OS API. Two roles:
  founder -> X-API-Key: <tenant key>
  agency  -> X-Admin-Key: <ADMIN_KEY> (+ X-Tenant-Id: <id> to act on one client)
Every tenant route resolves the tenant once in `auth()` and passes its id into db.* (the isolation boundary)."""
import os
from pathlib import Path

for _line in (Path(__file__).resolve().parent.parent / ".env").read_text().splitlines() \
        if (Path(__file__).resolve().parent.parent / ".env").exists() else []:
    if "=" in _line and not _line.lstrip().startswith("#"):  # tiny .env loader; real env vars win
        _k, _v = _line.split("=", 1)
        os.environ.setdefault(_k.strip(), _v.strip())

import json  # noqa: E402
import logging  # noqa: E402
import re  # noqa: E402
import secrets  # noqa: E402
import time  # noqa: E402
from contextlib import asynccontextmanager  # noqa: E402
from dataclasses import dataclass  # noqa: E402
from typing import Literal  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException  # noqa: E402
from typing import Annotated  # noqa: E402

from pydantic import AfterValidator, BaseModel, Field, field_validator  # noqa: E402

import httpx  # noqa: E402

from . import agents, db, graph, quality, scheduler, seed, sources  # noqa: E402
from .channels import CHANNELS, default_cadence, limit_for, slots  # noqa: E402
from . import llm  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
ADMIN_KEY = os.getenv("ADMIN_KEY", "dev-admin-key")
if ADMIN_KEY == "dev-admin-key":
    logging.warning("ADMIN_KEY not set — using the insecure default 'dev-admin-key'")
# One-click demo accounts on the sign-in screen. Hands keys to anyone who opens the page: demo deployments only.
DEMO_LOGIN = os.getenv("DEMO_LOGIN", os.getenv("SEED_DEMO", "0")) == "1"
if DEMO_LOGIN:
    logging.warning("DEMO_LOGIN is on: the sign-in page offers one-click demo accounts (agency + seeded founders)")

Service = Literal["brand", "content", "leadgen"]
Stage = Literal["new", "qualified", "contacted", "replied", "meeting_proposed", "meeting", "won", "disqualified"]
FUNNEL = list(Stage.__args__)


# ---- auth -------------------------------------------------------------------------------------
@dataclass
class Ctx:
    tenant: dict
    role: Literal["founder", "agency"]

    @property
    def tid(self) -> str:
        return self.tenant["id"]


def _is_admin(key: str) -> bool:
    return bool(key) and secrets.compare_digest(key, ADMIN_KEY)


def admin(x_admin_key: str = Header("")):
    if not _is_admin(x_admin_key):
        raise HTTPException(401, "agency admin key required")


def auth(x_api_key: str = Header(""), x_admin_key: str = Header(""), x_tenant_id: str = Header("")) -> Ctx:
    if x_api_key and (t := db.tenant_by_key(x_api_key)):
        return Ctx(t, "founder")
    if _is_admin(x_admin_key) and x_tenant_id and (t := db.get_tenant(x_tenant_id)):
        return Ctx(t, "agency")
    raise HTTPException(401, "valid X-API-Key, or X-Admin-Key + X-Tenant-Id, required")


def agency(c: Ctx = Depends(auth)) -> Ctx:
    if c.role != "agency":
        raise HTTPException(403, "agency only")
    return c


# ---- schemas (trust boundary) -----------------------------------------------------------------
def _channels(v: list[str]) -> list[str]:
    bad = set(v) - CHANNELS.keys()
    if bad:
        raise ValueError(f"unknown channels {sorted(bad)}; available {sorted(CHANNELS)}")
    return list(dict.fromkeys(v))


def _tz(v: str) -> str:
    try:
        ZoneInfo(v)
    except Exception:
        raise ValueError(f"unknown timezone {v!r}")
    return v


Channels = Annotated[list[str], Field(min_length=1), AfterValidator(_channels)]
ChannelKey = Annotated[str, AfterValidator(lambda v: _channels([v])[0])]
TZ = Annotated[str, AfterValidator(_tz)]


class TenantIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    services: list[Service] = Field(min_length=1)
    channels: Channels = ["linkedin", "x"]
    timezone: TZ = "UTC"


class CadenceIn(BaseModel):
    per_week: int = Field(ge=0, le=7)
    days: list[int] = Field(min_length=1)
    time: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")

    @field_validator("days")
    @classmethod
    def weekdays(cls, v):
        if any(d not in range(7) for d in v):
            raise ValueError("days are 0 (Mon) .. 6 (Sun)")
        return sorted(set(v))


class SettingsIn(BaseModel):
    services: list[Service] = Field(min_length=1)
    channels: Channels
    cadence: dict[str, CadenceIn] = {}
    timezone: TZ = "UTC"
    goal: str = Field("", max_length=1000)
    min_score: int = Field(60, ge=0, le=100)
    max_leads: int = Field(25, ge=1, le=200)
    autopilot: bool = False


class OnboardingIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    company: str = Field(min_length=1, max_length=120)
    bio: str = Field(min_length=1, max_length=2000)
    profile_url: str = Field(max_length=300)
    profile_text: str = Field("", max_length=8000)
    posts: list[str] = Field(default_factory=list, max_length=30)
    priorities: str = Field("", max_length=2000)
    target_customers: str = Field("", max_length=2000)

    @field_validator("profile_url")
    @classmethod
    def http_url(cls, v):
        if not re.match(r"^https?://[^\s/]+\.[^\s]+$", v.strip()):
            raise ValueError("must be a LinkedIn, X or website link (http/https)")
        return v.strip()


class LinkIn(BaseModel):
    url: str = Field(min_length=8, max_length=500)


class QuickClientIn(BaseModel):
    """New client in one step: their link + what they bought. Everything else is automatic."""
    link: str = Field(min_length=8, max_length=500)
    name: str = Field("", max_length=80)  # only needed when the link can't be read
    services: list[Service] = Field(min_length=1)
    channels: Channels = ["linkedin", "x"]
    timezone: TZ = "UTC"


class LLMIn(BaseModel):
    provider: Literal["ollama", "openrouter", "mock"]
    model: str = Field("", max_length=200)
    ollama_url: str = Field("http://localhost:11434", max_length=300, pattern=r"^https?://\S+$")
    openrouter_key: str = Field("", max_length=300)  # empty = keep the saved key
    clear_key: bool = False
    judge_provider: Literal["", "ollama", "openrouter", "mock"] = ""
    judge_model: str = Field("", max_length=200)


class BriefIn(BaseModel):
    priorities: str = Field(min_length=1, max_length=2000)


class RulesIn(BaseModel):
    no_promotional: bool = True
    no_competitor_mentions: bool = True
    max_hashtags: int = Field(3, ge=0, le=10)
    no_emojis: bool = False


class PolicyIn(BaseModel):
    deny_terms: list[str] = Field(default_factory=list, max_length=200)
    deny_patterns: list[str] = Field(default_factory=list, max_length=50)
    allow_topics: list[str] = Field(default_factory=list, max_length=50)
    rules: RulesIn = RulesIn()

    @field_validator("deny_patterns")
    @classmethod
    def regexes(cls, v):
        for p in v:
            try:
                re.compile(p)
            except re.error as e:
                raise ValueError(f"bad regex {p!r}: {e}")
        return v


class LeadIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    title: str = Field("", max_length=200)
    company: str = Field("", max_length=200)
    industry: str = Field("", max_length=120)
    channel: ChannelKey = "linkedin"
    handle: str = Field("", max_length=300)
    notes: str = Field("", max_length=2000)


class StageIn(BaseModel):
    stage: Stage


class ReplyIn(BaseModel):
    text: str = Field("Thanks for reaching out, this is relevant for us. Tell me more?", min_length=1, max_length=2000)


class DecisionIn(BaseModel):
    action: Literal["approve", "edit", "reject"]
    body: str = Field("", max_length=5000)
    reason: str = Field("", max_length=1000)


class ReviseIn(BaseModel):
    feedback: str = Field(min_length=1, max_length=4000)


class RunIn(BaseModel):
    services: list[Service] | None = None


# ---- app --------------------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(_):
    if os.getenv("SEED_DEMO") == "1":
        seed.seed()
    graph.recover()
    if os.getenv("SCHEDULER", "1") == "1":
        scheduler.start_loop()
    yield


app = FastAPI(title="Growth OS", version="1.0", lifespan=lifespan)
api = APIRouter(prefix="/api")


@api.get("/demo")
def demo_accounts():
    """Demo sign-in: the agency plus the seeded founders (their keys live in data/demo_keys.json)."""
    if not DEMO_LOGIN:
        return {"enabled": False, "accounts": []}
    f = db.DATA_DIR / "demo_keys.json"
    keys = json.loads(f.read_text()) if f.exists() else {}
    accounts = [{"role": "agency", "name": "Agency team", "about": "All clients, setup, AI model", "key": ADMIN_KEY}]
    for name, key in keys.items():
        t = db.tenant_by_key(key)
        if t:
            company = (t["profile"] or {}).get("company", "")
            accounts.append({"role": "founder", "name": t["name"], "key": key,
                             "about": " · ".join(filter(None, [company, ", ".join(s.capitalize() for s in t["services"] or [])]))})
    return {"enabled": True, "accounts": accounts}


@api.get("/meta")
def meta():
    return {"services": agents.SERVICES, "funnel": FUNNEL,
            "channels": {k: {"name": c.name, "post_limit": c.post_limit, "cadence": c.cadence} for k, c in CHANNELS.items()},
            "llm": llm.describe()}


# agency: AI model settings (the OpenRouter key is write-only: never returned, only a hint)
def _llm_view() -> dict:
    cfg = llm.config()
    key = cfg["openrouter_key"]
    return {**{k: cfg[k] for k in ("provider", "model", "ollama_url", "judge_provider", "judge_model")},
            "openrouter_key_set": bool(key), "openrouter_key_hint": f"…{key[-4:]}" if len(key) > 8 else "",
            "verified": db.get_setting("llm_verified"), "active": llm.describe(cfg),
            "ollama_models": llm.ollama_models(cfg["ollama_url"]), "defaults": llm.DEFAULT_MODEL}


@api.get("/admin/llm", dependencies=[Depends(admin)])
def get_llm_settings():
    return _llm_view()


@api.get("/admin/llm/openrouter-models", dependencies=[Depends(admin)])
def openrouter_models():
    return llm.openrouter_models()


@api.put("/admin/llm", dependencies=[Depends(admin)])
def put_llm_settings(body: LLMIn):
    saved = db.get_setting("llm") or {}
    new = body.model_dump(exclude={"openrouter_key", "clear_key"})
    new["openrouter_key"] = "" if body.clear_key else (body.openrouter_key.strip() or saved.get("openrouter_key", ""))
    if new["provider"] == "openrouter" and not (new["openrouter_key"] or os.getenv("OPENROUTER_API_KEY")):
        raise HTTPException(422, "OpenRouter needs an API key")
    db.set_setting("llm", new)
    db.set_setting("llm_verified", None)  # a changed model must be re-tested
    return _llm_view()


@api.post("/admin/llm/test", dependencies=[Depends(admin)])
def test_llm():
    """Send one tiny prompt through the saved writer and judge models."""
    out = {}
    for role in ("writer", "judge"):
        t0 = time.time()
        try:
            data, ok = llm.ask_json("Reply with one JSON object only.", 'Return {"ok": true, "word": "<one word for a sunrise>"}',
                                    {"ok": False}, role=role)
            out[role] = {"ok": bool(ok and data.get("ok")), "ms": round((time.time() - t0) * 1000), "sample": str(data.get("word", ""))[:40],
                         "error": "" if ok else "The model answered, but not with valid JSON. Try a larger model."}
        except Exception as e:  # report any provider failure to the operator, without the key
            out[role] = {"ok": False, "ms": round((time.time() - t0) * 1000), "sample": "", "error": str(e)[:300]}
    if out["writer"]["ok"] and out["judge"]["ok"]:
        db.set_setting("llm_verified", {"at": time.time(), **llm.describe()})
    return out


# agency: clients
def _new_tenant(name, services, channels, timezone):
    return db.create_tenant(name, services=services, channels=channels, timezone=timezone,
                            cadence=default_cadence(channels), policy=quality.DEFAULT_POLICY,
                            settings={"goal": "", "min_score": 60, "max_leads": 25, "autopilot": True}, profile={})


@api.post("/admin/tenants", dependencies=[Depends(admin)])
def create_tenant(body: TenantIn):
    t, key = _new_tenant(body.name, body.services, body.channels, body.timezone)
    return {**t, "api_key": key}


@api.post("/admin/tenants/{tenant_id}/reset-key", dependencies=[Depends(admin)])
def reset_founder_key(tenant_id: str):
    """Lost or leaked founder key: issue a new one (shown once) and revoke the old one immediately."""
    if not db.get_tenant(tenant_id):
        raise HTTPException(404)
    key = db.reset_key(tenant_id)
    db.event(tenant_id, "key_reset", None, by="agency")
    return {"api_key": key}


@api.post("/admin/clients", dependencies=[Depends(admin)])
def quick_client(body: QuickClientIn):
    """One-step onboarding: read their link, create the client, research the Strategy Brief in the background.
    Autopilot is on; it starts producing as soon as the founder confirms the brief."""
    try:
        info = sources.read_link(body.link)
    except (ValueError, httpx.HTTPError) as e:
        info = {**sources.parse(body.link, 0, ""), "blocked": True, "note": str(e)}
    profile = sources.to_profile(info) if not info["blocked"] else {"profile_url": body.link, "posts": [], "profile_text": ""}
    name = body.name.strip() or profile.get("name", "")
    if not name:
        raise HTTPException(422, {"needs_name": True, "message": f"{info['note'] or 'We could not read that link.'} "
                                                                 "Add the founder's or brand's name to continue."})
    profile = {**profile, "name": name, "company": profile.get("company") or name, "bio": profile.get("bio", ""),
               "source": {"kind": info["source"], "url": info["url"], "blocked": info["blocked"],
                          "posts_found": len(info.get("posts", [])), "read_at": time.time()}}
    t, key = _new_tenant(name, body.services, body.channels, body.timezone)
    db.update_tenant(t["id"], profile=profile)
    graph.dispatch(graph.ensure_brief, t["id"], True, 0)  # Research Agent, in the background
    return {**db.get_tenant(t["id"]), "api_key": key, "read": {"source": info["source"], "blocked": info["blocked"],
                                                               "note": info["note"], "posts": len(info.get("posts", []))}}


@api.get("/admin/setup-status", dependencies=[Depends(admin)])
def setup_status():
    """Agency getting-started checklist, derived from real state."""
    tenants = db.list_tenants()
    briefs = [db.latest_brief(t["id"]) for t in tenants]
    shipped = any(db.rows("items", t["id"], status=s) for t in tenants for s in ("scheduled", "published"))
    return {"model": bool(db.get_setting("llm_verified")), "client": bool(tenants),
            "brief": any(b and b["confirmed"] for b in briefs), "shipped": shipped}


@api.get("/admin/tenants", dependencies=[Depends(admin)])
def list_tenants():
    return db.list_tenants()


@api.get("/admin/overview", dependencies=[Depends(admin)])
def overview():
    now, out = time.time(), []
    for t in db.list_tenants():
        items, leads, runs = db.rows("items", t["id"]), db.rows("leads", t["id"]), db.rows("runs", t["id"])
        brief = db.latest_brief(t["id"])
        out.append({
            "id": t["id"], "name": t["name"], "company": (t["profile"] or {}).get("company", ""),
            "services": t["services"], "channels": t["channels"],
            "onboarded": bool(t["profile"]), "brief_confirmed": bool(brief and brief["confirmed"]),
            "items": {s: sum(i["status"] == s for i in items) for s in ("pending", "blocked", "scheduled", "published")},
            "leads": {s: sum(l["stage"] == s for l in leads) for s in FUNNEL},
            "cadence_health": _cadence(t, items, now)["health"],
            "last_run": runs[0]["status"] if runs else None,
        })
    return out


@api.get("/me")
def me(c: Ctx = Depends(auth)):
    return {**c.tenant, "role": c.role}


@api.put("/settings")
def put_settings(body: SettingsIn, c: Ctx = Depends(agency)):
    cadence = {**default_cadence(body.channels), **{k: v.model_dump() for k, v in body.cadence.items() if k in body.channels}}
    db.update_tenant(c.tid, services=body.services, channels=body.channels, cadence=cadence, timezone=body.timezone,
                     settings={k: getattr(body, k) for k in ("goal", "min_score", "max_leads", "autopilot")})
    return db.get_tenant(c.tid)


# onboarding + Strategy Brief (Research Agent)
def _read(url: str) -> dict:
    try:
        return sources.read_link(url)
    except ValueError as e:
        raise HTTPException(422, str(e))
    except httpx.HTTPError as e:
        raise HTTPException(422, f"Couldn't open that link ({type(e).__name__}). Check it, or paste the text instead.")


@api.post("/sources/preview")
def preview_link(body: LinkIn, c: Ctx = Depends(auth)):
    """Read a public LinkedIn / X / website link and return onboarding fields to autofill (the user confirms)."""
    info = _read(body.url)
    return {"blocked": info["blocked"], "note": info["note"], "source": info["source"],
            "found": {"posts": len(info["posts"]), "industry": info["industry"], "size": info["size"],
                      "website": info["website"], "headline": info["headline"]},
            "profile": sources.to_profile(info)}


@api.post("/onboarding")
def onboarding(body: OnboardingIn, c: Ctx = Depends(auth)):
    profile = body.model_dump()
    source = {"kind": "onboarding form", "url": body.profile_url}
    if not body.profile_text and not body.posts:  # nothing pasted: the Research Agent reads the link itself
        try:
            info = sources.read_link(body.profile_url)
            if not info["blocked"]:
                read = sources.to_profile(info)
                profile.update(profile_text=read["profile_text"], posts=read["posts"])
            source = {"kind": info["source"], "url": info["url"], "blocked": info["blocked"], "posts_found": len(info["posts"])}
        except (ValueError, httpx.HTTPError):
            source["error"] = "link could not be read"
    elif body.posts:
        source["kind"] = "link preview" if body.profile_text else "pasted posts"
    profile["source"] = {**source, "read_at": time.time()}
    db.update_tenant(c.tid, profile=profile)
    return graph.ensure_brief(c.tid, force=True, confirmed=0)


@api.get("/brief")
def get_brief(c: Ctx = Depends(auth)):
    return db.latest_brief(c.tid)


@api.put("/brief")
def edit_priorities(body: BriefIn, c: Ctx = Depends(auth)):
    profile = c.tenant["profile"] or {}
    if not profile:
        raise HTTPException(400, "onboard first")
    db.update_tenant(c.tid, profile={**profile, "priorities": body.priorities})
    return graph.ensure_brief(c.tid, force=True, confirmed=0)


@api.post("/brief/confirm")
def confirm_brief(c: Ctx = Depends(auth)):
    b = db.latest_brief(c.tid)
    if not b:
        raise HTTPException(400, "no brief yet")
    db.update("briefs", c.tid, b["id"], confirmed=1)
    return {**b, "confirmed": 1}


# guardrails
@api.get("/policy")
def get_policy(c: Ctx = Depends(auth)):
    return c.tenant["policy"] or quality.DEFAULT_POLICY


@api.put("/policy")
def put_policy(body: PolicyIn, c: Ctx = Depends(auth)):
    current = c.tenant["policy"] or quality.DEFAULT_POLICY
    if c.role == "founder":  # founders may only add deny terms; the agency owns the rest
        new = {**current, "deny_terms": current.get("deny_terms", []) + body.deny_terms}
    else:
        new = body.model_dump()
    policy = quality.validate_policy(new)
    db.update_tenant(c.tid, policy=policy)
    # re-check every pending draft against the new policy
    competitors = ((db.latest_brief(c.tid) or {}).get("brief") or {}).get("competitors", [])
    blocked = 0
    for it in db.rows("items", c.tid, status="pending"):
        v = quality.guardrails(it["body"], it["kind"], limit_for(it), policy, competitors, [])
        if v:
            blocked += 1
            db.update("items", c.tid, it["id"], status="blocked", violations=v)
            db.event(c.tid, "blocked", it["id"], violations=v, reason="policy change")
            graph.maybe_close_run(c.tid, it["run_id"])
    return {"policy": policy, "rechecked_blocked": blocked}


# orchestration
@api.post("/runs")
def start_run(body: RunIn | None = None, c: Ctx = Depends(agency)):
    if not c.tenant["profile"]:
        raise HTTPException(400, "onboard the client first")
    if any(r["status"] in ("running", "completing") for r in db.rows("runs", c.tid)):
        raise HTTPException(409, "a cycle is already running")
    services = (body and body.services) or c.tenant["services"]
    run = db.insert("runs", c.tid, status="running", services=services)
    graph.dispatch(graph.start, c.tid, run["id"], services)
    return db.get("runs", c.tid, run["id"])


@api.get("/runs")
def list_runs(c: Ctx = Depends(auth)):
    return db.rows("runs", c.tid)


@api.get("/runs/{run_id}")
def get_run(run_id: str, c: Ctx = Depends(auth)):
    run = db.get("runs", c.tid, run_id)  # tenant-scoped: other tenants' runs are 404
    if not run:
        raise HTTPException(404)
    return {**run, "items": db.rows("items", c.tid, run_id=run_id)}


@api.post("/runs/{run_id}/revise")
def revise(run_id: str, body: ReviseIn, c: Ctx = Depends(auth)):
    run = db.get("runs", c.tid, run_id)
    if not run:
        raise HTTPException(404)
    if run["status"] != "awaiting_approval":
        raise HTTPException(409, f"run is {run['status']}")
    db.update("runs", c.tid, run_id, status="running")
    graph.dispatch(graph.resume, c.tid, run_id, {"action": "revise", "feedback": body.feedback})
    return {"ok": True}


# HITL approval inbox
@api.get("/items")
def list_items(status: str = "", service: str = "", c: Ctx = Depends(auth)):
    where = {k: v for k, v in (("status", status), ("service", service)) if v}
    return db.rows("items", c.tid, **where)


@api.post("/items/{item_id}/decision")
def decide(item_id: str, body: DecisionIn, c: Ctx = Depends(auth)):
    it = db.get("items", c.tid, item_id)
    if not it:
        raise HTTPException(404)
    if it["status"] != "pending":
        raise HTTPException(409, f"item is {it['status']}")
    if body.action == "edit":
        brief = (db.latest_brief(c.tid) or {}).get("brief") or {}
        v = quality.guardrails(body.body, it["kind"], limit_for(it), c.tenant["policy"] or quality.DEFAULT_POLICY,
                               brief.get("competitors", []), [])
        if v:  # even the founder's own edit can't put a policy violation on the calendar
            raise HTTPException(422, {"violations": v})
        db.update("items", c.tid, item_id, body=body.body, status="approved")
        db.event(c.tid, "edit", item_id, before=it["body"], after=body.body, by=c.role)
    elif body.action == "approve":
        db.update("items", c.tid, item_id, status="approved")
        db.event(c.tid, "approve", item_id, by=c.role)
    else:
        db.update("items", c.tid, item_id, status="rejected")
        db.event(c.tid, "reject", item_id, body=it["body"], reason=body.reason, by=c.role)
    graph.maybe_close_run(c.tid, it["run_id"])
    return db.get("items", c.tid, item_id)


@api.post("/items/approve-all")
def approve_all(c: Ctx = Depends(auth)):
    pending = db.rows("items", c.tid, status="pending")
    for it in pending:
        db.update("items", c.tid, it["id"], status="approved")
        db.event(c.tid, "approve", it["id"], by=c.role, batch=True)
    for run_id in {it["run_id"] for it in pending}:
        graph.maybe_close_run(c.tid, run_id)
    return {"approved": len(pending)}


@api.get("/services/{service}")
def service_output(service: Service, c: Ctx = Depends(auth)):
    out = {"items": db.rows("items", c.tid, service=service)}
    if service == "brand":
        run = next((r for r in db.rows("runs", c.tid) if (r["result"] or {}).get("kit")), None)
        out["kit"] = run["result"]["kit"] if run else None
    if service == "leadgen":
        out["leads"] = db.rows("leads", c.tid, order="score DESC")
    return out


# calendar + cadence
def _cadence(t: dict, items: list[dict], now: float) -> dict:
    week = now + 7 * 86400
    plan = {ch: (t["cadence"] or {}).get(ch, {}).get("per_week", 0) for ch in t["channels"] or []}
    sched = {ch: sum(1 for i in items if i["channel"] == ch and i["kind"] == "post" and i["status"] == "scheduled"
                     and now < (i["scheduled_at"] or 0) <= week) for ch in plan}
    planned = sum(plan.values())
    due = [i for i in items if i["kind"] == "post" and i["status"] in ("scheduled", "published")
           and (i["scheduled_at"] or now + 1) <= now]
    return {"plan": plan, "scheduled_next_7d": sched,
            "health": round(100 * min(1, sum(sched.values()) / planned)) if planned else None,
            "adherence": round(100 * sum(i["status"] == "published" for i in due) / len(due)) if due else None,
            "buffer_days": round(scheduler.buffer_days(t, now), 1)}


@api.get("/calendar")
def calendar(c: Ctx = Depends(auth)):
    now = time.time()
    items = db.rows("items", c.tid, kind="post")
    by_slot = {(i["channel"], i["scheduled_at"]): i for i in items if i["scheduled_at"]}
    out = []
    for ch in c.tenant["channels"] or []:
        start = max(now - 7 * 86400, c.tenant["created"])  # no "missed" slots from before the client joined
        for s in slots((c.tenant["cadence"] or {}).get(ch, {}), c.tenant["timezone"] or "UTC", start, 21):
            it = by_slot.get((ch, s))
            out.append({"channel": ch, "at": s, "status": it["status"] if it else ("missed" if s < now else "open"),
                        "item": it})
    return {"timezone": c.tenant["timezone"], "slots": sorted(out, key=lambda x: x["at"]), **_cadence(c.tenant, items, now)}


# lead gen
@api.post("/leads")
def import_leads(body: list[LeadIn], c: Ctx = Depends(auth)):
    if len(body) > 500:
        raise HTTPException(413, "max 500 leads per import")
    return [db.insert("leads", c.tid, **l.model_dump(), stage="new") for l in body]


@api.get("/leads")
def list_leads(c: Ctx = Depends(auth)):
    return db.rows("leads", c.tid, order="score DESC")


@api.patch("/leads/{lead_id}")
def move_lead(lead_id: str, body: StageIn, c: Ctx = Depends(agency)):
    if not db.get("leads", c.tid, lead_id):
        raise HTTPException(404)
    db.update("leads", c.tid, lead_id, stage=body.stage)
    return db.get("leads", c.tid, lead_id)


@api.post("/leads/{lead_id}/reply")
def lead_replied(lead_id: str, body: ReplyIn, c: Ctx = Depends(auth)):
    lead = db.get("leads", c.tid, lead_id)
    if not lead:
        raise HTTPException(404)
    if lead["stage"] not in ("contacted", "meeting_proposed"):
        raise HTTPException(409, f"lead is {lead['stage']}; only contacted leads can reply")
    return graph.handle_reply(c.tid, lead, body.text)


# results
@api.get("/metrics")
def metrics(c: Ctx = Depends(auth)):
    items, events, leads = db.rows("items", c.tid), db.rows("events", c.tid), db.rows("leads", c.tid)
    count = {k: sum(e["kind"] == k for e in events) for k in ("approve", "edit", "reject", "blocked", "publish")}
    decided = count["approve"] + count["edit"] + count["reject"]
    generated = len(items)
    funnel = {s: sum(l["stage"] == s for l in leads) for s in FUNNEL}
    reached = sum(funnel[s] for s in ("contacted", "replied", "meeting_proposed", "meeting", "won"))
    replied = sum(funnel[s] for s in ("replied", "meeting_proposed", "meeting", "won"))
    pct = lambda a, b: round(100 * a / b) if b else None  # noqa: E731
    scored = [i["score"] for i in items if i["score"] is not None]
    return {
        "funnel": funnel,
        "rates": {"approval": pct(count["approve"] + count["edit"], decided), "edit": pct(count["edit"], decided),
                  "reject": pct(count["reject"], decided), "block": pct(count["blocked"], generated),
                  "degraded": pct(sum(bool(i["degraded"]) for i in items), len(items)),
                  "reply": pct(replied, reached), "meeting": pct(sum(funnel[s] for s in ("meeting", "won")), reached)},
        "counts": {**count, "generated": generated, "published": sum(i["status"] == "published" for i in items)},
        "avg_quality": round(sum(scored) / len(scored), 1) if scored else None,
        "cadence": _cadence(c.tenant, items, time.time()),
    }


@api.get("/events")
def events(c: Ctx = Depends(auth)):
    return db.rows("events", c.tid)[:200]


@api.post("/evals")
def run_eval(c: Ctx = Depends(agency)):
    if not db.latest_brief(c.tid):
        raise HTTPException(400, "no Strategy Brief yet")
    graph.dispatch(quality.run_eval_job, c.tid)
    return {"started": True}


@api.get("/evals")
def get_eval(c: Ctx = Depends(auth)):
    return quality.latest_eval(c.tid)


app.include_router(api)
