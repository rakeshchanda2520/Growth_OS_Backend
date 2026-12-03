"""LangGraph orchestration. One graph serves every tenant; each run is its own checkpoint thread
(thread_id = run_id) and run rows are tenant-scoped, so a tenant can only ever resume its own runs.

  research ─► supervisor ─► [enabled plugins, depends_on order] ─► quality ─► summarize ─► review ⏸
                 ▲   (each plugin returns to supervisor)                                     │
                 └──────────────── revise (founder feedback) ◄──────────────────────────────┤
                                                              all items decided ─► finalize ─┘
"""
import logging
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from graphlib import TopologicalSorter
from typing import Callable, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, StateGraph
from langgraph.types import Command, interrupt

from . import agents, db
from .quality import DEFAULT_POLICY, gate

log = logging.getLogger("growth.graph")
BRIEF_MAX_AGE = 7 * 86400


class State(TypedDict, total=False):
    tenant_id: str
    run_id: str
    services: list[str]
    done: list[str]
    feedback: str
    cycle: str
    kit: dict
    drafts: list[dict]
    errors: dict


def context(tenant_id: str) -> dict:
    t = db.get_tenant(tenant_id)
    return {"tenant": t, "brief": (db.latest_brief(tenant_id) or {}).get("brief") or {},
            "policy": t["policy"] or DEFAULT_POLICY, "lessons": agents.lessons(tenant_id)}


def past_posts(tenant_id: str) -> list[str]:
    """Posts new drafts must not repeat: ours, plus the founder's real posts we learned the voice from."""
    ours = [i["body"] for i in db.rows("items", tenant_id, kind="post") if i["status"] in ("approved", "scheduled", "published")]
    samples = ((db.latest_brief(tenant_id) or {}).get("brief") or {}).get("voice_samples", [])
    return ours[:20] + samples


# ---- plugin registry: a service = name + depends_on + run(state, ctx) -> partial state -------
@dataclass(frozen=True)
class Plugin:
    name: str
    run: Callable[[State, dict], dict]
    depends_on: tuple = field(default=())


def run_brand(s: State, ctx: dict) -> dict:
    kit, drafts = agents.brand(ctx, ctx["tenant"]["channels"], s["cycle"], s.get("feedback", ""))
    return {"kit": kit, "drafts": drafts}


def run_content(s: State, ctx: dict) -> dict:
    t, past = ctx["tenant"], past_posts(s["tenant_id"])
    drafts = []
    for ch in t["channels"]:
        n = (t["cadence"] or {}).get(ch, {}).get("per_week", 3)
        if n:
            drafts += agents.content(ctx, ch, n, s["cycle"], s.get("feedback", ""), past)
    return {"drafts": drafts}


def run_leadgen(s: State, ctx: dict) -> dict:
    tid, settings = s["tenant_id"], ctx["tenant"]["settings"] or {}
    live = {i["lead_id"] for i in db.rows("items", tid, kind="outreach") if i["status"] not in ("rejected", "blocked")}
    leads = [l for l in db.rows("leads", tid, order="created")
             if l["stage"] == "new" or (l["stage"] == "qualified" and l["id"] not in live)]
    updates, drafts = agents.leadgen(ctx, leads[: settings.get("max_leads", 25)], settings.get("min_score", 60),
                                     s["cycle"], s.get("feedback", ""))
    for u in updates:  # scoring is analysis, not an outward action, so it is saved right away
        db.update("leads", tid, u.pop("id"), **u)
    return {"drafts": drafts}


PLUGINS = {p.name: p for p in [
    Plugin("brand", run_brand),
    Plugin("content", run_content, depends_on=("brand",)),  # brand kit shapes the posts when both are on
    Plugin("leadgen", run_leadgen),
]}


def plugin_order(services: list[str]) -> list[str]:
    graph = {n: [d for d in PLUGINS[n].depends_on if d in services] for n in services if n in PLUGINS}
    return list(TopologicalSorter(graph).static_order())


# ---- nodes ------------------------------------------------------------------------------------
def ensure_brief(tenant_id: str, force: bool = False, confirmed: int | None = None) -> dict:
    """Research Agent entry point: (re)build the Strategy Brief if forced, missing or stale.
    A scheduled refresh keeps the confirmation; a priorities change (confirmed=0) asks again."""
    latest = db.latest_brief(tenant_id)
    if latest and not force and time.time() - latest["created"] <= BRIEF_MAX_AGE:
        return latest
    brief, _ = agents.research(db.get_tenant(tenant_id)["profile"] or {})
    keep = (latest or {}).get("confirmed", 0) if confirmed is None else confirmed
    return db.insert("briefs", tenant_id, version=(latest or {}).get("version", 0) + 1, brief=brief, confirmed=keep)


def research_node(s: State) -> dict:
    """Base layer: every plugin reads the Strategy Brief."""
    ensure_brief(s["tenant_id"])
    return {}


def supervisor(s: State) -> dict:
    if s.get("cycle"):
        return {}
    ctx = context(s["tenant_id"])
    return {"cycle": agents.plan(ctx, s["services"], (ctx["tenant"]["settings"] or {}).get("goal", ""),
                                 s.get("feedback", ""))}


def route(s: State) -> str:
    return next((p for p in s["services"] if p not in s.get("done", [])), "quality")


def make_plugin_node(p: Plugin):
    def node(s: State) -> dict:
        done = s.get("done", []) + [p.name]
        try:
            out = p.run(s, context(s["tenant_id"]))
        except Exception as e:  # plugin isolation: one failing service never sinks the others
            log.exception("plugin %s failed", p.name)
            return {"done": done, "errors": {**s.get("errors", {}), p.name: f"{type(e).__name__}: {e}"}}
        return {"done": done, "drafts": s.get("drafts", []) + out.get("drafts", []), "kit": out.get("kit", s.get("kit"))}
    return node


def save_gated(tenant_id: str, draft: dict, ctx: dict, past: list[str], run_id: str | None = None) -> dict:
    """Quality-gate one draft and store it as an item (pending or blocked)."""
    g = gate(draft, ctx, past)
    item = db.insert("items", tenant_id, run_id=run_id, service=g["service"], kind=g["kind"], channel=g["channel"],
                     theme=g.get("theme", ""), body=g["body"], status=g["status"], score=g["score"], scores=g["scores"],
                     violations=g["violations"], degraded=int(g["degraded"]), lead_id=g.get("lead_id"))
    if g["status"] == "blocked":
        db.event(tenant_id, "blocked", item["id"], violations=g["violations"], body=g["body"][:300])
    elif g["scores"].get("revisions"):
        db.event(tenant_id, "revised", item["id"], revisions=g["scores"]["revisions"], feedback=g.get("feedback", ""))
    return item


def quality_node(s: State) -> dict:
    tid, ctx = s["tenant_id"], context(s["tenant_id"])
    past = past_posts(tid)
    for d in s.get("drafts", []):
        item = save_gated(tid, d, ctx, past, s["run_id"])
        if item["kind"] == "post":
            past.append(item["body"])  # repetition check also covers posts within this cycle
    return {"drafts": []}


def summarize_node(s: State) -> dict:
    tid, rid = s["tenant_id"], s["run_id"]
    items = db.rows("items", tid, run_id=rid)
    live = [i for i in items if i["status"] != "rejected"]
    summary = agents.summarize(context(tid), s.get("cycle", ""), s.get("kit"), live, s.get("errors", {}))
    stats = {k: sum(i["status"] == k for i in live) for k in ("pending", "blocked")}
    db.update("runs", tid, rid, status="awaiting_approval" if stats["pending"] else "completed", summary=summary,
              result={"cycle": s.get("cycle"), "kit": s.get("kit"), "errors": s.get("errors", {}), "stats": stats})
    return {}


def after_summary(s: State) -> str:
    return "review" if any(i["status"] == "pending" for i in db.rows("items", s["tenant_id"], run_id=s["run_id"])) else END


def review_node(s: State) -> Command:
    # HITL: pause (checkpointed) until the founder has decided every item, or asks for changes.
    decision = interrupt({"run_id": s["run_id"]})
    tid, rid = s["tenant_id"], s["run_id"]
    if decision.get("action") == "revise":
        for i in db.rows("items", tid, run_id=rid, status="pending"):
            db.update("items", tid, i["id"], status="rejected")
            db.event(tid, "superseded", i["id"])
        db.update("runs", tid, rid, status="running")
        return Command(goto="supervisor", update={"feedback": decision.get("feedback", ""), "done": [],
                                                  "cycle": "", "drafts": [], "errors": {}})
    db.update("runs", tid, rid, status="completed")
    return Command(goto=END)


def build(checkpointer):
    g = StateGraph(State)
    g.add_node("research", research_node)
    g.add_node("supervisor", supervisor)
    for p in PLUGINS.values():
        g.add_node(p.name, make_plugin_node(p))
        g.add_edge(p.name, "supervisor")
    g.add_node("quality", quality_node)
    g.add_node("summarize", summarize_node)
    g.add_node("review", review_node, destinations=("supervisor", END))
    g.set_entry_point("research")
    g.add_edge("research", "supervisor")
    g.add_conditional_edges("supervisor", route, [*PLUGINS, "quality"])
    g.add_edge("quality", "summarize")
    g.add_conditional_edges("summarize", after_summary, ["review", END])
    return g.compile(checkpointer=checkpointer)


GRAPH = build(SqliteSaver(sqlite3.connect(db.DATA_DIR / "checkpoints.db", check_same_thread=False)))

# ---- dispatch: the job queue ------------------------------------------------------------------
# ponytail: in-process thread pool. Ceiling = one API process; swap for Redis/RQ workers to scale out.
# Durability comes from the checkpointer: interrupted runs are resumed from their last step on startup.
_pool = ThreadPoolExecutor(max_workers=int(os.getenv("RUN_WORKERS", "2")))
_resume_lock = threading.Lock()


def _logged(fn, *args):
    """Background jobs must never fail silently (ThreadPoolExecutor swallows exceptions)."""
    try:
        return fn(*args)
    except Exception:
        log.exception("background job %s failed", getattr(fn, "__name__", fn))
        raise


def dispatch(fn, *args):
    if os.getenv("RUN_SYNC") == "1":  # tests: run inline
        return fn(*args)
    _pool.submit(_logged, fn, *args)


def _invoke(tenant_id: str, run_id: str, payload):
    try:
        GRAPH.invoke(payload, {"configurable": {"thread_id": run_id}})
    except Exception as e:
        log.exception("run %s failed", run_id)
        db.update("runs", tenant_id, run_id, status="failed", error=f"{type(e).__name__}: {e}")


def start(tenant_id: str, run_id: str, services: list[str]):
    _invoke(tenant_id, run_id, {"tenant_id": tenant_id, "run_id": run_id, "services": plugin_order(services),
                                "done": [], "drafts": [], "errors": {}})


def resume(tenant_id: str, run_id: str, decision: dict):
    with _resume_lock:  # two last-item approvals at once must not resume twice
        if "review" not in GRAPH.get_state({"configurable": {"thread_id": run_id}}).next:
            return
        db.update("runs", tenant_id, run_id, status="running" if decision.get("action") == "revise" else "completing")
    _invoke(tenant_id, run_id, Command(resume=decision))


def recover():
    """On startup: continue runs that were mid-flight when the process stopped."""
    for t in db.list_tenants():
        for r in db.rows("runs", t["id"], status="running") + db.rows("runs", t["id"], status="completing"):
            snap = GRAPH.get_state({"configurable": {"thread_id": r["id"]}})
            if snap.next and "review" not in snap.next:
                dispatch(_invoke, t["id"], r["id"], None)
            elif not snap.values:
                dispatch(start, t["id"], r["id"], r["services"])


def maybe_close_run(tenant_id: str, run_id: str | None):
    """Called after each item decision: once nothing in the run is pending, the HITL step is done."""
    if run_id and not db.rows("items", tenant_id, run_id=run_id, status="pending"):
        run = db.get("runs", tenant_id, run_id)
        if run and run["status"] == "awaiting_approval":
            dispatch(resume, tenant_id, run_id, {"action": "done"})


def handle_reply(tenant_id: str, lead: dict, text: str) -> dict:
    """Funnel step: a lead replied -> draft a meeting proposal through the same quality gate."""
    ctx = context(tenant_id)
    db.update("leads", tenant_id, lead["id"], stage="replied")
    db.event(tenant_id, "reply", None, lead_id=lead["id"], text=text[:500])
    return save_gated(tenant_id, agents.reply(ctx, lead, text), ctx, [])
