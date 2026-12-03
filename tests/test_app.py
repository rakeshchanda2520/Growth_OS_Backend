"""Offline end-to-end test (mock LLM): guardrails, onboarding, plugins, quality gate, HITL revise/approve,
scheduler + approval gate, outbound funnel, eval harness, tenant isolation.  Run: python -m pytest -q"""
import os
import sys
import tempfile
import time

os.environ.update(LLM_PROVIDER="mock", GROWTH_DATA=tempfile.mkdtemp(), ADMIN_KEY="test-admin",
                  RUN_SYNC="1", SCHEDULER="0", SEED_DEMO="0")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import agents, channels, db, quality, scheduler, sources  # noqa: E402
from app.main import app  # noqa: E402

# onboarding reads the founder's link; keep the suite offline with a canned "blocked" answer
sources.read_link = lambda url, **k: sources.parse(url, 999, "")

c = TestClient(app)
ADMIN = {"X-Admin-Key": "test-admin"}
ONBOARD = {"name": "Alex Doe", "company": "Demo Labs", "bio": "Founder of Demo Labs, dev tools.",
           "profile_url": "https://www.linkedin.com/in/demo-alex", "priorities": "Developer productivity\nHiring",
           "target_customers": "CTO, VP Engineering at SaaS companies"}


def new_tenant(name, services):
    r = c.post("/api/admin/tenants", json={"name": name, "services": services}, headers=ADMIN)
    assert r.status_code == 200, r.text
    return {"X-API-Key": r.json()["api_key"]}, {**ADMIN, "X-Tenant-Id": r.json()["id"]}


def test_guardrails():
    p = quality.validate_policy({"deny_terms": ["crypto"], "deny_patterns": [r"\b\d+% off\b"],
                                 "rules": {"max_hashtags": 1, "no_emojis": True}})
    v = quality.guardrails("Crypto is 50% off! Let's delve in 🚀 #a #b, unlike Acme", "post", 280, p, ["Acme"], [])
    assert {"denied term: crypto", "more than 1 hashtags", "contains emojis", "AI cliché: delve",
            "mentions competitor: Acme"} <= set(v) and any("pattern" in x for x in v), v
    fixed = quality.sanitize("Crypto is 50% off! Let's delve in 🚀 #a #b, unlike Acme", p, ["Acme"], 280)
    assert quality.guardrails(fixed, "post", 280, p, ["Acme"], []) == [], fixed
    assert quality.guardrails("same old post", "post", 280, p, [], ["Same old post!"]) == ["too similar to a past post"]
    with pytest.raises(PermissionError):  # approval gate
        channels.publish({"id": "1", "status": "pending", "channel": "x"})


def test_full_flow_and_isolation():
    founder, ag = new_tenant("Alex", ["brand", "content", "leadgen"])
    founder_b, ag_b = new_tenant("Blair", ["leadgen"])
    assert c.post("/api/admin/tenants", json={"name": "x", "services": ["content"]}).status_code == 401
    assert c.post("/api/admin/tenants", json={"name": "x", "services": ["seo"]}, headers=ADMIN).status_code == 422

    # lean onboarding -> Research Agent -> brief; edit priorities -> v2; confirm
    assert c.post("/api/onboarding", headers=founder, json={**ONBOARD, "profile_url": "not a link"}).status_code == 422
    b1 = c.post("/api/onboarding", headers=founder, json=ONBOARD).json()
    assert b1["version"] == 1 and not b1["confirmed"] and b1["brief"]["icp"]["titles"] == ["CTO", "VP Engineering"]
    assert c.put("/api/brief", headers=founder, json={"priorities": "Developer productivity\nPlatform teams"}).json()["version"] == 2
    assert c.post("/api/brief/confirm", headers=founder).json()["confirmed"] == 1

    # agency-only settings; founder may only ADD deny terms
    settings = {"services": ["brand", "content", "leadgen"], "channels": ["linkedin", "x"], "timezone": "Asia/Kolkata",
                "cadence": {"linkedin": {"per_week": 2, "days": [0, 3], "time": "09:00"},
                            "x": {"per_week": 2, "days": [1, 4], "time": "12:00"}}, "min_score": 60}
    assert c.put("/api/settings", headers=founder, json=settings).status_code == 403
    assert c.put("/api/settings", headers=ag, json={**settings, "timezone": "Mars/Base"}).status_code == 422
    assert c.put("/api/settings", headers=ag, json=settings).status_code == 200
    assert c.put("/api/policy", headers=ag, json={"deny_terms": ["cheap"], "deny_patterns": ["(bad"]}).status_code == 422
    c.put("/api/policy", headers=ag, json={"deny_terms": ["cheap"], "allow_topics": ["developer productivity"]})
    pol = c.put("/api/policy", headers=founder, json={"deny_terms": ["crypto"], "rules": {"max_hashtags": 9}}).json()["policy"]
    assert pol["deny_terms"] == ["cheap", "crypto"] and pol["rules"]["max_hashtags"] == 3

    c.post("/api/leads", headers=founder, json=[
        {"name": "Pat Example", "title": "CTO", "company": "Demo SaaS", "handle": "linkedin.com/in/pat",
         "notes": "Raised a seed round, hiring engineers"},
        {"name": "Sam Sample", "title": "Florist", "company": "Petals", "handle": "linkedin.com/in/sam"},
        {"name": "Nia Nohandle", "title": "CTO", "company": "Hidden SaaS"}])

    # cycle: research -> supervisor -> plugins -> quality gate -> summary -> HITL interrupt
    assert c.post("/api/runs", headers=founder).status_code == 403
    run = c.post("/api/runs", headers=ag).json()
    run = c.get(f"/api/runs/{run['id']}", headers=founder).json()
    assert run["status"] == "awaiting_approval", run
    kinds = [i["kind"] for i in run["items"]]
    assert kinds.count("post") == 4 and kinds.count("profile_update") == 3 and kinds.count("outreach") == 1, kinds
    assert all(len(i["body"]) <= 280 for i in run["items"] if i["channel"] == "x" and i["kind"] == "post")
    assert all(i["degraded"] for i in run["items"])  # mock provider -> honest degraded flag
    leads = {l["name"]: l for l in c.get("/api/leads", headers=founder).json()}
    assert leads["Pat Example"]["stage"] == "qualified" and leads["Pat Example"]["tier"] == "warm", leads["Pat Example"]
    assert leads["Sam Sample"]["stage"] == "disqualified" and "ICP" in leads["Sam Sample"]["reason"]
    assert "handle" in leads["Nia Nohandle"]["reason"]

    # isolation: B sees and touches nothing of A's
    assert c.get(f"/api/runs/{run['id']}", headers=founder_b).status_code == 404
    assert c.post(f"/api/items/{run['items'][0]['id']}/decision", headers=founder_b, json={"action": "approve"}).status_code == 404
    assert c.get("/api/leads", headers=founder_b).json() == [] and c.get("/api/items", headers=founder_b).json() == []
    assert c.get("/api/brief", headers=founder_b).json() is None

    # HITL: request changes -> old drafts superseded, new drafts awaiting approval
    assert c.post(f"/api/runs/{run['id']}/revise", headers=founder, json={"feedback": "Shorter, more stories"}).json()["ok"]
    run = c.get(f"/api/runs/{run['id']}", headers=founder).json()
    assert run["status"] == "awaiting_approval"
    pending = [i for i in run["items"] if i["status"] == "pending"]
    assert len(pending) == 8 and sum(i["status"] == "rejected" for i in run["items"]) == 8

    # decisions: edits are guardrail-checked, then edit/reject/approve-all closes the run
    post = next(i for i in pending if i["kind"] == "post" and i["channel"] == "linkedin")
    bad = c.post(f"/api/items/{post['id']}/decision", headers=founder, json={"action": "edit", "body": "Buy cheap now"})
    assert bad.status_code == 422 and "cheap" in str(bad.json())
    assert c.post(f"/api/items/{post['id']}/decision", headers=founder,
                  json={"action": "edit", "body": "We shipped our first feature after 40 customer calls. What did your first 40 teach you?"}).json()["status"] == "approved"
    other = next(i for i in pending if i["kind"] == "post" and i["id"] != post["id"])
    c.post(f"/api/items/{other['id']}/decision", headers=founder, json={"action": "reject", "reason": "too generic"})
    assert "too generic" in agents.lessons(db.tenant_by_key(founder["X-API-Key"])["id"])  # Learning Agent
    assert c.post("/api/items/approve-all", headers=founder).json()["approved"] == 6
    assert c.get(f"/api/runs/{run['id']}", headers=founder).json()["status"] == "completed"

    # scheduler: posts -> slots, outreach + profile updates sent now, lead -> contacted
    tenant = db.tenant_by_key(founder["X-API-Key"])
    scheduler.tick_tenant(tenant)
    items = c.get("/api/items", headers=founder).json()
    assert sum(i["status"] == "scheduled" for i in items) == 3 and all(i["scheduled_at"] for i in items if i["status"] == "scheduled")
    assert {i["kind"] for i in items if i["status"] == "published"} == {"outreach", "profile_update"}
    pat = next(l for l in c.get("/api/leads", headers=founder).json() if l["name"] == "Pat Example")
    assert pat["stage"] == "contacted"

    # funnel: reply -> meeting proposal (gated, pending) -> approve -> sent -> meeting_proposed
    assert c.post(f"/api/leads/{leads['Sam Sample']['id']}/reply", headers=founder, json={}).status_code == 409
    mp = c.post(f"/api/leads/{pat['id']}/reply", headers=founder, json={"text": "Sounds useful, tell me more"}).json()
    assert mp["kind"] == "meeting_proposal" and mp["status"] == "pending"
    c.post(f"/api/items/{mp['id']}/decision", headers=founder, json={"action": "approve"})
    scheduler.tick_tenant(tenant)
    assert db.get("leads", tenant["id"], pat["id"])["stage"] == "meeting_proposed"
    assert c.patch(f"/api/leads/{pat['id']}", headers=founder, json={"stage": "won"}).status_code == 403
    assert c.patch(f"/api/leads/{pat['id']}", headers=ag, json={"stage": "meeting"}).json()["stage"] == "meeting"

    # due posts publish; calendar, metrics, ops overview
    scheduler.tick_tenant(tenant, now=time.time() + 30 * 86400)
    assert sum(i["status"] == "published" and i["kind"] == "post" for i in c.get("/api/items", headers=founder).json()) == 3
    cal = c.get("/api/calendar", headers=founder).json()
    assert cal["timezone"] == "Asia/Kolkata" and cal["plan"] == {"linkedin": 2, "x": 2} and cal["slots"]
    m = c.get("/api/metrics", headers=founder).json()
    assert m["funnel"]["meeting"] == 1 and m["rates"]["edit"] is not None and m["counts"]["publish"] >= 6
    ov = c.get("/api/admin/overview", headers=ADMIN).json()
    assert {o["name"] for o in ov} >= {"Alex", "Blair"} and c.get("/api/admin/overview", headers=founder).status_code == 401

    # eval harness: baseline vs gated
    assert c.post("/api/evals", headers=ag).json()["started"]
    rep = c.get("/api/evals", headers=founder).json()
    assert rep["n"] == 5 and rep["table"][0]["metric"] == "voice"
    assert c.get("/api/evals", headers=founder_b).json() is None


def test_plugin_failure_is_isolated(monkeypatch):
    founder, ag = new_tenant("Casey", ["brand", "content"])
    c.post("/api/onboarding", headers=founder, json=ONBOARD)

    def boom(*a, **k):
        raise RuntimeError("brand model down")
    monkeypatch.setattr(agents, "brand", boom)
    run = c.get(f"/api/runs/{c.post('/api/runs', headers=ag).json()['id']}", headers=founder).json()
    assert run["status"] == "awaiting_approval" and "brand" in run["result"]["errors"]
    assert {i["kind"] for i in run["items"]} == {"post"}  # content still delivered


def test_icp_title_matching():
    m = agents._matches
    assert m(["Chief Operating Officer (COO)"], "coo") and m(["VP Engineering"], "vp of engineering")
    assert not m(["Director of Operations"], "cto") and not m(["CTO"], "director of operations")
    assert m(["Private Hospitals"], "riverside hospital healthcare", loose=True)


def test_claim_checker():
    ctx = {"brief": {"proof_points": ["Cut discharge delays by 18%", "Live in 9 hospitals"]},
           "tenant": {"profile": {"bio": "8 years as an ICU nurse"}}}
    assert quality.unsupported_numbers("We cut delays by 18% in 9 hospitals after 8 years", ctx) == []
    assert quality.unsupported_numbers("We cut delays by 40% for 300 patients", ctx) == ["300", "40"]


COMPANY_HTML = """<html><head><meta property="og:title" content="Acme Robotics | LinkedIn">
<meta property="og:description" content="Acme Robotics | 1,200 followers on LinkedIn. Warehouse robots.">
<script type="application/ld+json">{"@graph":[{"@type":"Organization","name":"Acme Robotics","slogan":"Robots that pick",
"description":"We build warehouse picking robots.","sameAs":"https://acme.example"}]}</script></head><body>
<dt>Industry</dt><dd>Automation Machinery</dd><dt>Company size</dt><dd>51-200 employees</dd>
<p data-test-id="main-feed-activity-card__commentary">We just shipped &amp; our picker hit 99.2% accuracy.</p></body></html>"""
PROFILE_HTML = """<script type="application/ld+json">{"@graph":[{"@type":"Person","name":"Jane Roe","jobTitle":["Founder"],
"worksFor":[{"@type":"Organization","name":"Roe Labs"}],"description":"Building tools for nurses."},
{"@type":"DiscussionForumPosting","text":"Night shifts taught me more about systems than any MBA."},
{"@type":"Article","headline":"Why bed flow is a logistics problem"}]}</script><meta property="og:title" content="Jane Roe">"""


def test_link_reader_offline():
    co = sources.to_profile(sources.parse("https://www.linkedin.com/company/acme/", 200, COMPANY_HTML))
    assert co["company"] == "Acme Robotics" and co["bio"] == "Robots that pick" and co["posts"] == ["We just shipped & our picker hit 99.2% accuracy."]
    assert "Automation Machinery" in co["profile_text"] and "51-200" in co["profile_text"]
    me = sources.to_profile(sources.parse("https://www.linkedin.com/in/jane/", 200, PROFILE_HTML))
    assert (me["name"], me["company"], me["bio"]) == ("Jane Roe", "Roe Labs", "Founder at Roe Labs")
    assert me["posts"] == ["Night shifts taught me more about systems than any MBA."] and "bed flow" in me["profile_text"]
    blocked = sources.parse("https://www.linkedin.com/in/jane/", 999, "")
    assert blocked["blocked"] and "paste" in blocked["note"].lower()
    for bad in ("http://127.0.0.1:8000/x", "file:///etc/passwd", "http://localhost/"):
        with pytest.raises(ValueError):
            sources.fetch(bad)
    # real posts become voice samples and the repetition guard treats them as "already said"
    brief, _ = agents.research({"name": "Jane", "posts": ["Night shifts taught me more about systems than any MBA."]})
    assert brief["voice_samples"] == ["Night shifts taught me more about systems than any MBA."]


def test_ai_settings_and_quick_client():
    from app import llm
    assert c.get("/api/admin/llm").status_code == 401
    assert c.put("/api/admin/llm", headers=ADMIN, json={"provider": "openrouter", "model": "x/y"}).status_code == 422  # no key
    v = c.put("/api/admin/llm", headers=ADMIN, json={"provider": "openrouter", "model": "openai/gpt-4o-mini",
                                                     "openrouter_key": "sk-or-v1-secret-abcd1234"}).json()
    assert v["openrouter_key_set"] and v["openrouter_key_hint"] == "…1234" and "secret" not in str(v)
    assert llm.describe()["writer"] == "OpenRouter · openai/gpt-4o-mini"
    v = c.put("/api/admin/llm", headers=ADMIN, json={"provider": "openrouter", "model": "openai/gpt-4o-mini"}).json()
    assert v["openrouter_key_set"]  # empty key field keeps the saved key
    v = c.put("/api/admin/llm", headers=ADMIN, json={"provider": "mock", "judge_provider": "", "clear_key": True}).json()
    assert not v["openrouter_key_set"] and v["active"]["writer"] == "Mock · mock"
    t = c.post("/api/admin/llm/test", headers=ADMIN).json()
    assert t["writer"]["ok"] is False and "JSON" in t["writer"]["error"]  # mock answers nothing: honest failure

    # one-step client: link can't be read (offline stub) -> asks for a name, then proceeds
    r = c.post("/api/admin/clients", headers=ADMIN, json={"link": "https://www.linkedin.com/in/someone", "services": ["leadgen"]})
    assert r.status_code == 422 and r.json()["detail"]["needs_name"]
    r = c.post("/api/admin/clients", headers=ADMIN, json={"link": "https://www.linkedin.com/in/someone", "name": "Sam Founder",
                                                          "services": ["leadgen"], "channels": ["linkedin"]}).json()
    assert r["api_key"].startswith("gos_") and r["settings"]["autopilot"] and r["read"]["blocked"]
    tid = r["id"]
    brief = db.latest_brief(tid)  # RUN_SYNC: research already ran
    assert brief and brief["version"] == 1 and not brief["confirmed"]

    # autopilot: nothing before the founder confirms; then a weekly cycle even without content
    t = db.get_tenant(tid)
    assert not scheduler.needs_cycle(t, time.time())
    db.update("briefs", tid, brief["id"], confirmed=1)
    assert scheduler.needs_cycle(t, time.time())
    status = c.get("/api/admin/setup-status", headers=ADMIN).json()
    assert status["client"] and status["brief"] and not status["model"]


def test_demo_login_off_by_default():
    assert c.get("/api/demo").json() == {"enabled": False, "accounts": []}  # never leaks keys unless DEMO_LOGIN=1


def test_reset_founder_key():
    old, ag = new_tenant("Kim", ["content"])
    tid = c.get("/api/me", headers=old).json()["id"]
    assert c.post(f"/api/admin/tenants/{tid}/reset-key", headers=old).status_code == 401  # founders can't do this
    assert c.post("/api/admin/tenants/nope/reset-key", headers=ADMIN).status_code == 404
    new = c.post(f"/api/admin/tenants/{tid}/reset-key", headers=ADMIN).json()["api_key"]
    assert new.startswith("gos_") and new != old["X-API-Key"]
    assert c.get("/api/me", headers=old).status_code == 401           # old key revoked immediately
    assert c.get("/api/me", headers={"X-API-Key": new}).json()["id"] == tid
    assert any(e["kind"] == "key_reset" for e in c.get("/api/events", headers=ag).json())


def test_openrouter_json_mode_mentions_json(monkeypatch):
    from app import llm
    sent = {}

    class R:
        status_code = 200
        def json(self):
            return {"choices": [{"message": {"content": '{"ok": true}'}}]}
    monkeypatch.setattr(llm.httpx, "post", lambda url, json, **k: (sent.update(json), R())[1])
    p = llm.OpenRouter({"openrouter_key": "k"}, "openai/gpt-4o-mini")
    assert p.chat([{"role": "user", "content": "Reply with JSON only."}], json_mode=True) == '{"ok": true}'
    assert any("json" in m["content"] for m in sent["messages"])  # OpenAI rejects json_object without lowercase 'json'


def test_placeholders_never_reach_the_founder():
    p = quality.validate_policy({})
    for bad in ("Hi [PERSON_NAME], congrats!", "Hey {{first_name}}, quick q", "Hi <Name>, saw your post"):
        assert any("placeholder" in v for v in quality.guardrails(bad, "outreach", 300, p, [], [])), bad
    assert quality.guardrails("Hi Dana, congrats on the Series B [link in bio]", "outreach", 300, p, [], []) == []


def test_name_slots_are_filled_from_the_lead():
    d = {"first_name": "Dana", "company": "Northwind"}
    assert quality.fill_slots("Hi [PERSON_NAME], congrats [COMPANY] on the raise", d) == "Hi Dana, congrats Northwind on the raise"
    assert quality.fill_slots("Hey {{first_name}}!", d) == "Hey Dana!"
    assert quality.fill_slots("Hi [PERSON_NAME]", {}) == "Hi [PERSON_NAME]"  # unknown recipient -> guardrail blocks it


def test_invented_figures_are_cut_not_the_whole_post():
    p = quality.validate_policy({})
    ctx = {"brief": {"proof_points": ["Live in 9 hospitals"]}, "tenant": {"profile": {}}}
    d = {"kind": "post", "limit": 3000}
    body = ("Bed flow is a logistics problem, not a clinical one. We now run in 9 hospitals. "
            "Teams cut delays by 25% in a month. The fix starts with how discharge is planned. What would you change first?")
    kept, v = quality._drop_invented_figures(body, d, p, [], [], ctx)
    assert v == [] and "25%" not in kept and "9 hospitals" in kept
    short = "Teams cut delays by 25% in a month."
    assert quality._drop_invented_figures(short, d, p, [], [], ctx)[1] == ["unsupported number: 25"]


def test_saving_ai_settings_never_wipes_the_env_key(monkeypatch):
    from app import llm
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-env-key-1234")
    v = c.put("/api/admin/llm", headers=ADMIN, json={"provider": "openrouter", "model": "openai/gpt-4o-mini"}).json()
    assert v["openrouter_key_set"] and llm.config()["openrouter_key"] == "sk-or-env-key-1234"
    c.put("/api/admin/llm", headers=ADMIN, json={"provider": "mock", "clear_key": True})


def test_openrouter_retries_transient_credit_errors(monkeypatch):
    from app import llm
    calls = []

    class R:
        def __init__(self, code, text, data=None):
            self.status_code, self.text, self._d = code, text, data
        def json(self):
            return self._d or {"error": {"message": self.text}}
    seq = [R(402, "would exceed your available credits given your current in-flight requests"),
           R(200, "", {"choices": [{"message": {"content": '{"ok": true}'}}]})]
    monkeypatch.setattr(llm.httpx, "post", lambda *a, **k: (calls.append(1), seq.pop(0))[1])
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    assert llm.OpenRouter({"openrouter_key": "k"}, "m").chat([{"role": "user", "content": "json"}], json_mode=True) == '{"ok": true}'
    assert len(calls) == 2


def test_blocked_company_page_message_is_about_the_company():
    n = sources.parse("https://www.linkedin.com/company/acme/", 999, "")["note"]
    assert "company page" in n and "personal" not in n


def test_openrouter_fallback_models(monkeypatch):
    from app import llm
    sent = {}

    class R:
        status_code, text = 200, ""
        def json(self):
            return {"choices": [{"message": {"content": "{}"}}]}
    monkeypatch.setattr(llm.httpx, "post", lambda url, json, **k: (sent.update(json), R())[1])
    monkeypatch.setenv("OPENROUTER_FALLBACKS", "b/free:free, a/main:free ,")
    llm.OpenRouter({"openrouter_key": "k"}, "a/main:free").chat([{"role": "user", "content": "json"}])
    assert sent["models"] == ["a/main:free", "b/free:free"]
