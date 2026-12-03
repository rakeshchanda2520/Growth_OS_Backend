"""Live regression suite: runs against a DEPLOYED Growth OS (through the frontend's /api proxy).

    LIVE_URL=https://growth-os-frontend-navy.vercel.app  python -m pytest tests/test_live.py -v

Skipped unless LIVE_URL is set. Needs DEMO_LOGIN=1 on the backend (it reads the demo keys from /api/demo).
It creates a few "zz-regression" clients and makes ~50 small model calls; redeploy the backend afterwards
to reset demo data (the free Render plan has no disk)."""
import os
import re
import time

import httpx
import pytest

LIVE = os.getenv("LIVE_URL", "").rstrip("/")
pytestmark = pytest.mark.skipif(not LIVE, reason="set LIVE_URL to run the live regression suite")
COMPANY_PAGE = "https://www.linkedin.com/company/anthropicresearch/"


@pytest.fixture(scope="module")
def http():
    with httpx.Client(base_url=LIVE, timeout=120) as c:
        c.get("/api/meta")  # wake a sleeping free-plan backend
        yield c


@pytest.fixture(scope="module")
def keys(http):
    demo = http.get("/api/demo").json()
    assert demo["enabled"], "backend must run with DEMO_LOGIN=1 for this suite"
    acc = {a["name"]: a["key"] for a in demo["accounts"]}
    return {"admin": acc.pop("Agency team"), "founders": acc}


def wait(fn, timeout=150, every=4, what="condition"):
    end = time.time() + timeout
    while time.time() < end:
        out = fn()
        if out:
            return out
        time.sleep(every)
    raise AssertionError(f"timed out waiting for {what}")


def ag(keys, tid=None):
    return {"X-Admin-Key": keys["admin"], **({"X-Tenant-Id": tid} if tid else {})}


# ---- 1. site, proxy, meta ---------------------------------------------------------------------
def test_site_and_proxy(http):
    for path, kind in (("/", "text/html"), ("/app.js", "javascript"), ("/styles.css", "text/css")):
        r = http.get(path)
        assert r.status_code == 200 and kind in r.headers["content-type"], path
    assert http.get("/.impeccable/hook.cache.json").status_code == 404
    m = http.get("/api/meta").json()
    assert set(m["services"]) == {"brand", "content", "leadgen"} and set(m["channels"]) == {"linkedin", "x"}
    assert "not configured" not in m["llm"]["writer"]
    assert http.get("/api/runs/does-not-exist", headers={"X-API-Key": "nope"}).status_code == 401


# ---- 2. auth + roles --------------------------------------------------------------------------
def test_auth_and_roles(http, keys):
    founder = {"X-API-Key": keys["founders"]["Priya Nair"]}
    assert http.get("/api/me").status_code == 401
    assert http.get("/api/me", headers={"X-API-Key": "gos_wrong"}).status_code == 401
    me = http.get("/api/me", headers=founder).json()
    assert me["role"] == "founder" and me["name"] == "Priya Nair"
    for method, path in (("GET", "/api/admin/tenants"), ("GET", "/api/admin/overview"), ("GET", "/api/admin/llm"),
                         ("POST", "/api/admin/llm/test")):
        assert http.request(method, path, headers=founder).status_code == 401, path
    # founder cannot use agency-only tenant routes
    assert http.put("/api/settings", headers=founder, json={"services": ["content"], "channels": ["x"]}).status_code == 403
    assert http.post("/api/runs", headers=founder, json={}).status_code == 403
    assert http.post("/api/evals", headers=founder).status_code == 403
    # admin key without a tenant is not a tenant
    assert http.get("/api/me", headers={"X-Admin-Key": keys["admin"]}).status_code == 401
    assert http.get("/api/admin/tenants", headers=ag(keys)).status_code == 200


# ---- 3. tenant isolation ----------------------------------------------------------------------
def test_tenant_isolation(http, keys):
    a = {"X-API-Key": keys["founders"]["Priya Nair"]}
    b = {"X-API-Key": keys["founders"]["Asha Rao"]}
    tid_a = http.get("/api/me", headers=a).json()["id"]
    # a founder key wins over a spoofed tenant header
    assert http.get("/api/me", headers={**b, "X-Tenant-Id": tid_a}).json()["name"] == "Asha Rao"
    leads_a = http.get("/api/leads", headers=a).json()
    assert leads_a and not {l["id"] for l in leads_a} & {l["id"] for l in http.get("/api/leads", headers=b).json()}
    lead = leads_a[0]["id"]
    assert http.post(f"/api/leads/{lead}/reply", headers=b, json={"text": "hi"}).status_code == 404
    brief_a = http.get("/api/brief", headers=a).json()
    brief_b = http.get("/api/brief", headers=b).json()
    assert brief_a and brief_b and brief_a["id"] != brief_b["id"]


# ---- 4. validation at the trust boundary ------------------------------------------------------
def test_input_validation(http, keys):
    tid = http.get("/api/me", headers={"X-API-Key": keys["founders"]["Asha Rao"]}).json()["id"]
    h = ag(keys, tid)
    assert http.put("/api/settings", headers=h, json={"services": ["content"], "channels": ["myspace"]}).status_code == 422
    assert http.put("/api/settings", headers=h, json={"services": ["content"], "channels": ["x"], "timezone": "Mars/Base"}).status_code == 422
    assert http.put("/api/policy", headers=h, json={"deny_patterns": ["(unclosed"]}).status_code == 422
    assert http.post("/api/onboarding", headers=h, json={"name": "x", "company": "y", "bio": "z", "profile_url": "nope"}).status_code == 422
    assert http.post("/api/leads", headers=h, json=[{"name": "x", "channel": "fax"}]).status_code == 422
    assert http.post("/api/admin/tenants", headers=ag(keys), json={"name": "x", "services": ["seo"]}).status_code == 422


# ---- 5. link reader + SSRF guard --------------------------------------------------------------
def test_link_reader_and_ssrf(http, keys):
    tid = http.get("/api/me", headers={"X-API-Key": keys["founders"]["Asha Rao"]}).json()["id"]
    h = ag(keys, tid)
    r = http.post("/api/sources/preview", headers=h, json={"url": COMPANY_PAGE}).json()
    assert r["source"] == "linkedin_company"
    if not r["blocked"]:
        assert r["profile"]["company"] and r["found"]["posts"] > 0
    for bad in ("http://127.0.0.1:8000/api/meta", "http://169.254.169.254/latest/meta-data", "file:///etc/passwd",
                "http://localhost/"):
        res = http.post("/api/sources/preview", headers=h, json={"url": bad})
        assert res.status_code == 422, bad


# ---- 6. AI settings: key is write-only, test works --------------------------------------------
def test_ai_settings(http, keys):
    s = http.get("/api/admin/llm", headers=ag(keys)).json()
    assert "openrouter_key" not in s and "sk-or" not in str(s)
    assert http.put("/api/admin/llm", headers=ag(keys), json={"provider": "gpt"}).status_code == 422
    t = http.post("/api/admin/llm/test", headers=ag(keys)).json()
    assert t["writer"]["ok"] and t["judge"]["ok"], t


# ---- 7. full journey: quick client -> brief -> lead gen -> HITL -> scheduler -> funnel ----------
def test_full_journey(http, keys):
    A = ag(keys)
    c = http.post("/api/admin/clients", headers=A, json={"link": COMPANY_PAGE, "name": "zz-regression Anthropic",
                                                         "services": ["leadgen"], "channels": ["linkedin"]})
    assert c.status_code == 200, c.text
    c = c.json()
    tid, founder = c["id"], {"X-API-Key": c["api_key"]}
    assert c["settings"]["autopilot"] is True
    # keep the journey deterministic: no autopilot cycle racing ours, and a forgiving lead threshold
    assert http.put("/api/settings", headers=ag(keys, tid), json={"services": ["leadgen"], "channels": ["linkedin"],
                                                                  "min_score": 40, "autopilot": False}).status_code == 200
    brief = wait(lambda: http.get("/api/brief", headers=founder).json(), what="research brief")
    assert brief["version"] == 1 and not brief["confirmed"] and brief["brief"]["voice"]
    assert len(brief["brief"].get("voice_samples", [])) > 0 or c["read"]["blocked"]
    assert http.post("/api/brief/confirm", headers=founder).json()["confirmed"] == 1

    # founder adds a deny term; agency imports leads
    pol = http.put("/api/policy", headers=founder, json={"deny_terms": ["guaranteed"]}).json()["policy"]
    assert "guaranteed" in pol["deny_terms"]
    http.post("/api/leads", headers=ag(keys, tid), json=[
        {"name": "Dana Whitfield", "title": "Head of AI Safety", "company": "Northwind Labs", "industry": "AI research",
         "channel": "linkedin", "handle": "linkedin.com/in/zz-dana", "notes": "Hiring alignment researchers; posted about interpretability."},
        {"name": "Sam Petal", "title": "Florist", "company": "Petal & Stem", "industry": "Retail", "channel": "linkedin",
         "handle": "linkedin.com/in/zz-sam"}])

    run = http.post("/api/runs", headers=ag(keys, tid), json={"services": ["leadgen"]}).json()
    run = wait(lambda: (r := http.get(f"/api/runs/{run['id']}", headers=founder).json())["status"] not in ("running", "completing") and r,
               what="lead-gen cycle")
    assert run["status"] in ("awaiting_approval", "completed"), run
    assert not run["error"]
    leads = {l["name"]: l for l in http.get("/api/leads", headers=founder).json()}
    assert leads["Sam Petal"]["stage"] == "disqualified" and leads["Sam Petal"]["reason"]
    pending = [i for i in run["items"] if i["status"] == "pending"]
    for i in run["items"]:
        assert "[PERSON_NAME]" not in i["body"] and "{{" not in i["body"], i["body"]
    if not pending:
        pytest.skip("no outreach drafted (lead scored below threshold) - nothing to approve")

    item = pending[0]
    bad = http.post(f"/api/items/{item['id']}/decision", headers=founder, json={"action": "edit", "body": "Guaranteed results, buy now"})
    assert bad.status_code == 422 and "guaranteed" in bad.text.lower()
    ok = http.post(f"/api/items/{item['id']}/decision", headers=founder,
                   json={"action": "edit", "body": "Hi Dana, your interpretability post was sharp. What's the hardest eval you run today?"})
    assert ok.json()["status"] == "approved"
    http.post("/api/items/approve-all", headers=founder)
    wait(lambda: http.get(f"/api/runs/{run['id']}", headers=founder).json()["status"] == "completed", what="HITL close")

    # the scheduler (every 60 s) sends approved DMs and moves the funnel
    dana = wait(lambda: (l := next(x for x in http.get("/api/leads", headers=founder).json() if x["name"] == "Dana Whitfield"))["stage"] == "contacted" and l,
                timeout=200, every=10, what="scheduler to send the DM")
    mp = http.post(f"/api/leads/{dana['id']}/reply", headers=founder, json={"text": "Thanks! Curious, tell me more."}).json()
    assert mp["kind"] == "meeting_proposal" and "[PERSON_NAME]" not in mp["body"]
    if mp["status"] == "pending":
        http.post(f"/api/items/{mp['id']}/decision", headers=founder, json={"action": "approve"})
        wait(lambda: next(x for x in http.get("/api/leads", headers=founder).json() if x["name"] == "Dana Whitfield")["stage"] == "meeting_proposed",
             timeout=200, every=10, what="meeting proposal to send")

    m = http.get("/api/metrics", headers=founder).json()
    assert m["funnel"]["disqualified"] >= 1 and m["counts"]["publish"] >= 1 and m["rates"]["edit"] is not None
    kinds = {e["kind"] for e in http.get("/api/events", headers=founder).json()}
    assert {"edit", "publish", "reply"} <= kinds

    # key reset revokes the old key immediately
    new = http.post(f"/api/admin/tenants/{tid}/reset-key", headers=A).json()["api_key"]
    assert http.get("/api/me", headers=founder).status_code == 401
    assert http.get("/api/me", headers={"X-API-Key": new}).json()["id"] == tid


# ---- 8. content cycle -> quality gate -> calendar slot ----------------------------------------
def test_content_cycle_and_calendar(http, keys):
    A = ag(keys)
    c = http.post("/api/admin/clients", headers=A, json={"link": "https://www.linkedin.com/company/stripe/", "name": "zz-regression Stripe",
                                                         "services": ["content"], "channels": ["linkedin"], "timezone": "America/New_York"}).json()
    tid, founder = c["id"], {"X-API-Key": c["api_key"]}
    wait(lambda: http.get("/api/brief", headers=founder).json(), what="research brief")
    http.put("/api/settings", headers=ag(keys, tid), json={"services": ["content"], "channels": ["linkedin"], "timezone": "America/New_York",
                                                           "cadence": {"linkedin": {"per_week": 1, "days": [2], "time": "09:00"}}, "autopilot": False})
    def cycle():
        run = http.post("/api/runs", headers=ag(keys, tid), json={}).json()
        run = wait(lambda: (r := http.get(f"/api/runs/{run['id']}", headers=founder).json())["status"] not in ("running", "completing") and r,
                   what="content cycle")
        assert run["status"] in ("awaiting_approval", "completed") and not run["error"], run
        posts = [i for i in run["items"] if i["kind"] == "post"]
        assert posts and all(len(p["body"]) <= 3000 and p["score"] is not None for p in posts)
        for p in posts:  # anything that reaches the founder is clean; anything blocked says why
            assert (p["status"] == "pending" and not p["violations"]) or (p["status"] == "blocked" and p["violations"]), p
        return run, [p for p in posts if p["status"] == "pending"]

    # cycle 1: approve -> the scheduler puts the post in the next Wednesday 09:00 New York slot
    run, pending = cycle()
    if not pending:
        pytest.skip("every draft was blocked by the quality gate this time - nothing to schedule")
    http.post("/api/items/approve-all", headers=founder)
    cal = wait(lambda: (k := http.get("/api/calendar", headers=founder).json()) and any(s["status"] == "scheduled" for s in k["slots"]) and k,
               timeout=200, every=10, what="scheduler to place the post on the calendar")
    assert cal["timezone"] == "America/New_York" and cal["plan"] == {"linkedin": 1} and cal["scheduled_next_7d"]["linkedin"] <= 1

    # cycle 2: request changes -> old drafts superseded, cycle re-runs with the feedback
    run, pending = cycle()
    if run["status"] == "awaiting_approval":
        http.post(f"/api/runs/{run['id']}/revise", headers=founder, json={"feedback": "Shorter, one concrete example."})
        run = wait(lambda: (r := http.get(f"/api/runs/{run['id']}", headers=founder).json())["status"] not in ("running", "completing") and r,
                   what="revision")
        assert run["status"] in ("awaiting_approval", "completed") and not run["error"]
        assert any(e["kind"] == "superseded" for e in http.get("/api/events", headers=founder).json())


# ---- 9. ops overview + checklist reflect reality -----------------------------------------------
def test_ops_overview(http, keys):
    rows = http.get("/api/admin/overview", headers=ag(keys)).json()
    names = {r["name"] for r in rows}
    assert {"Asha Rao", "Marcus Lee", "Priya Nair"} <= names
    status = http.get("/api/admin/setup-status", headers=ag(keys)).json()
    assert status["model"] and status["client"]


# ---- 10. remaining features: priorities re-research, policy re-check, services, stages, evals ----
def test_remaining_features(http, keys):
    A = ag(keys)
    tenants = {t["name"]: t for t in http.get("/api/admin/tenants", headers=A).json()}
    asha = tenants["Asha Rao"]["id"]
    founder = {"X-API-Key": keys["founders"]["Asha Rao"]}
    v1 = http.get("/api/brief", headers=founder).json()["version"]
    b = http.put("/api/brief", headers=founder, json={"priorities": "Payments infrastructure\nFounder lessons"}).json()
    assert b["version"] == v1 + 1 and not b["confirmed"]  # priorities change -> new version, re-confirm
    # per-service endpoints
    for svc in ("content", "brand", "leadgen"):
        assert "items" in http.get(f"/api/services/{svc}", headers=founder).json()
    assert http.get("/api/services/seo", headers=founder).status_code == 422
    # lead stage: agency only
    priya = {"X-API-Key": keys["founders"]["Priya Nair"]}
    lead = http.get("/api/leads", headers=priya).json()[0]
    assert http.patch(f"/api/leads/{lead['id']}", headers=priya, json={"stage": "won"}).status_code == 403
    pid = tenants["Priya Nair"]["id"]
    assert http.patch(f"/api/leads/{lead['id']}", headers=ag(keys, pid), json={"stage": "won"}).json()["stage"] == "won"
    assert http.patch(f"/api/leads/{lead['id']}", headers=ag(keys, pid), json={"stage": "bogus"}).status_code == 422
    # eval harness (baseline vs gated) on a seeded brand
    assert http.post("/api/evals", headers=ag(keys, asha)).json()["started"]
    ev = wait(lambda: (e := http.get("/api/evals", headers=founder).json()) and e.get("status") != "running" and e, timeout=300, every=8, what="eval report")
    assert "error" not in ev, ev
    metrics = {r["metric"] for r in ev["table"]}
    assert {"voice", "violations", "pass rate %"} <= metrics and ev["n"] >= 1


def test_policy_change_rechecks_pending(http, keys):
    """Agency adds a deny term that matches a pending draft -> it is blocked before the founder sees it."""
    A = ag(keys)
    tenants = {t["name"]: t["id"] for t in http.get("/api/admin/tenants", headers=A).json()}
    tid = tenants.get("zz-regression Stripe")
    if not tid:
        pytest.skip("content test client not present")
    pending = http.get("/api/items?status=pending", headers=ag(keys, tid)).json()
    if not pending:
        pytest.skip("no pending drafts to re-check")
    word = max(re.findall(r"[A-Za-z]{6,}", pending[0]["body"]), key=len)
    r = http.put("/api/policy", headers=ag(keys, tid), json={"deny_terms": [word]}).json()
    assert r["rechecked_blocked"] >= 1
    assert http.get("/api/items?status=blocked", headers=ag(keys, tid)).json()
