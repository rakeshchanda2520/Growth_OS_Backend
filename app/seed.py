"""Demo data (SEED_DEMO=1): three fictional clients on different service bundles + synthetic leads.
All people and companies here are invented."""
import json
import logging

from . import db, graph
from .channels import default_cadence
from .quality import DEFAULT_POLICY

log = logging.getLogger("growth.seed")

CLIENTS = [
    {
        "name": "Asha Rao", "services": ["brand", "content"], "channels": ["linkedin", "x"], "timezone": "Asia/Kolkata",
        "settings": {"goal": "Become the go-to voice on fintech infrastructure in India", "min_score": 60, "max_leads": 25, "autopilot": False},
        "policy": {**DEFAULT_POLICY, "deny_terms": ["crypto", "guaranteed returns"], "deny_patterns": [r"\b\d+% off\b"],
                   "allow_topics": ["payments infrastructure", "fintech regulation", "engineering leadership"]},
        "profile": {"name": "Asha Rao", "company": "LedgerLoop", "bio": "Co-founder & CEO of LedgerLoop, reconciliation APIs for Indian fintechs. Ex-payments engineer.",
                    "profile_url": "https://www.linkedin.com/in/demo-asha-rao",
                    "profile_text": "Built LedgerLoop from 2 to 40 people. We reconcile 3M transactions a day for 60 fintechs. Previously led payments engineering at a large bank.",
                    "posts": ["Reconciliation is the least glamorous problem in fintech.\nIt's also where most of the money leaks.",
                              "We almost died in year one because we sold to banks first. Here's what we changed."],
                    "priorities": "Payments infrastructure\nFintech regulation in India\nEngineering leadership",
                    "target_customers": "CFO, Head of Finance, VP Engineering at fintech startups"},
        "leads": [],
    },
    {
        "name": "Marcus Lee", "services": ["leadgen"], "channels": ["linkedin"], "timezone": "America/New_York",
        "settings": {"goal": "Book 6 meetings a month with platform engineering leaders", "min_score": 55, "max_leads": 25, "autopilot": False},
        "policy": {**DEFAULT_POLICY, "deny_terms": ["cheap", "limited time"]},
        "profile": {"name": "Marcus Lee", "company": "ShipFast", "bio": "Founder of ShipFast, CI pipelines that run 5x faster for monorepos.",
                    "profile_url": "https://x.com/demo_marcus",
                    "profile_text": "Ex-Staff Engineer. ShipFast cuts CI time for monorepo teams; 120 engineering teams use it.",
                    "posts": ["Your CI isn't slow. Your test graph is."],
                    "priorities": "Developer productivity\nMonorepo CI\nPlatform engineering",
                    "target_customers": "VP Engineering, Head of Platform, Engineering Manager at SaaS companies"},
        "leads": [
            {"name": "Dana Whitfield", "title": "VP Engineering", "company": "Northwind SaaS", "industry": "SaaS", "channel": "linkedin",
             "handle": "linkedin.com/in/demo-dana", "notes": "Hiring 4 platform engineers; posted about slow CI last week. Mutual connection with Marcus."},
            {"name": "Tom Okafor", "title": "Head of Platform", "company": "Brightlane", "industry": "SaaS", "channel": "linkedin",
             "handle": "linkedin.com/in/demo-tom", "notes": "Raised Series B in March."},
            {"name": "Lena Fischer", "title": "Engineering Manager", "company": "Quartzly", "industry": "Fintech", "channel": "linkedin",
             "handle": "linkedin.com/in/demo-lena", "notes": ""},
            {"name": "Ravi Menon", "title": "Florist", "company": "Petal & Stem", "industry": "Retail", "channel": "linkedin",
             "handle": "linkedin.com/in/demo-ravi", "notes": ""},
            {"name": "Jo Park", "title": "VP Engineering", "company": "Orbitly", "industry": "SaaS", "channel": "linkedin",
             "handle": "", "notes": "No public profile found."},
        ],
    },
    {
        "name": "Priya Nair", "services": ["brand", "content", "leadgen"], "channels": ["linkedin", "x"], "timezone": "Europe/London",
        "settings": {"goal": "Authority in AI for hospital operations + pipeline of hospital COOs", "min_score": 60, "max_leads": 25, "autopilot": False},
        "policy": {**DEFAULT_POLICY, "deny_terms": ["cure", "miracle"], "allow_topics": ["hospital operations", "clinical AI safety", "healthcare staffing"]},
        "profile": {"name": "Priya Nair", "company": "CareOps AI", "bio": "Founder of CareOps AI, scheduling and bed-flow AI for NHS and private hospitals. Former ICU nurse.",
                    "profile_url": "https://www.linkedin.com/in/demo-priya-nair",
                    "profile_text": "Former ICU nurse turned founder. CareOps AI is live in 9 hospitals and cut average discharge delays by 18%.",
                    "posts": ["I spent 8 years as an ICU nurse. The bottleneck was never the clinicians.",
                              "Bed-flow is a logistics problem dressed up as a clinical one."],
                    "priorities": "Hospital operations\nClinical AI safety\nNurse staffing",
                    "target_customers": "COO, Chief Nursing Officer, Director of Operations at hospitals"},
        "leads": [
            {"name": "Helen Carter", "title": "COO", "company": "St Aldric Hospital Trust", "industry": "Hospital", "channel": "linkedin",
             "handle": "linkedin.com/in/demo-helen", "notes": "Posted about winter bed pressures; engaged with Priya's last post."},
            {"name": "Samuel Adeyemi", "title": "Director of Operations", "company": "Riverside Private Hospital", "industry": "Healthcare", "channel": "linkedin",
             "handle": "linkedin.com/in/demo-samuel", "notes": "Hiring a patient-flow lead."},
            {"name": "Grace Liu", "title": "Chief Nursing Officer", "company": "Meadowvale Health", "industry": "Hospital", "channel": "x",
             "handle": "x.com/demo_grace", "notes": ""},
            {"name": "Owen Price", "title": "Marketing Intern", "company": "Snackbox", "industry": "Consumer", "channel": "x",
             "handle": "x.com/demo_owen", "notes": ""},
        ],
    },
]


def seed():
    if db.list_tenants():
        return
    keys = {}
    for c in CLIENTS:
        t, key = db.create_tenant(c["name"], services=c["services"], channels=c["channels"], timezone=c["timezone"],
                                  cadence=default_cadence(c["channels"]), settings=c["settings"],
                                  policy=c["policy"], profile=c["profile"])
        for lead in c["leads"]:
            db.insert("leads", t["id"], stage="new", **lead)
        keys[c["name"]] = key
        graph.dispatch(graph.ensure_brief, t["id"])  # Research Agent builds each Strategy Brief
    (db.DATA_DIR / "demo_keys.json").write_text(json.dumps(keys, indent=1))
    log.warning("Seeded demo clients. Founder keys (also in data/demo_keys.json): %s", keys)
