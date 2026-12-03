"""Specialist agents. Each is a plain function over a tenant context and returns drafts or data.
graph.py decides which ones run; quality.py checks every draft they produce.
ctx = {"brief": Strategy Brief, "policy": guardrail policy, "lessons": learned founder preferences}.
Every agent has a template fallback so a cycle completes even if a small model returns junk; such
output is flagged degraded=True and shown that way to the approver (never silently passed off)."""
import json
import re

from . import db
from .channels import CHANNELS, clip
from .llm import ask_json

SERVICES = {
    "brand": "Personal branding — positioning and channel profile rewrites",
    "content": "Content marketing — a week of on-voice posts per channel",
    "leadgen": "Lead generation — outbound: score leads, personalised first touch, meeting follow-up",
}


def _system(role: str, ctx: dict) -> str:
    policy = ctx.get("policy") or {}
    rules = policy.get("rules", {})
    return (
        f"You are the {role} at Growth OS, a done-for-you agency ghostwriting for a busy founder. "
        "Write in the founder's own voice, first person, specific and human. Never generic, never salesy.\n"
        f"STRATEGY BRIEF (the founder's skill profile):\n{json.dumps(ctx.get('brief') or {}, indent=1)}\n"
        f"HARD RULES: never use these terms: {policy.get('deny_terms', [])}. "
        f"Stay within these topics: {policy.get('allow_topics') or 'the brief pillars'}. "
        f"{'No promotional or sales language. ' if rules.get('no_promotional', True) else ''}"
        f"{'Never mention competitors. ' if rules.get('no_competitor_mentions', True) else ''}"
        f"Max {rules.get('max_hashtags', 3)} hashtags. "
        f"{'No emojis. ' if rules.get('no_emojis') else ''}"
        "Only use facts from the brief's proof_points; never invent numbers, clients or results.\n"
        "voice_samples are the founder's real posts: match their rhythm, vocabulary and formatting; never copy them.\n"
        f"{ctx.get('lessons', '')}"
        "Reply with one JSON object only.")


def _feedback(fb: str) -> str:
    return f"\n\nREVIEWER FEEDBACK ON THE LAST DRAFT (must address):\n{fb}" if fb else ""


def _split(text: str) -> list[str]:
    return [s.strip(" -•\t") for s in re.split(r"[\n,;]+", text or "") if s.strip(" -•\t")]


# ---- Research Agent: lean onboarding -> versioned Strategy Brief ------------------------------
def research(profile: dict) -> tuple[dict, bool]:
    priorities = _split(profile.get("priorities", ""))
    targets = _split(profile.get("target_customers", ""))
    posts = [p for p in profile.get("posts", []) if p.strip()]
    fallback = {
        "voice": "Direct, first-person, practical. Short sentences.",
        "tone_rules": ["Lead with a concrete story or number", "One idea per post", "No buzzwords"],
        "pillars": priorities[:4] or ["Lessons from building", "Industry point of view", "Behind the scenes"],
        "past_topics": [p.splitlines()[0][:80] for p in posts][:5],
        "audience": ", ".join(targets) or "Founders and operators in the founder's industry",
        "industry_trends": [], "competitors": [], "competitor_angles": [],
        "content_themes": priorities[:6] or ["Lessons from building", "Hiring and team", "Industry shifts"],
        "strategic_priorities": priorities,
        "icp": {"titles": [t.split(" at ")[0].strip() for t in targets], "industries": [], "company_size": "", "geo": [], "pains": [],
                "keywords": [w.lower() for t in targets for w in t.split() if len(w) > 3][:12]},
        "offer": f"{profile.get('company', '')}",
        "proof_points": [], "talking_points": [],
        "avoid": ["hashtag spam", "engagement bait", "generic motivational quotes"],
        "sample_hooks": [p.splitlines()[0][:120] for p in posts][:5],
    }
    user = (
        "Research this founder or company and build the Strategy Brief every agent will follow. The material may "
        "come from their public LinkedIn, X or website: their real posts show the true voice, so derive voice, "
        "tone_rules and sample_hooks from HOW they write, and pillars/themes from WHAT they write about. Infer "
        "industry trends, competitors (company names) and competitor angles from their market. ICP titles and "
        "industries must be concrete. proof_points: only facts stated below.\n"
        f"Return JSON with exactly these keys: {list(fallback)}; icp has keys {list(fallback['icp'])}.\n\n"
        f"NAME: {profile.get('name')}\nCOMPANY: {profile.get('company')}\nBIO: {profile.get('bio')}\n"
        f"PROFILE URL: {profile.get('profile_url')}\nPROFILE TEXT:\n{profile.get('profile_text', '')}\n"
        f"PAST POSTS:\n---\n" + "\n---\n".join(posts) +
        f"\nSTRATEGIC PRIORITIES: {priorities}\nTARGET CUSTOMERS: {targets}")
    brief, ok = ask_json("You are the research analyst at Growth OS. Reply with one JSON object only.", user, fallback)
    if not isinstance(brief.get("icp"), dict):
        brief["icp"] = fallback["icp"]
    # "OpenAI (leading models)" -> "OpenAI": the competitor guardrail matches names, not descriptions
    brief["competitors"] = [re.split(r"\s*[(:–—]|\s-\s", str(c))[0].strip() for c in brief.get("competitors") or [] if str(c).strip()]
    brief["voice_samples"] = [p[:700] for p in posts[:3]]  # real posts, verbatim: the strongest style signal
    brief["source"] = (profile.get("source") or {}).get("kind", "onboarding form")
    return brief, ok


# ---- Supervisor: cycle brief ------------------------------------------------------------------
def plan(ctx: dict, services: list[str], goal: str, feedback: str) -> str:
    brief = ctx.get("brief") or {}
    fallback = {"plan": f"Goal: {goal or 'grow authority and pipeline'}. Services: {', '.join(services)}. "
                        f"Focus themes: {', '.join(brief.get('content_themes', [])[:3])}."}
    user = (f"Write a 3-sentence plan for this week's cycle that the specialist agents follow. Goal: {goal}. "
            f"Services: {services}. Tie it to the strategic priorities.{_feedback(feedback)}\n"
            'JSON: {"plan": "..."}')
    out, _ = ask_json(_system("campaign supervisor", ctx), user, fallback)
    return _no_slots(str(out["plan"]))


# ---- Brand plugin -----------------------------------------------------------------------------
def brand(ctx: dict, channels: list[str], cycle: str, feedback: str) -> tuple[dict, list[dict]]:
    chans = [CHANNELS[c] for c in channels]
    brief = ctx.get("brief") or {}
    spec = {c.key: {f: f"<= {n} chars" for f, n in c.profile_fields.items()} for c in chans}
    fallback = {
        "positioning": f"I help {brief.get('audience') or 'founders'} with {brief.get('offer') or 'what I have learned building'}.",
        "pillars": brief.get("pillars", []),
        "profiles": {c.key: {f: f"{brief.get('offer', '')} | {', '.join(brief.get('pillars', [])[:3])}"
                             for f in c.profile_fields} for c in chans},
    }
    user = (f"Cycle plan: {cycle}\nBuild the founder's personal brand kit. JSON keys: positioning (one sentence), "
            f"pillars (3-5), profiles (exactly shaped like {json.dumps(spec)}).{_feedback(feedback)}")
    kit, ok = ask_json(_system("personal brand strategist", ctx), user, fallback)
    profiles = kit.get("profiles") if isinstance(kit.get("profiles"), dict) else {}
    drafts = []
    for c in chans:
        for f, limit in c.profile_fields.items():
            text = str((profiles.get(c.key) or {}).get(f) or fallback["profiles"][c.key][f])
            drafts.append({"service": "brand", "kind": "profile_update", "channel": c.key, "theme": f,
                           "body": clip(text, limit), "limit": limit, "degraded": not ok})
    return {"positioning": str(kit.get("positioning", "")), "pillars": kit.get("pillars") or fallback["pillars"]}, drafts


# ---- Content plugin ---------------------------------------------------------------------------
ANGLES = [
    "the one thing I got wrong early on, and what I do now. What would you add?",
    "a number from this quarter that surprised me. Curious if you see the same.",
    "an unpopular opinion I've earned the hard way. Push back if you disagree.",
    "what a customer taught me this week in a single sentence.",
    "the question I get asked most, and my honest answer.",
    "a small process change that saved our team hours every week.",
]
def content(ctx: dict, channel: str, n: int, cycle: str, feedback: str, past: list[str]) -> list[dict]:
    ch = CHANNELS[channel]
    brief = ctx.get("brief") or {}
    themes = brief.get("content_themes") or brief.get("pillars") or ["Lessons from building"]
    shift = len(past) + (3 if channel == "x" else 0)  # vary offline templates so they pass the repetition check
    fallback = {"posts": [{"theme": themes[i % len(themes)],
                           "body": f"{themes[i % len(themes)]}: {ANGLES[(i + shift) % len(ANGLES)]}"}
                          for i in range(n)]}
    user = (f"Cycle plan: {cycle}\nThemes: {themes}\nTrends to tie in: {brief.get('industry_trends', [])}\n"
            f"Write {n} {ch.name} posts. Channel rules: {ch.style} Hard limit {ch.post_limit} characters each. "
            f"Spread them across different themes. Do not repeat these recent posts: {[p[:80] for p in past[:8]]}"
            f"{_feedback(feedback)}\n"
            'JSON: {"posts": [{"theme": "...", "body": "..."}]}')
    out, ok = ask_json(_system("content marketing writer", ctx), user, fallback)
    items = [{**p, "_ok": ok} for p in out.get("posts", []) if isinstance(p, dict) and p.get("body")][:n]
    # top up short answers from the template so the cadence is still met (those are flagged degraded)
    items += [{**p, "_ok": False} for p in fallback["posts"][len(items):n]]
    return [{"service": "content", "kind": "post", "channel": channel, "theme": str(p.get("theme", "")),
             "body": clip(str(p["body"]), ch.post_limit), "limit": ch.post_limit, "degraded": not p["_ok"]}
            for p in items]


# ---- Lead Gen plugin: filter -> hybrid score -> tier -> first-touch draft ---------------------
WARM_WORDS = ("mutual", "engaged", "commented", "liked", "follows", "met ")
INTENT_WORDS = ("hiring", "raised", "funding", "launched", "posted", "growing", "series")


def _words(s: str) -> set[str]:
    stop = {"of", "the", "and", "at", "for", "in", "a", "an", "e", "g"}
    return {w[:-1] if len(w) > 3 and w.endswith("s") else w for w in re.findall(r"[a-z0-9]+", s.lower())} - stop


def _matches(terms: list, text: str, loose: bool = False) -> bool:
    """Word-set match of ICP terms against lead text, incl. parenthesised short forms:
    'Chief Operating Officer (COO)' matches 'COO'; 'VP Engineering' matches 'VP of Engineering';
    'CTO' does NOT match 'Director'. loose=True (industries): any shared word of 4+ letters."""
    tw = _words(text)
    for term in terms:
        for variant in re.split(r"[()/,]", str(term)):
            vw = _words(variant)
            if vw and (vw <= tw or (loose and any(len(w) > 3 for w in vw & tw))):
                return True
    return False


def rule_score(lead: dict, ctx: dict) -> tuple[int, int, str]:
    """(icp_fit 0-40, reach 0-15, disqualify_reason or '') — deterministic and explainable."""
    brief, policy = ctx.get("brief") or {}, ctx.get("policy") or {}
    icp = brief.get("icp") or {}
    title = (lead.get("title") or "").lower()
    org = " ".join(str(lead.get(k) or "") for k in ("company", "industry", "notes")).lower()
    hay = f"{title} {org}"
    for term in policy.get("deny_terms", []) + brief.get("competitors", []):
        if term and re.search(rf"\b{re.escape(term.lower())}\b", f"{lead.get('company', '')} {lead.get('name', '')}".lower()):
            return 0, 0, f"on deny/competitor list ({term})"
    if not (lead.get("handle") or "").strip():
        return 0, 0, "no reachable LinkedIn/X handle"
    fit = (20 * _matches(icp.get("titles", []), title)
           + 12 * _matches(icp.get("industries", []), org, loose=True)
           + 8 * any(k.lower() in hay for k in icp.get("keywords", []) if k))
    if fit == 0:
        return 0, 0, "no ICP overlap (title/industry/keywords)"
    reach = 10 + 5 * any(w in (lead.get("notes") or "").lower() for w in WARM_WORDS)
    return fit, reach, ""


def leadgen(ctx: dict, leads: list[dict], min_score: int, cycle: str, feedback: str) -> tuple[list[dict], list[dict]]:
    """Returns (lead_updates, outreach drafts). Updates: {id, score, tier, reason, stage}."""
    updates, drafts = [], []
    for lead in leads:
        fit, reach, why_not = rule_score(lead, ctx)
        if why_not:
            updates.append({"id": lead["id"], "score": 0, "tier": "", "reason": why_not, "stage": "disqualified"})
            continue
        ch = CHANNELS.get(lead.get("channel") or "linkedin", CHANNELS["linkedin"])
        first = (lead.get("name") or "there").split()[0]
        notes = (lead.get("notes") or "").lower()
        fallback = {"pain": 12, "intent": 12 if any(w in notes for w in INTENT_WORDS) else 4,
                    "reason": f"Matches ICP on title/industry; {'shows intent signals' if 'raised' in notes or 'hiring' in notes else 'no recent intent signal'}.",
                    "message": f"Hi {first}, saw what you're building at {lead.get('company') or 'your company'}. "
                               "I've been writing about the same problem from the founder side. Open to connecting?"}
        user = (f"Cycle plan: {cycle}\nICP: {json.dumps((ctx.get('brief') or {}).get('icp', {}))}\n"
                f"Lead: {json.dumps({k: lead.get(k) for k in ('name', 'title', 'company', 'industry', 'notes')})}\n"
                "Score pain (0-25: how well their likely pain matches the founder's offer) and intent (0-20: recent "
                "activity like hiring, funding, posting on the topic). Give a one-line reason. Then write a "
                f"{ch.name} first-touch message, max {ch.dm_limit} chars: personal, reference something specific "
                f"about them, NO pitch, end with a light question.{_feedback(feedback)}\n"
                'JSON: {"pain": 0, "intent": 0, "reason": "...", "message": "..."}')
        r, ok = ask_json(_system("outbound SDR", ctx), user, fallback)
        pain = _bounded(r.get("pain"), 25, fallback["pain"])
        intent = _bounded(r.get("intent"), 20, fallback["intent"])
        score = fit + reach + pain + intent
        tier = "hot" if score >= 80 else "warm" if score >= min_score else ""
        updates.append({"id": lead["id"], "score": score, "tier": tier, "stage": "qualified" if tier else "disqualified",
                        "reason": f"fit {fit}/40 · pain {pain}/25 · intent {intent}/20 · reach {reach}/15 — {r.get('reason', '')}"})
        if tier:
            drafts.append({"service": "leadgen", "kind": "outreach", "channel": ch.key, "theme": tier,
                           "body": clip(str(r.get("message") or fallback["message"]), ch.dm_limit),
                           "limit": ch.dm_limit, "lead_id": lead["id"], "degraded": not ok, "_score": score,
                           "recipient": f"{lead.get('name')} ({lead.get('title')} at {lead.get('company')})", "first_name": (lead.get("name") or "").split(" ")[0], "company": lead.get("company") or ""})
    drafts.sort(key=lambda d: -d.pop("_score"))  # hot leads first
    return updates, drafts


def _bounded(v, hi: int, default: int) -> int:
    try:
        return max(0, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


# ---- Reply agent: lead replied -> meeting proposal --------------------------------------------
def reply(ctx: dict, lead: dict, their_reply: str) -> dict:
    ch = CHANNELS.get(lead.get("channel") or "linkedin", CHANNELS["linkedin"])
    first = (lead.get("name") or "there").split()[0]
    fallback = {"message": f"Thanks {first}, glad it resonated. Would a 20-minute call next week be useful? "
                           "Happy to share what's worked for us. Tuesday or Thursday afternoon?"}
    user = (f"The lead {lead.get('name')} ({lead.get('title')} at {lead.get('company')}) replied: \"{their_reply}\"\n"
            "Write a short, warm reply that answers them and proposes a 20-minute call with two time options. "
            'No hard sell. JSON: {"message": "..."}')
    out, ok = ask_json(_system("outbound SDR", ctx), user, fallback)
    return {"service": "leadgen", "kind": "meeting_proposal", "channel": ch.key, "theme": "replied",
            "body": clip(str(out["message"]), 1000), "limit": 1000, "lead_id": lead["id"], "degraded": not ok,
            "recipient": f"{lead.get('name')} ({lead.get('title')} at {lead.get('company')})", "first_name": (lead.get("name") or "").split(" ")[0], "company": lead.get("company") or ""}


# ---- Summary for the human approver ----------------------------------------------------------
def summarize(ctx: dict, cycle: str, kit: dict | None, items: list[dict], errors: dict) -> str:
    pending = [i for i in items if i["status"] == "pending"]
    blocked = [i for i in items if i["status"] == "blocked"]
    by_kind = {k: sum(i["kind"] == k for i in pending) for k in ("post", "profile_update", "outreach")}
    facts = (f"Plan: {cycle}\nReady for approval: {by_kind['post']} posts, {by_kind['profile_update']} profile updates, "
             f"{by_kind['outreach']} outreach messages. Blocked by guardrails: {len(blocked)}. "
             f"Degraded (template) drafts: {sum(bool(i['degraded']) for i in pending)}."
             + (f" Failed services: {', '.join(errors)}." if errors else ""))
    user = (f"Write a crisp summary (max 90 words) for the founder approving this week's drafts: what's ready, why it fits "
            f"their priorities, anything to double-check.\n{facts}\n"
            f"Positioning: {(kit or {}).get('positioning', '-')}\n"
            f"Sample: {(pending[0]['body'][:300] if pending else '-')}\n"
            'JSON: {"summary": "..."}')
    out, ok = ask_json(_system("account manager", ctx), user, {"summary": facts})
    return _no_slots(str(out["summary"])) if ok else facts


def _no_slots(text: str) -> str:
    """Drop template slots like '[ADDRESS]' a model leaves in founder-facing plans and summaries."""
    return re.sub(r"\s*\[[A-Z][A-Z_ ]{2,}\]", "", text)


# ---- Learning Agent: founder edits/rejections -> lessons in later prompts ---------------------
def lessons(tenant_id: str) -> str:
    events = db.rows("events", tenant_id)
    edits = [e["detail"] for e in events if e["kind"] == "edit"][:3]
    rejects = [e["detail"] for e in events if e["kind"] == "reject"][:3]
    if not edits and not rejects:
        return ""
    out = "LEARNED FROM THE FOUNDER'S PAST DECISIONS (follow these preferences):\n"
    for e in edits:
        out += f"- They rewrote: \"{e.get('before', '')[:200]}\" -> \"{e.get('after', '')[:200]}\"\n"
    for e in rejects:
        out += f"- They rejected: \"{e.get('body', '')[:200]}\"" + (f" because: {e['reason']}" if e.get("reason") else "") + "\n"
    return out
