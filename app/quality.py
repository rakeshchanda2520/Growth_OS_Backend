"""Quality gate between the agents and the human: deterministic guardrails -> LLM critic -> reviser.
A draft that still violates the policy after the revisions is BLOCKED and logged; it never reaches
the founder. Also holds the eval harness that measures baseline vs gated drafts."""
import json
import os
import re
import sys
import time
from difflib import SequenceMatcher

from . import db
from .channels import clip
from .llm import ask_json

PASS_SCORE = float(os.getenv("QUALITY_PASS", "8"))  # critic average a draft must reach before the reviser stops
MAX_REVISIONS = 2
RUBRIC = ["voice", "brand_fit", "specificity", "hook", "claims", "human"]
AI_CLICHES = ["delve", "in today's fast-paced", "game-changer", "game changer", "unlock the power",
              "navigate the landscape", "it's important to note", "elevate your", "tapestry", "revolutionize",
              "in conclusion", "synergy", "let that sink in", "here's the thing:", "buckle up"]
PLACEHOLDER = re.compile(r"\[[A-Z][A-Z_ ]{2,}\]|\{\{?\s*\w+\s*\}?\}|(?i:<(?:first ?name|name|company|person)>)")
EMOJI = re.compile("[\U0001F300-\U0001FAFF☀-➿\U0001F000-\U0001F2FF]")
DEFAULT_POLICY = {"deny_terms": [], "deny_patterns": [], "allow_topics": [],
                  "rules": {"no_promotional": True, "no_competitor_mentions": True, "max_hashtags": 3, "no_emojis": False}}


def _word(term: str) -> str:
    """Whole-word/phrase regex that also works for phrases ending in punctuation."""
    return rf"(?<!\w){re.escape(term)}(?!\w)"


def validate_policy(policy: dict) -> dict:
    """Normalise + reject bad regexes at save time (so the validator can never crash mid-run)."""
    p = {**DEFAULT_POLICY, **policy, "rules": {**DEFAULT_POLICY["rules"], **policy.get("rules", {})}}
    for pat in p["deny_patterns"]:
        re.compile(pat)  # raises re.error -> 422 at the API
    p["deny_terms"] = sorted({t.strip() for t in p["deny_terms"] if t.strip()}, key=str.lower)
    return p


def guardrails(text: str, kind: str, limit: int, policy: dict, competitors: list[str], past: list[str]) -> list[str]:
    """Deterministic checks. Never relies on the LLM, so a deny term can never slip through."""
    v, low, rules = [], text.lower(), policy.get("rules", {})
    if not text.strip():
        return ["empty draft"]
    for t in policy.get("deny_terms", []):
        if re.search(_word(t.lower()), low):
            v.append(f"denied term: {t}")
    for p in policy.get("deny_patterns", []):
        if re.search(p, text, re.I):
            v.append(f"denied pattern: {p}")
    if rules.get("no_competitor_mentions", True):
        v += [f"mentions competitor: {c}" for c in competitors if c and re.search(_word(c.lower()), low)]
    if len(re.findall(r"#\w+", text)) > rules.get("max_hashtags", 3):
        v.append(f"more than {rules.get('max_hashtags', 3)} hashtags")
    if rules.get("no_emojis") and EMOJI.search(text):
        v.append("contains emojis")
    v += [f"AI cliché: {c}" for c in AI_CLICHES if c in low]
    if PLACEHOLDER.search(text):  # "[PERSON_NAME]", "{{first_name}}", "<Company>": never send a template
        v.append(f"unfilled placeholder: {PLACEHOLDER.search(text).group(0)}")
    if len(text) > limit:
        v.append(f"over {limit} characters")
    if kind == "post" and any(SequenceMatcher(None, low, p.lower()).ratio() > 0.75 for p in past):
        v.append("too similar to a past post")
    return v


def sanitize(text: str, policy: dict, competitors: list[str], limit: int) -> str:
    """Deterministic auto-fix used when the LLM reviser is unavailable (mock / bad JSON)."""
    for t in policy.get("deny_terms", []) + competitors + AI_CLICHES:
        if t:
            text = re.sub(_word(t), "", text, flags=re.I)
    for p in policy.get("deny_patterns", []):
        text = re.sub(p, "", text, flags=re.I)
    keep = policy.get("rules", {}).get("max_hashtags", 3)
    tags = re.findall(r"#\w+", text)
    for tag in tags[keep:]:
        text = text.replace(tag, "", 1)
    if policy.get("rules", {}).get("no_emojis"):
        text = EMOJI.sub("", text)
    return clip(re.sub(r"[ \t]{2,}", " ", text), limit)


def critic(text: str, kind: str, ctx: dict) -> tuple[dict, bool]:
    """LLM judge: rubric scores 1-10 + promotional flag + actionable feedback."""
    brief = ctx.get("brief") or {}
    dims = RUBRIC + (["personalization"] if kind in ("outreach", "meeting_proposal") else [])
    fallback = {**{d: 8 for d in dims}, "promotional": False, "feedback": ""}
    user = (f"Score this {kind} draft 1-10 on each of {dims}. Calibrate: 9-10 = publish as is; 7-8 = good, minor "
            "polish; 5-6 = usable after edits; 3-4 = weak; 1-2 = wrong or off-brand. Most competent drafts land 6-8.\n"
            "voice = sounds like the founder (see voice/sample_hooks); brand_fit = on the pillars/allowed topics; "
            "specificity = concrete details, not platitudes; hook = first line earns attention; "
            "claims = 10 if every fact is in proof_points or the draft makes no factual claims, low if it invents "
            "numbers/clients/results; human = reads like a person, not AI"
            + ("; personalization = clearly written for this one person" if len(dims) > len(RUBRIC) else "") +
            ". promotional = true if it pitches, sells or uses marketing language. feedback = the 1-3 most important "
            f"concrete fixes.\nFounder voice: {brief.get('voice')}\nPillars: {brief.get('pillars')}\n"
            f"Allowed topics: {(ctx.get('policy') or {}).get('allow_topics')}\nProof points: {brief.get('proof_points')}\n"
            f"DRAFT:\n{text}\n"
            'JSON: {' + ", ".join(f'"{d}": 0' for d in dims) + ', "promotional": false, "feedback": "..."}')
    out, ok = ask_json("You are a fair, experienced editor and brand-safety reviewer. Reply with one JSON object only.",
                       user, fallback, role="judge")
    scores = {d: max(1, min(10, _num(out.get(d), 8))) for d in dims}
    promo = out.get("promotional")
    return {"scores": scores, "promotional": promo is True or str(promo).lower() == "true",
            "feedback": str(out.get("feedback", ""))}, ok


def revise(text: str, draft: dict, violations: list[str], feedback: str, ctx: dict) -> tuple[str, bool]:
    from .agents import _system  # shared system prompt with brief + policy + lessons
    to = f"It is a message to {draft['recipient']}; address them by first name. " if draft.get("recipient") else ""
    user = (f"Rewrite this {draft['kind']} for {draft['channel']} (max {draft['limit']} characters). Keep the idea and "
            f"the founder's voice. {to}Never leave placeholders like [NAME]. Fix ALL of these:\n- "
            + "\n- ".join(violations + ([feedback] if feedback else [])) +
            f"\nDRAFT:\n{text}\n" + 'JSON: {"body": "..."}')
    out, ok = ask_json(_system("senior editor", ctx), user, {"body": ""})
    body = str(out.get("body") or "").strip()
    return (clip(body, draft["limit"]), True) if ok and body else (text, False)


def unsupported_numbers(text: str, ctx: dict) -> list[str]:
    """Claim checker, deterministic: every figure in a draft must appear in what the founder told us
    (brief + onboarding profile). Small-model judges miss or invent these, so the hard block is code;
    the critic's 'claims' score stays as advice."""
    known = json.dumps(ctx.get("brief") or {}) + json.dumps((ctx.get("tenant") or {}).get("profile") or {})
    num = r"(?<![\w#:])\d+(?:[.,]\d+)?"
    not_a_claim = r"(?![.,]?\d)(?!\s?-?\s?(?:min|minute|hour|hr|am|pm|:))"  # durations/times are scheduling, not claims
    nums = set(re.findall(num, known))
    return sorted({n for n in re.findall(num + not_a_claim, text, re.I) if n not in nums and len(n) > 1})


NAME_SLOT = re.compile(r"\[(?:PERSON_?NAME|FIRST_?NAME|NAME|RECIPIENT|LEAD_?NAME|CONTACT)\]|\{\{?\s*(?:first_?name|name)\s*\}?\}|<(?:first ?name|name|person)>", re.I)
COMPANY_SLOT = re.compile(r"\[(?:COMPANY|COMPANY_?NAME|ORG)\]|\{\{?\s*company\s*\}?\}|<company>", re.I)


def fill_slots(text: str, draft: dict) -> str:
    """Models (or provider-side redaction) sometimes write 'Hi [PERSON_NAME]'. We know who it's for: fill it in."""
    if draft.get("first_name"):
        text = NAME_SLOT.sub(draft["first_name"], text)
    if draft.get("company"):
        text = COMPANY_SLOT.sub(draft["company"], text)
    return text


def _drop_invented_figures(body: str, draft: dict, policy: dict, competitors: list, past: list, ctx: dict):
    """Last-resort claim fix: remove only the sentences that carry an invented figure. Keep the draft if what's
    left is clean and still substantial; otherwise it stays blocked (an invented number never reaches the founder)."""
    bad = set(unsupported_numbers(body, ctx))
    sentences = re.split(r"(?<=[.!?])\s+", body.strip())
    kept = " ".join(s for s in sentences if not any(re.search(rf"(?<![\w#:]){re.escape(n)}(?![\d])", s) for n in bad))
    v = guardrails(kept, draft["kind"], draft["limit"], policy, competitors, past)
    v += [f"unsupported number: {n}" for n in unsupported_numbers(kept, ctx)]
    if kept and not v and len(kept) >= 0.5 * len(body) and len(kept) >= 60:
        return kept, []
    return body, [f"unsupported number: {n}" for n in sorted(bad)]


def gate(draft: dict, ctx: dict, past: list[str]) -> dict:
    """Run one draft through guardrails + critic + reviser. Returns the draft with status pending|blocked."""
    policy = ctx.get("policy") or DEFAULT_POLICY
    competitors = (ctx.get("brief") or {}).get("competitors", [])
    body, degraded, revisions = fill_slots(draft["body"], draft), bool(draft.get("degraded")), 0
    while True:
        violations = guardrails(body, draft["kind"], draft["limit"], policy, competitors, past)
        review, ok = critic(body, draft["kind"], ctx)
        degraded = degraded or not ok
        if review["promotional"] and policy.get("rules", {}).get("no_promotional", True):
            violations.append("promotional tone")
        violations += [f"unsupported number: {n}" for n in unsupported_numbers(body, ctx)]
        score = round(sum(review["scores"].values()) / len(review["scores"]), 1)
        if (not violations and score >= PASS_SCORE) or revisions >= MAX_REVISIONS:
            break
        revisions += 1
        new, ok = revise(body, draft, violations, review["feedback"], ctx)
        body = fill_slots(new, draft) if ok else sanitize(body, policy, competitors, draft["limit"])
        degraded = degraded or not ok
    if violations and all(v.startswith("unsupported number") for v in violations):
        body, violations = _drop_invented_figures(body, draft, policy, competitors, past, ctx)
    return {**draft, "body": body, "score": score, "scores": {**review["scores"], "revisions": revisions},
            "violations": violations, "degraded": degraded, "status": "blocked" if violations else "pending",
            "feedback": review["feedback"]}


def _num(v, default):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


# ---- Eval harness: baseline (no gate) vs improved (gate) -------------------------------------
def run_eval(tenant_id: str, n: int = 5) -> dict:
    from .agents import content, lessons  # local import: agents imports nothing from here
    t = db.get_tenant(tenant_id)
    brief = (db.latest_brief(tenant_id) or {}).get("brief") or {}
    ctx = {"brief": brief, "policy": t["policy"] or DEFAULT_POLICY, "lessons": lessons(tenant_id)}
    channel = (t["channels"] or ["linkedin"])[0]
    drafts = content(ctx, channel, n, "Evaluation run", "", [])
    rows = []
    for d in drafts:
        base_review, _ = critic(d["body"], "post", ctx)
        base_v = guardrails(d["body"], "post", d["limit"], ctx["policy"], brief.get("competitors", []), [])
        gated = gate(d, ctx, [])
        final_review, _ = critic(gated["body"], "post", ctx)
        rows.append({"theme": d["theme"], "baseline": base_review["scores"], "baseline_violations": len(base_v),
                     "improved": final_review["scores"], "improved_violations": len(gated["violations"]),
                     "revisions": gated["scores"]["revisions"], "blocked": gated["status"] == "blocked",
                     "baseline_body": d["body"], "improved_body": gated["body"]})

    def avg(side, dim):
        return round(sum(r[side][dim] for r in rows) / max(1, len(rows)), 2)

    report = {"tenant_id": tenant_id, "created": time.time(), "n": len(rows), "channel": channel,
              "table": [{"metric": d, "baseline": avg("baseline", d), "improved": avg("improved", d)} for d in RUBRIC]
              + [{"metric": "violations", "baseline": sum(r["baseline_violations"] for r in rows),
                  "improved": sum(r["improved_violations"] for r in rows)},
                 {"metric": "pass rate %", "baseline": _pct(rows, "baseline", "baseline_violations"),
                  "improved": _pct(rows, "improved", "improved_violations")}],
              "rows": rows}
    (db.DATA_DIR / f"eval_{tenant_id}.json").write_text(json.dumps(report, indent=1))
    return report


def _pct(rows, side, vkey):
    ok = sum(1 for r in rows if not r[vkey] and sum(r[side][d] for d in RUBRIC) / len(RUBRIC) >= PASS_SCORE)
    return round(100 * ok / max(1, len(rows)))


def run_eval_job(tenant_id: str) -> dict:
    """Background entry point: a failed eval is recorded (and shown in the UI) instead of vanishing."""
    f = db.DATA_DIR / f"eval_{tenant_id}.json"
    f.write_text(json.dumps({"status": "running", "created": time.time()}))
    try:
        return run_eval(tenant_id)
    except Exception as e:
        f.write_text(json.dumps({"status": "failed", "created": time.time(), "error": f"{type(e).__name__}: {e}"[:400]}))
        raise


def latest_eval(tenant_id: str) -> dict | None:
    f = db.DATA_DIR / f"eval_{tenant_id}.json"
    return json.loads(f.read_text()) if f.exists() else None


if __name__ == "__main__":  # python -m app.quality <tenant_id>
    rep = run_eval(sys.argv[1])
    print(f"{'metric':<14}{'baseline':>10}{'improved':>10}")
    for r in rep["table"]:
        print(f"{r['metric']:<14}{r['baseline']:>10}{r['improved']:>10}")
