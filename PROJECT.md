# Growth OS — Project Overview

A done-for-you portal where an **agency** runs **content marketing, personal branding and outbound lead generation** for busy founders and executives.

The founder does about two minutes of onboarding, then approves one batch of drafts per week with one tap each. A team of AI agents under a LangGraph supervisor does everything else. **Nothing is posted or sent unless someone has approved it.**

> **Launch target:** 12 clients next month, each on any combination of the three services.

The project ships as **two independent repositories**:

| Repo | Folder | Stack | Deploys as |
|------|--------|-------|------------|
| `growth-os-backend` | `backend/` | Python 3.11, FastAPI, LangGraph, SQLite | API service (`uvicorn app.main:app`) |
| `growth-os-frontend` | `frontend/` | Node ≥18, zero dependencies, vanilla JS SPA | Web service (`node server.js`); proxies `/api` to `API_URL` |

---

## 0. Discovery: requirements and decisions

### 0.1 Build constraints
1. Three services: **content marketing, personal branding and lead generation**.
2. Channels: **LinkedIn and X**, extendable to others.
3. An **outbound** lead-gen funnel with minimal human input and **HITL (human-in-the-loop) approval at the summary step**.
4. **Multi-tenant**, with tenant-based isolation.
5. The LLM is **Ollama or OpenRouter**. Each integration is separate and pluggable.
6. **FastAPI** endpoints, organised by service.
7. Onboarding material (profile, posts, brand) becomes **skills** that are used in every response.
8. **Python and LangGraph**. The system is multi-agent, orchestrated by a **supervisor**. Each service agent is called only if it is part of the client's plan.
9. A **Node.js** frontend with clean UI and UX.

### 0.2 Stakeholder answers (validated)

| Topic | Decision |
|-------|----------|
| Channels | LinkedIn and X, chosen to match the client's industry |
| Autonomy | Done-for-you, light touch: **the founder approves before anything goes out** |
| Lead gen | **Outbound first.** Outreach goes out; when a lead replies, a follow-up proposes a meeting. |
| Data | Mock and synthetic data are fine for the demo |
| Services | Sold as **any bundle of the 3**. The agency selects them at signup, as plugins that can be switched on or off. |
| Founder UX | The founder sees **outcomes** (approvals, calendar, results), never agents or orchestration |
| Onboarding | Minimal. **Paste one link** (LinkedIn profile, LinkedIn company page, X profile or website). The **Research Agent reads the public page**, autofills the form and learns the voice from the real posts. The founder confirms. |
| Content filters | Per-client **allow and deny lists**, and **never promotional** |
| Research | A Research Agent studies the industry, competitors and the client's **current strategic priorities**. Content and lead gen both use its output. |
| Cadence | **Posts per week per channel** is part of what counts as success |
| Differentiator | "Bar-raiser" agents, plus **measured** proof that they improve quality |

### 0.3 Assumptions (flagged)
- **Approvals.** Every outward action needs approval: posts, profile updates, DMs and meeting proposals.
- **Link reading, not scraping.** The app reads only the one public page the user pastes, like a link preview: honest user agent, no login, no crawling, no workaround when a site says no. Tested in December 2026:
  - LinkedIn company pages return structured company data plus about 10 recent posts.
  - LinkedIn personal profiles sometimes return the About text, job titles and recent posts, and sometimes refuse with HTTP 999. When they refuse, the user is asked to paste the text instead.
  - X profiles return the name and bio.
  - Websites return their own copy.
- **No live posting.** Publishing needs each client's OAuth connection (LinkedIn's `w_member_social` permission, X pay-per-use credits).
- **Policy ownership.** The agency owns the guardrail policy. The founder can add deny terms. Changing the policy re-checks every pending draft.
- **Strategy Brief.** The founder confirms it once. Autopilot (scheduled cycles) only starts after that confirmation.

### 0.4 MVP priorities
- **Must:** lean onboarding with the Research Agent; service plugins; AI drafts; guardrails; the approval inbox; the outbound funnel; the ops dashboard; tenant isolation.
- **Should:** edit-then-approve, approve-all, the critic and reviser loop, the learning loop, the cadence calendar, the eval harness.
- **Later:** real LinkedIn/X OAuth publishing, engagement analytics, billing, inbound leads, opt-in auto-approval, email digests.

---

## 1. How each constraint is met

| Constraint | Design |
|-----------|--------|
| Any bundle of services | **Plugin registry** (`graph.py`). Each plugin has `name`, `depends_on` and `run(state)`, and the supervisor loads only the tenant's `services`. Order comes from a topological sort (`graphlib`) over `depends_on`. If one plugin fails, it is recorded in the run's `errors` and the other plugins still finish. |
| Shared research | The **Research Agent is a base layer**, not a service you switch off. Its versioned **Strategy Brief** feeds every plugin, so a client with only lead gen still gets ICP research. |
| Extendable channels | **Channel registry** (`channels.py`). It holds character limits, house style, profile fields, default cadence and the `publish()` adapter. Adding a channel means adding one entry. |
| Outbound funnel | Each lead goes through: hard filter → hybrid score → tier → personalised draft. A reply leads to a meeting-proposal draft. Every message is checked by the quality gate and approved by the founder. |
| HITL at the summary | The graph pauses at `interrupt()` after the summary. The founder decides on each item, or uses approve-all, or asks for changes (which triggers a revision loop). `publish()` **refuses anything that hasn't been approved**. |
| Content filters | Guardrails are enforced twice: (1) the policy is written into every prompt, and (2) a deterministic validator plus an LLM judge checks every draft. A failing draft is revised up to 2 times. If it still fails, it is **blocked and logged**. |
| Multi-tenancy | Each tenant has its own API key, stored hashed. Every `db.*` call requires `tenant_id`. Run threads are looked up within the tenant. A test proves tenants can't see each other's data. |
| Pluggable LLM | `PROVIDERS = {ollama, openrouter, mock}`. Agents only call `ask_json()`. |
| Onboarding → skills | The Strategy Brief is the skill file, and it is injected into every agent prompt. The founder's edits and rejections are turned into lessons that are added to later prompts. |
| Founder touches almost nothing | The founder portal shows Approvals, Calendar, Results and Brand, and nothing else. |

---

## 2. High-level architecture

```
  growth-os-frontend (Node)                         growth-os-backend (Python)
 ┌────────────────────────────┐   /api proxy   ┌──────────────────────────────────────────────┐
 │ Founder portal             │ ─────────────► │ FastAPI  main.py                             │
 │  Approvals·Calendar·Results│                │  auth: X-API-Key (founder)                   │
 │  ·Brand                    │                │        X-Admin-Key + X-Tenant-Id (agency)    │
 │ Agency console             │                │  pydantic validation, role checks            │
 │  Clients(ops)·Setup·Brief· │                └───┬───────────────┬───────────────┬──────────┘
 │  Runs·Inbox·Calendar·Leads·│                    │ dispatch      │ tenant-scoped │ approve /
 │  Results·Quality           │                    ▼               ▼  reads/writes │ edit / reject
 └────────────────────────────┘          ┌──────────────────┐ ┌──────────────────┐ │
                                         │ graph.py         │ │ db.py (SQLite)   │◄┘
                                         │ LangGraph cycle  │ │ tenants, briefs, │
                                         │ (thread pool =   │ │ runs, items,     │
                                         │  job queue)      │ │ leads, events    │
                                         └───────┬──────────┘ │ + checkpoints.db │
          scheduler.py (every 60s, per tenant)   │            └──────────────────┘
          approved posts → calendar slots        │
          due items → channels.publish() (gate)  │
          buffer < 7 days → start a cycle        │
                                                 ▼
   research ─► supervisor ─► [enabled plugins in depends_on order: brand → content, leadgen]
                  ▲    └──────────────► quality (per draft: guardrails → critic → reviser ≤2)
                  │                        └─► summarize ─► review ⏸ interrupt()
                  └──── revise (feedback) ◄───────────────────────┤
                                                                  └─ all items decided ─► finalize
        agents.py: research · plan · brand · content · leadgen · reply · summary · lessons
        quality.py: guardrails · critic · reviser · gate · eval harness
        llm.py: Ollama | OpenRouter | Mock          channels.py: LinkedIn | X (+ publish stub)
```

### 2.1 Agents

| Layer | Agent | What it does |
|-------|-------|--------------|
| Base | **Research** | Reads the pasted link (`sources.py`). Turns profile, bio, About text, the **real posts** and priorities into a **versioned Strategy Brief**. Voice, tone and hooks come from *how* they write; pillars and themes from *what* they write about. Up to 3 real posts are saved as `voice_samples`; writers imitate their rhythm, and the repetition guard stops drafts from copying them. Other brief fields: voice, tone rules, pillars, past topics, audience, industry trends, competitors, content themes, priorities, ICP, offer, proof points, talking points and things to avoid. Refreshed when the founder edits priorities, or automatically once it is more than 7 days old. |
| Base | **Supervisor** | Writes the cycle brief, runs the enabled plugins in dependency order and isolates any that fail |
| Plugin | **Brand** | Positioning, pillars and per-channel profile rewrites (`profile_update` items) |
| Plugin | **Content** | One week of posts per channel, matching the cadence, each tagged with a theme |
| Plugin | **Lead Gen** | Filters and scores leads, assigns a tier, and drafts personalised first-touch DMs (`outreach` items) |
| Funnel | **Reply** | When a lead replies, drafts a `meeting_proposal` |
| Bar-raiser | **Guardrail Checker** | Deterministic checks: deny terms, deny regex patterns, hashtag limit, emojis, competitor names, channel length, AI clichés (the "de-AI" check), similarity to past posts (the repetition check), and unfilled placeholders such as `[PERSON_NAME]`. For DMs, name and company slots are first filled from the lead record, so a template can never be sent. |
| Bar-raiser | **Critic** (LLM judge) | Scores each draft 1–10 on voice, brand fit, specificity, hook, claims and human-ness, plus personalisation for outreach. Also flags promotional tone. |
| Bar-raiser | **Claim Checker** | Deterministic: any figure in a draft that isn't in the brief or the founder's profile is a violation, so invented numbers are blocked. Durations and clock times are exempt. Testing on gemma4:e2b showed the LLM judge was too unreliable to block on: it flagged real proof points. Its claims score is now advisory only. |
| Bar-raiser | **Reviser** | Rewrites any draft that has violations or an average score below 8, using the critic's feedback. Up to 2 revisions. |
| Bar-raiser | **Learning** | Turns the founder's edits (before → after) and rejections into lessons for later prompts |
| After | **Summary** | Writes the executive summary for the approver |
| After | **Scheduler / Publisher** | Puts approved posts into calendar slots, publishes items when they are due, sends approved DMs and starts the next cycle when the buffer runs low |

Hook optimisation (several hooks generated and the best kept) is deferred. The critic's hook score and the reviser cover it for now.

---

## 3. End-to-end flow

### 3.1 Signup and onboarding (about 2 minutes for the founder)
1. **Agency creates the client.** `POST /api/admin/tenants` takes `{name, services, channels}`. The founder's API key is shown **once** and only its SHA-256 hash is stored.
2. **Founder (or agency) onboards.** `POST /api/onboarding`:
   - **Required:** `name`, `company`, `bio`, `profile_url`
   - **Optional:** `profile_text` (pasted), `posts`, `priorities`, `target_customers`
3. **Research Agent** produces **Strategy Brief v1**.
4. **Founder confirms.** The confirm screen asks "Does this look right?" (`POST /api/brief/confirm`). If the founder edits priorities, a new brief version (v+1) is generated.
5. **Agency configures the client.** Services, channels, cadence (per channel: posts per week, days, time, plus a timezone), lead thresholds, autopilot, and the guardrail policy.

### 3.2 A cycle
A cycle starts when the agency clicks Run or when the scheduler sees the buffer running low.

1. **Research** refreshes the brief if it is missing or stale.
2. **Supervisor** writes the cycle brief, then runs the plugins: **brand → content, leadgen**.
3. **Quality gate**, applied to each draft in turn:
   1. Guardrail violations? Critic flags promotional tone? An unsupported number? Average score below 8? If any of these, the reviser rewrites the draft (up to 2 times).
   2. Still violating after that: the draft is **blocked** and a violation event is logged. It never reaches the founder.
   3. Otherwise the draft becomes **pending** and shows its scores.
   4. If the template fallback was used, the draft is marked **degraded**. This is never hidden.
4. **Summarize** writes the summary. Run status becomes `awaiting_approval`.
5. **Review ⏸** is a LangGraph `interrupt()`. The state is checkpointed in SQLite, so it survives a restart.
   - The founder approves, edits and approves, or rejects each item, or uses approve-all. When no pending items are left, the graph resumes and the run is `completed`.
   - Or the founder asks for changes with feedback. The run's pending drafts are superseded, and the supervisor re-runs the plugins with that feedback. Items already approved are kept.

### 3.3 Approval gate
- Item lifecycle: `pending → approved → scheduled → published`. Side states are `rejected` and `blocked`.
- `channels.publish(item)` raises an error unless the item is `approved` or `scheduled`.
- The founder inbox shows cards with:
  - the channel badge, item kind and theme
  - the body (editable)
  - the quality score and a degraded flag if set
  - Approve, Edit, Reject and **Approve all** buttons
- Every decision is logged as an event. These events feed the Learning agent and the metrics.

### 3.4 Outbound funnel

```
new ─► qualified (hot ≥80 | warm ≥ min_score) ─► contacted ─► replied ─► meeting_proposed ─► meeting ─► won
  └──► disqualified (kept for audit, with a reason)
```

**Sources.** In the demo, leads come from a CSV/JSON import or synthetic seed data. In production they would come from Apollo, Sales Navigator exports or Clay. Every source lands through the same `POST /api/leads`.

**Hard filter.** A lead is disqualified if any of these is true:
- it is on the deny list
- it is a competitor
- it has no reachable handle
- it has no overlap with the ICP

**Hybrid score (0–100).** The founder sees a one-line reason for each score.

| Signal | Weight | Computed by |
|--------|--------|-------------|
| ICP fit: title 20, industry 12, keywords 8 | 40 | Rules |
| Pain or need match with the offer | 25 | LLM |
| Intent or activity (hiring, funding, posting on the topic) | 20 | LLM |
| Reachability and warmth: handle 10, mutual/engaged 5 | 15 | Rules |

**Message flow.**
- `max_leads` caps each cycle to protect the founder's reputation and stay within platform limits. Hot leads are handled first.
- Approved outreach is sent on the next scheduler tick, and the lead becomes `contacted`.
- `POST /api/leads/{id}/reply` (also a **Simulate reply** button in the demo) moves the lead to `replied` and drafts a meeting proposal. Once that is approved and sent, the lead becomes `meeting_proposed`.
- The agency moves leads to `meeting` and `won` by hand.

### 3.5 Cadence and calendar
- **Settings:** `cadence = {channel: {per_week, days[0–6], time "HH:MM"}}` plus `timezone`.
- **Defaults:** LinkedIn 3 per week (Mon, Wed, Fri at 09:00). X 5 per week (Mon–Fri at 12:00).
- **Scheduling:** the scheduler puts approved posts into the earliest free slots, in order, so pillars stay spread across the week.
- **Buffer rule:** if less than 7 days of approved content is scheduled, autopilot is on, the brief is confirmed, and no cycle is open, the scheduler starts a cycle. Clients without the content service (brand or lead gen only) get one cycle a week.
- **Cadence health:** posts scheduled in the next 7 days ÷ posts planned. This appears on the ops dashboard.

---

## 4. Guardrail policy (per tenant)

```json
{
  "deny_terms":    ["crypto", "guaranteed returns"],
  "deny_patterns": ["\\b\\d+% off\\b", "limited time"],
  "allow_topics":  ["leadership", "developer productivity"],
  "rules": {"no_promotional": true, "no_competitor_mentions": true, "max_hashtags": 3, "no_emojis": false}
}
```

- **Deny terms and patterns:** deterministic. Terms match on word boundaries; patterns are regex and are validated when the policy is saved. These checks never rely on the LLM.
- **Allow topics:** soft. They steer the prompts, and the critic scores brand fit against them.
- **Fuzzy rules** (promotional tone): the critic acts as an LLM judge.
- **Coverage:** posts, profile updates, outreach and meeting proposals.
- **Policy changes:** saving the policy re-checks every pending item. Items that now fail are blocked and logged.

---

## 5. The eval harness
- **Agency action:** run **Quality → Run eval** (`POST /api/evals`). It takes up to 5 themes from the client's brief and drafts one post per theme twice:
  - **baseline:** one LLM draft, no quality gate
  - **improved:** the same draft passed through the gate (guardrails, critic, reviser)
- **Scoring:** the critic scores both versions. The output is a before/after table of average rubric scores, violation counts and pass rate. It is stored in the backend's `data/` folder and shown in the UI. To run it from the command line: `python -m app.quality <tenant_id>`.
- **Caveat:** by default the same model writes and judges. Set `LLM_JUDGE_MODEL` so a stronger model does the judging.
- **Over time:** the founder's edit rate on the Results page should fall as the Learning loop works.

---

## 6. Success metrics (`GET /api/metrics`, plus the ops overview)

| Layer | Metric |
|-------|--------|
| Client outcomes | Posts published on schedule; funnel conversion (contacted → replied → meeting) |
| Founder effort | Onboarding under 5 minutes; approval rate; **edit rate**; reject rate |
| Agency efficiency | Clients per operator (ops view); block rate; degraded rate; cost per client (later) |
| Cadence | Cadence health (scheduled in the next 7 days ÷ planned) at 95% or more; buffer of at least 7 days; adherence (published on time ÷ due) at 95% or more |

**Launch targets:**
- all 12 clients onboarded with no hand-holding
- at least 80% of drafts approved with little or no editing
- **0 policy-violating posts published**
- first meetings from outbound within 4–6 weeks

---

## 7. Multi-tenancy and roles

| Role | Authenticates with | Can do |
|------|--------------------|--------|
| **Agency** | `X-Admin-Key` (plus `X-Tenant-Id` when acting on a client) | Create clients, set services, settings and policy, run cycles, run evals, see all clients |
| **Founder** | `X-API-Key` | Onboard, confirm the brief, decide on items, add deny terms, read the calendar and results |

**Isolation rules:**
- `db.insert/rows/get/update(table, tenant_id, …)` makes `tenant_id` a required argument and puts it in every `WHERE`.
- A run is reachable only through the tenant-scoped run lookup.
- Agents load context only for the `tenant_id` in their run state.
- `tests/test_app.py` checks that tenant B cannot read or act on tenant A's data.

**Scale path:** move to Postgres with row-level security, and to a Redis/RQ worker for runs and publishing. The `db.*` API and `dispatch()` keep the same shape.

---

## 8. Pluggable LLM and channels

**Choose the model in the UI.** Agency → **AI model**:
- **Provider:** OpenRouter (cloud, one API key), Ollama (local) or Offline demo.
- **Model:** a live OpenRouter catalogue to search, or your installed Ollama models.
- **Optional:** a stronger judge model.
- **Save & test:** sends a tiny prompt through the writer and the judge, and reports speed or the exact error.

Changes apply from the next agent step, with no restart. The OpenRouter key is **write-only**: it's saved on the server and only a `…1234` hint is ever returned.

The env vars below are just the defaults until something is saved in the UI:

| Env var | Values |
|---------|--------|
| `LLM_PROVIDER` | `ollama` (default), `openrouter`, or `mock` (offline: every agent uses its template fallback, and the output is marked degraded) |
| `LLM_MODEL` | e.g. `gemma4:e2b` for Ollama, `openai/gpt-4o-mini` for OpenRouter |
| `OLLAMA_URL`, `OPENROUTER_API_KEY` | Connection settings |
| `LLM_JUDGE_PROVIDER`, `LLM_JUDGE_MODEL` | Optional stronger model for the Critic, used as the judge (defaults to the writer model) |
| `QUALITY_PASS` | Critic average (1–10) a draft must reach before the reviser stops (default 8) |

**Why a separate judge.** In local testing, `gemma4:e2b` wrote solid briefs, scored leads sensibly and flagged promotional tone correctly. As a rubric judge, though, it was unreliable: it scored a specific, personal DM lower than a pitchy one. Because of this, every hard block is deterministic code (deny lists, claims, length, clichés, repetition) plus the promotional flag. Rubric scores only decide whether a draft gets revised. For production, point the judge at a stronger model.

- **New provider:** one class with `model` and `chat(messages, json_mode) -> str`, registered in `PROVIDERS`.
- **New channel:** one `Channel(...)` entry. Implement the real API call in `publish()`.

---

## 9. Weakest components and their fixes

1. **Execution layer** (publishing, scheduling, background runs).
   - **Now:** an in-process thread pool acts as the job queue. On restart, runs that were in flight resume from their last LangGraph checkpoint, and paused approvals survive. A 60-second scheduler thread handles slots and publishing. Publishing is idempotent: items are published once, by item id, and the stub returns a deterministic external id.
   - **Next:** Redis/RQ workers; per-tenant OAuth token storage; retries with backoff; rate-limit handling; Postgres.
2. **Quality layer** (between the agents and the human).
   - **Now:** the full quality gate is built (guardrails, critic, reviser, block and log), with degraded flags, the learning loop and the eval harness.
   - **Built:** a separate judge model (`LLM_JUDGE_MODEL`). **Next:** generating several hooks and keeping the best; a golden dataset for evals.

**Deferred:** the SQLite write lock under concurrency, LLM cost tracking per tenant, and run tracing and observability.

---

## 10. API reference (`/api`)

| Method | Path | Role | Purpose |
|--------|------|------|---------|
| GET | `/meta` | – | Services, channels, funnel stages, active LLM |
| POST | `/admin/clients` | agency | **One-step new client:** `{link, services, channels, timezone, name?}`. Reads the link, creates the client with autopilot on, researches the brief in the background, and returns the founder key (shown once). If the link can't be read, it asks for a name. |
| POST, GET | `/admin/tenants` | agency | Create a client manually (key shown once); list clients |
| GET, PUT | `/admin/llm` | agency | AI model settings. The key is write-only; an empty key field keeps the saved key; `clear_key` removes it. |
| POST | `/admin/llm/test` | agency | Tests the saved writer and judge models, with timing |
| GET | `/admin/llm/openrouter-models` | agency | Live OpenRouter model IDs (cached for 1 hour) |
| GET | `/admin/setup-status` | agency | The Get started checklist: model tested, client added, brief confirmed, first drafts shipped |
| GET | `/admin/overview` | agency | Ops dashboard: every client's services, pending/blocked/scheduled/published counts, leads, cadence health and last run |
| GET | `/me` | both | Tenant record and caller role |
| PUT | `/settings` | agency | Services, channels, cadence, timezone, goal, `min_score`, `max_leads`, autopilot |
| POST | `/sources/preview` | both | `{url}` → reads the public page and returns autofill fields: posts found, industry, size, website. Returns `blocked` plus a note when a site refuses. |
| POST | `/onboarding` | both | Required fields → Research → brief. If nothing was pasted, the link is read automatically. |
| GET, PUT | `/brief` | both | Latest brief; PUT priorities → new version |
| POST | `/brief/confirm` | both | Founder confirmation (enables autopilot) |
| GET, PUT | `/policy` | both | Guardrail policy (founders may only add deny terms); saving re-checks pending items |
| POST, GET | `/runs` | agency / both | Start a cycle; list cycles |
| GET | `/runs/{id}` | both | Status, summary, brand kit, errors |
| POST | `/runs/{id}/revise` | both | HITL: request changes with feedback |
| GET | `/items?status=&service=` | both | Inbox and history |
| POST | `/items/{id}/decision` | both | `{action: approve \| edit \| reject, body?}` |
| POST | `/items/approve-all` | both | Batch approve |
| GET | `/services/{content\|brand\|leadgen}` | both | Per-service outputs |
| GET | `/calendar` | both | Scheduled and published slots for the next 14 days, plus the plan |
| POST, GET | `/leads` | agency / both | Import leads (max 500 per request); list leads |
| PATCH | `/leads/{id}` | agency | Move a lead's stage |
| POST | `/leads/{id}/reply` | both | Simulate a reply → meeting-proposal draft |
| GET | `/metrics` | both | Funnel, rates, cadence |
| GET | `/events` | both | Audit log: violations, blocks, decisions, publishes |
| POST, GET | `/evals` | agency / both | Run the eval; latest before/after table |

Run statuses: `running → awaiting_approval → completing → completed`, or `failed`. A revision returns the run to `running`. If no draft passes the gate, the run goes straight to `completed`.

Item statuses: `pending → approved → scheduled → published`, or `rejected` / `blocked`. Drafts replaced by a revision are marked `rejected` and logged with a `superseded` event.

---

## 11. Data model (SQLite: `data/growth.db`, plus LangGraph's `data/checkpoints.db`)

| Table | Columns |
|-------|---------|
| `tenants` | id, name, key_hash, services, channels, cadence, timezone, settings{goal, min_score, max_leads, autopilot}, policy, profile, created |
| `briefs` | id, tenant_id, version, brief, confirmed, created |
| `runs` | id, tenant_id, status, services, summary, result{cycle_brief, brand, errors, stats}, error, created, updated |
| `items` | id, tenant_id, run_id, service, kind (post / profile_update / outreach / meeting_proposal), channel, theme, body, status, score, scores, violations, degraded, lead_id, scheduled_at, external_id, created |
| `leads` | id, tenant_id, name, title, company, industry, channel, handle, notes, score, tier, reason, stage, created |
| `events` | id, tenant_id, item_id, kind (violation / blocked / approve / edit / reject / publish / reply), detail, created |
| `settings` | key, value. Agency-wide settings: `llm` (provider, model, key, judge) and `llm_verified`. The key is stored in plain text in this MVP; move it to a secrets manager before multi-server deployment. |

---

## 12. Frontend (Node, zero dependencies)

- `server.js` uses only Node's built-in `http` module. It serves `public/` and proxies `/api/*` to `API_URL`, so the browser stays same-origin and the backend needs no CORS setup.
- The SPA is a single `app.js`. Every user or LLM string goes through `esc()` before it is rendered.
- The layout is responsive and keyboard-focusable.

**Founder portal** (never mentions agents or services)
- **Approvals**: a badge with the pending count, the brief confirmation card, item cards and Approve all
- **Calendar**: the next 14 days, by channel
- **Results**: the funnel, posting health, approval and edit rates
- **Brand**: the brief, priorities editing and deny terms. The first visit shows the 4-field onboarding form instead.

**Agency console** (has a client switcher and a "View as founder" toggle)
- **All clients**: a 4-step **Get started** checklist until setup is complete, the ops dashboard, and the one-step **New client** form (a link plus the services they bought)
- **AI model**: provider, model, OpenRouter key, judge, Save & test
- **Setup**: services, channels, cadence, timezone, thresholds, autopilot, onboarding, policy
- **Brief**
- **Runs**: start a cycle, live status, summary, brand kit, errors, request changes
- **Inbox**
- **Calendar**
- **Leads**: CSV paste, a table with score, tier and reason, stage control, Simulate reply
- **Results**
- **Quality**: eval before/after, the events log

---

## 13. File structure (kept small on purpose)

```
Growth OS/
├── PROJECT.md                       this file
├── backend/                         ← repo: growth-os-backend
│   ├── README.md                    setup and run
│   ├── requirements.txt
│   ├── .env.example
│   ├── .gitignore
│   ├── app/
│   │   ├── main.py                  FastAPI routes, auth and roles, validation, startup (scheduler, seed)
│   │   ├── db.py                    SQLite schema and tenant-scoped data access
│   │   ├── llm.py                   provider registry: Ollama, OpenRouter, Mock; ask_json
│   │   ├── channels.py              channel registry, calendar slots, publish() approval gate
│   │   ├── agents.py                research, plan, brand, content, leadgen, reply, summary, lessons
│   │   ├── quality.py               guardrails, critic, reviser, gate, eval harness
│   │   ├── graph.py                 plugin registry, LangGraph supervisor, HITL interrupt, dispatch
│   │   ├── scheduler.py             tick: slotting, publishing, funnel moves, buffer refill
│   │   ├── sources.py               link reader: one public page, SSRF-guarded, LinkedIn/X/website parsers
│   │   └── seed.py                  3 demo clients with different bundles, plus synthetic leads
│   └── tests/test_app.py            offline end-to-end test: guardrails, HITL, funnel, scheduler, isolation
└── frontend/                        ← repo: growth-os-frontend
    ├── README.md
    ├── package.json                 npm start
    ├── .gitignore
    ├── server.js                    static files and the /api proxy
    └── public/
        ├── index.html
        ├── styles.css
        └── app.js                   founder portal and agency console
```

---

## 13b. Agency onboarding: the quick start

**Once per agency (about 5 minutes)**
1. Start the backend and the frontend (see §14), then open the portal and sign in as **Agency** with your `ADMIN_KEY`.
2. Open **AI model**:
   - Choose **OpenRouter**, paste a key from openrouter.ai/keys and pick a model (for example `openai/gpt-4o-mini`).
   - Or choose **Ollama** for local, private use.
3. Click **Save & test**. Both checks should show "working".

**Per client (1 minute for you, 2 for the founder)**
1. **All clients → New client.** Paste their LinkedIn, X or website link, and switch on the services they bought and their channels. Click **Create client**.
   The link is read, the client is created with autopilot on, and the Research Agent builds their brief in the background.
2. Click **Copy invite** and send it to the founder. The invite contains the portal link and their key. The key is shown only once.
3. The founder signs in and answers **"Does this sound like you?"** with **Looks right**.
4. That's it. Every week the agents:
   - draft content, profile updates and outreach in the founder's voice
   - quality-check every draft
   - put drafts in the founder's **Approvals** (one tap each, or **Approve all**)
   - fill the calendar and publish on schedule
   - refill the calendar when less than 7 days of content is left

   Lead-gen-only clients get a weekly cycle.

**Optional for the agency:**
- **Setup:** adjust cadence, guardrails and lead thresholds.
- **Inbox:** look over blocked drafts.
- **Leads:** import lead lists.

The **Get started** checklist on All clients tracks these steps automatically and hides once all four are done.

---

## 14. Running it

### Backend
Install the dependencies:

```powershell
cd backend; python -m venv .venv; .venv\Scripts\pip install -r requirements.txt
```

Copy the example env file, then set `LLM_PROVIDER`, `LLM_MODEL` and `ADMIN_KEY` in `.env`:

```powershell
copy .env.example .env
```

Start the API:

```powershell
.venv\Scripts\uvicorn app.main:app --port 8000
```

### Frontend
Start the portal, then open http://localhost:3000. `API_URL` defaults to http://127.0.0.1:8000.

```powershell
cd frontend; npm start
```

### Deploy (cloud)
- **Backend → Render:** New → Blueprint → `Growth_OS_Backend`. `render.yaml` sets up a Python web service, a generated `ADMIN_KEY`, OpenRouter (paste your key when asked) and demo seeding.
- **Frontend → Vercel:** import `Growth_OS_Frontend` and set `API_URL` to the Render URL. `vercel.json` serves `public/`, and `api/proxy.js` forwards `/api/*`.
- **Free-plan limits:** Render sleeps after about 15 minutes idle, so the first request takes about 50 seconds. Data resets on each deploy because there's no disk. Vercel functions are capped at 60 seconds.

### Offline test
Runs without an LLM:

```powershell
cd backend; .venv\Scripts\python -m pytest -q
```

### Demo data
Set `SEED_DEMO=1` to create 3 demo clients on first start:

| Client | Services |
|--------|----------|
| Content + Brand | content, brand |
| Lead-gen only | leadgen |
| Full bundle | all three |

Their founder keys are printed to the backend console.

With `DEMO_LOGIN=1` (on by default when `SEED_DEMO=1`), the sign-in page lists these accounts plus the agency as **one-click demo logins**. Otherwise sign-in is a single access-key field: a founder key opens the founder portal and the admin key opens the agency console. Never enable demo login on a real deployment, because it hands out keys to anyone who opens the page.

---

## 15. Deliberate MVP shortcuts
- **Publishing is a stub.** Items are marked published and given a deterministic external id. LinkedIn profile fields can't be edited through the API, so `profile_update` items are handed to the agency to apply.
- **One page per link.** Onboarding reads only the single public page that was pasted. It doesn't crawl, log in or work around blocks. Leads are imported.
- **Simple job handling.** A thread pool and the scheduler thread stand in for a job queue and worker. SQLite runs behind one global lock.
- **No email digest yet.** The founder sees the pending count in the portal.
