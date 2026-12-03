# Growth OS: Architecture

Growth OS is a done-for-you portal. An agency uses it to run **content marketing**, **personal branding** and **outbound lead generation** for busy founders. The founder spends about two minutes onboarding and then about a minute a week approving drafts. A team of AI agents does everything in between, and nothing is posted or sent without the founder's approval.

The code is split across two repositories:

| Repo | What it is | Stack | Hosted on |
|------|------------|-------|-----------|
| `Growth_OS_Backend` (this repo) | API, agents, quality gate, scheduler, database | Python 3.11, FastAPI, LangGraph, SQLite | Render |
| `Growth_OS_Frontend` | Founder portal and agency console (one SPA) | Node 18+, no dependencies, vanilla JS | Vercel |

`PROJECT.md` holds the full product spec and design rationale. This document describes how the system is built.

---

## 1. System overview

```mermaid
flowchart LR
    subgraph Browser
        UI["SPA (public/app.js)<br/>founder portal + agency console"]
    end
    subgraph Frontend["Frontend (Vercel / node server.js)"]
        Static["Static files<br/>public/"]
        Proxy["/api/* proxy<br/>api/proxy.js or server.js"]
    end
    subgraph Backend["Backend (Render / uvicorn)"]
        API["FastAPI routes + auth<br/>app/main.py"]
        Graph["LangGraph supervisor<br/>app/graph.py"]
        Agents["Agents<br/>app/agents.py"]
        Gate["Quality gate<br/>app/quality.py"]
        Sched["Scheduler thread<br/>app/scheduler.py"]
        Src["Link reader<br/>app/sources.py"]
        LLM["LLM layer<br/>app/llm.py"]
        DB[("SQLite<br/>growth.db + checkpoints.db")]
    end
    Models["OpenRouter (cloud)<br/>or Ollama (local)"]
    Web["Public pages<br/>LinkedIn / X / websites"]

    UI --> Static
    UI -- "fetch /api/..." --> Proxy --> API
    API --> Graph --> Agents --> LLM --> Models
    Graph --> Gate --> LLM
    API --> Src --> Web
    Sched --> Graph
    API --> DB
    Graph --> DB
    Sched --> DB
```

- The browser only ever talks to the frontend's origin. The frontend proxies `/api/*` to the backend, so no CORS setup is needed and the backend URL is never hard-coded in the SPA.
- The backend is a single process. Uvicorn serves the API, a thread pool runs agent cycles in the background, and one scheduler thread runs the autopilot.
- All state lives in SQLite: an app database, plus LangGraph's checkpoint database for paused runs.

---

## 2. Backend modules

| File | Responsibility |
|------|----------------|
| `app/main.py` | FastAPI app, request schemas (Pydantic), auth (`Ctx`, `auth`, `agency`, `admin`), every route, startup (DB init, demo seed, scheduler start, recovery of interrupted runs), tiny `.env` loader |
| `app/graph.py` | LangGraph `StateGraph`: research → supervisor → plug-ins → quality → summarize → review (HITL). Plug-in registry with dependency ordering, background `dispatch`, `resume`, `recover`, reply handling |
| `app/agents.py` | The agents: `research`, `plan`, `brand`, `content`, `leadgen` (hybrid lead scoring), `reply`, `summarize`, `lessons` |
| `app/quality.py` | Guardrails in code, LLM critic, reviser, claim checker, `gate()`, eval harness (`run_eval`), policy validation |
| `app/scheduler.py` | Autopilot tick: approved posts → calendar slots, approved messages → sent, due posts → published, refills the content buffer |
| `app/channels.py` | Channel registry (LinkedIn, X: length limits, default cadence), calendar slot generator, `publish()` that refuses anything not approved |
| `app/sources.py` | Link reader for onboarding: fetches a public LinkedIn / X / website page with an SSRF guard and turns it into a profile |
| `app/llm.py` | Pluggable providers (Ollama, OpenRouter, Mock), config from DB settings over env vars, separate judge model, retries and fallback models |
| `app/db.py` | SQLite schema and tenant-scoped helpers (`insert`, `rows`, `get`, `update`, `event`), settings store, key hashing and reset |
| `app/seed.py` | Demo data: three fictional founders on different service bundles, plus synthetic leads |

---

## 3. The agent graph (one cycle)

Every cycle for a client is one LangGraph run. The run id is the checkpoint `thread_id`, so a run can pause for days at the approval step and resume exactly where it stopped, even after a restart.

```mermaid
flowchart TD
    R[research<br/>ensure a Strategy Brief exists] --> S{supervisor<br/>next enabled plug-in?}
    S -- brand --> B[brand plug-in]
    S -- content --> C[content plug-in]
    S -- leadgen --> L[leadgen plug-in]
    B --> S
    C --> S
    L --> S
    S -- all plug-ins done --> Q[quality gate<br/>guardrails → critic → reviser → claim check]
    Q --> M[summarize<br/>short summary for the founder]
    M --> V{{review ⏸ interrupt<br/>founder approves / edits / rejects}}
    V -- "revise with feedback" --> S
    V -- "every item decided" --> E([run completed])
```

How it works:

1. **Research** makes sure the client has a Strategy Brief, built by the Research Agent from the onboarding profile.
2. **Supervisor** works out the order of the plug-ins this client bought, using a topological sort over `depends_on`. For example, `content` depends on `brand` when both are enabled, so the brand kit shapes the posts. It also writes the plan for the cycle. Services the client didn't buy are simply skipped.
3. Each **plug-in** returns drafts and then hands control back to the supervisor. If one plug-in fails, its error is recorded and the others still deliver.
4. The **quality gate** checks every draft (section 5). Drafts that still break a rule after rewrites are marked `blocked` and never shown to the founder.
5. **Summarize** writes the "this week's summary" the founder reads.
6. **Review** calls LangGraph `interrupt()`. The run status becomes `awaiting_approval` and the graph is checkpointed.
   - **Approve, edit or reject** applies per item. Once every item has a decision, the run completes.
   - **Request changes** resumes the graph with `Command(resume={"action": "revise", "feedback": ...})`. Pending drafts are superseded and the plug-ins re-run with the feedback, while approved items stay.

Cycles run in a `ThreadPoolExecutor` (`RUN_WORKERS`), so API calls return immediately. Each background job is wrapped so failures are logged and saved on the run as `failed` with the error, never swallowed. On startup, `recover()` marks runs that were interrupted mid-flight as failed.

### Plug-in registry

```python
PLUGINS = {p.name: p for p in [
    Plugin("brand", run_brand),
    Plugin("content", run_content, depends_on=("brand",)),
    Plugin("leadgen", run_leadgen),
]}
```

Adding a service means adding an agent function and one `Plugin(...)` line. The supervisor, the API (`/services/{service}`) and the UI's service toggles pick it up from this registry.

---

## 4. The agents

| Agent | Input | Output |
|-------|-------|--------|
| **Research** | Onboarding profile: link text, bio, real posts, priorities, target customers | Versioned **Strategy Brief**: voice, tone rules, pillars, themes, audience, ICP (titles, industries, pains), competitors, proof points, trends, words to avoid, and `voice_samples` taken from real posts |
| **Plan (supervisor)** | Brief, enabled services, past posts, feedback | A short plan for the cycle |
| **Brand** | Brief | Brand kit (positioning, pillars) and profile updates (headline, about) |
| **Content** | Brief, brand kit, channels, cadence, recent posts (to avoid repeats) | Posts for each channel and cadence slot, in the founder's voice |
| **Lead gen** | Brief ICP, imported leads, `min_score`, `max_leads` | Lead scores with reasons, plus a personal first message for each qualified lead |
| **Reply** | A lead's reply and the original message | A meeting-proposal reply, which also goes into the approval inbox |
| **Summarize** | All drafts of the cycle | The founder's weekly summary |
| **Lessons** | The founder's recent edits and rejections (from the audit log) | Preferences added to every writer prompt in the next cycle |

### Lead scoring (hybrid, explainable)

1. **Hard filter:** leads with no overlap with the ICP titles, industries or keywords, or no reachable handle, are `disqualified` with a reason and kept for audit.
2. **Rules (deterministic):** ICP fit 0–40 and reach 0–15.
3. **LLM:** pain 0–25 and buying intent 0–20, bounded and with fallbacks.
4. **Score = fit + pain + intent + reach (0–100).** A score of 80 or more is `hot`, and `min_score` or more is `warm` (qualified). The reason shown in the UI reads like `fit 28/40 · pain 25/25 · intent 15/20 · reach 10/15 — …`.
5. Qualified leads get a first message that references their situation. Hot leads come first.

Funnel stages: `new → qualified → contacted → replied → meeting_proposed → meeting → won`, plus `disqualified`.

---

## 5. Quality gate

```mermaid
flowchart LR
    D[draft] --> G1[1. Guardrails in code]
    G1 --> G2[2. LLM critic<br/>score 1–10]
    G2 -- "below QUALITY_PASS" --> G3[3. Reviser<br/>max 2 rewrites]
    G3 --> G1
    G2 -- pass --> G4[4. Claim checker<br/>numbers must be in the brief]
    G4 --> OK[pending: shown to the founder]
    G1 -- "still failing after rewrites" --> X[blocked: never shown]
```

1. **Guardrails** (deterministic, `quality.guardrails`). Checks: deny terms, deny regex patterns, competitor names (from the brief), max hashtags, emojis, AI clichés, repeated phrases, leftover placeholders such as `[NAME]`, and channel length limits. Rules are set per client on the Setup page, and saving them re-checks every pending draft.
2. **Critic** (the *judge* model, which can be stronger than the writer). It scores voice, brand fit, specificity, hook, claims and human feel against the brief, using a calibrated rubric.
3. **Reviser.** Drafts below `QUALITY_PASS` (default 8) are rewritten with the critic's notes, at most twice. For messages, the reviser is told who the recipient is.
4. **Claim checker.** Any number in the draft that isn't in the brief is unsupported. Durations and times are exempt. The sentence containing it is dropped (`_drop_invented_figures`), so one invented stat doesn't sink the whole post.
5. **Slot filling.** `fill_slots` replaces name and company placeholders using the lead record.
6. Drafts made from a template because the model returned unusable output are flagged `degraded` ("Template draft" in the UI).

**Eval harness** (`POST /api/evals`): drafts the same posts twice, raw and through the gate, and scores both with the same critic. The Quality page shows the before/after table and the drafts side by side. Every block, decision, edit, revision, reply and publish is written to the `events` table, which is the audit log.

---

## 6. Autopilot scheduler

A daemon thread ticks every `SCHEDULER_SECONDS` (default 60, and `SCHEDULER=0` disables it). On each tick, for every tenant:

1. **Approved posts** go into the earliest free calendar slot for that channel, using the client's cadence (posts per week, days, time) in the client's time zone.
2. **Approved messages** are sent right away: DMs, meeting replies and profile updates. The lead's funnel stage moves (`outreach → contacted`, `meeting_proposal → meeting_proposed`).
3. **Scheduled posts that are due** are published.
4. **Buffer refill:**
   - A content client with less than 7 days of posts queued gets a new cycle.
   - A client without content gets one cycle a week.
   - Either way, only once the founder has confirmed the brief, only when no run is open, and at most once a day.

Every send goes through `channels.publish()`, which refuses any item that isn't approved. The MVP publisher returns a synthetic external id. Swapping in the real LinkedIn or X APIs happens in that one function.

---

## 7. Onboarding: link to brief

```mermaid
sequenceDiagram
    participant A as Agency (UI)
    participant API as FastAPI
    participant SRC as sources.py
    participant G as graph (background)
    A->>API: POST /api/admin/clients {link, services, channels}
    API->>SRC: read_link(link)
    SRC->>SRC: SSRF guard (public http/https only)
    SRC-->>API: name, company, bio, about text, posts
    API-->>A: client created + one-time founder key + invite text
    API->>G: dispatch research (Research Agent)
    G-->>API: Strategy Brief v1 (unconfirmed)
    Note over A: Founder opens the invite, confirms the brief once.<br/>Autopilot runs from then on.
```

- `sources.fetch` resolves the host and refuses private, loopback and link-local addresses, which blocks server-side request forgery. It also caps redirects and response size.
- Parsers exist for LinkedIn profiles, LinkedIn company pages, X profiles and generic websites. LinkedIn often blocks anonymous reads. When it does, the user gets a clear message and can paste the profile text and posts instead.
- Changing priorities (`PUT /api/brief`) re-runs research and publishes a new brief version, which the founder confirms again.

---

## 8. Multi-tenancy, auth and roles

| Role | Header | Can do |
|------|--------|--------|
| **Founder** | `X-API-Key: <tenant key>` | Their own approvals, calendar, results and brand. Nothing else exists for them. |
| **Agency** | `X-Admin-Key: <ADMIN_KEY>`, plus `X-Tenant-Id: <id>` to act on one client | Everything: AI model, clients, setup, guardrails, runs, inbox, leads, quality |

- **Isolation boundary:** `auth()` resolves the tenant once per request, and every `db.*` helper takes `tenant_id` as a required argument and adds it to the `WHERE` clause. Another tenant's run, item or lead id returns 404. Tests cover this.
- **Keys:** founder keys are random tokens shown once. Only a SHA-256 hash is stored. Agency → Setup → **Reset key & new invite** issues a new key and the old one stops working immediately.
- **Demo mode:** `DEMO_LOGIN=1` exposes `/api/demo`, which returns the demo accounts' keys for one-click sign-in. It's for demo deployments only.

---

## 9. Pluggable LLM layer

```
get_llm(role) -> provider.chat(messages, json_mode) -> str
```

- **Providers:** `Ollama` (local), `OpenRouter` (cloud, any model in its catalogue) and `Mock` (offline, every agent uses its template fallback). Adding one means a class with `.model` and `.chat()`, registered in `PROVIDERS`.
- **Config precedence:** settings saved in the UI (the `settings` table, AI model page) win over env vars. Empty saved values never override env, so saving the form without retyping the key doesn't wipe a server-side `OPENROUTER_API_KEY`. The key is write-only and the API never returns it.
- **Roles:** `writer` for all agents, and `judge` for the critic, which can be a separate provider and model.
- **Resilience:**
  - JSON mode adds a "respond with valid json" instruction when needed.
  - OpenRouter 429 and transient 402 errors are retried with backoff.
  - `OPENROUTER_FALLBACKS` lists models OpenRouter routes to when the main one is down or rate-limited.
  - Upstream error messages are surfaced on the run.
- **Graceful degradation:** `ask_json` returns `(data, ok)`. Unparseable output falls back to a template and the item is flagged `degraded`. Transport errors fail the run loudly instead.

---

## 10. Data model (SQLite)

| Table | Key columns | Notes |
|-------|-------------|-------|
| `tenants` | id, name, key_hash, services, channels, timezone, cadence, profile, settings, policy | One row per client. JSON columns for flexible config. |
| `briefs` | tenant_id, version, brief, confirmed | Versioned Strategy Briefs |
| `runs` | tenant_id, status, services, summary, result, error | `running → awaiting_approval → completing → completed` or `failed` |
| `items` | tenant_id, run_id, kind, channel, body, score, scores, status, violations, lead_id, scheduled_at, external_id, degraded | Kinds: `post`, `profile_update`, `outreach`, `meeting_proposal`. Status: `pending`, `approved`, `scheduled`, `published`, `rejected`, `blocked`. |
| `leads` | tenant_id, name, title, company, industry, channel, handle, notes, score, tier, reason, stage | Funnel data |
| `events` | tenant_id, kind, item_id, detail | Audit log |
| `settings` | key, value | Agency-wide settings, such as the AI model |

LangGraph checkpoints live in a separate SQLite file (`SqliteSaver`). The data directory is `data/`, or `GROWTH_DATA` if set.

---

## 11. API surface

All routes are under `/api`. Interactive docs are at `/docs`.

| Area | Endpoints |
|------|-----------|
| Public | `GET /demo`, `GET /meta` |
| AI model (agency) | `GET/PUT /admin/llm`, `POST /admin/llm/test`, `GET /admin/llm/openrouter-models` |
| Clients (agency) | `POST /admin/clients` (link → client), `POST /admin/tenants`, `GET /admin/tenants`, `POST /admin/tenants/{id}/reset-key`, `GET /admin/overview`, `GET /admin/setup-status` |
| Profile and brief | `GET /me`, `PUT /settings`, `POST /sources/preview`, `POST /onboarding`, `GET/PUT /brief`, `POST /brief/confirm`, `GET/PUT /policy` |
| Runs (HITL) | `POST /runs`, `GET /runs`, `GET /runs/{id}`, `POST /runs/{id}/revise` |
| Approvals | `GET /items`, `POST /items/{id}/decision`, `POST /items/approve-all` |
| Services | `GET /services/{service}` (`brand`, `content`, `leadgen`) |
| Calendar | `GET /calendar` |
| Leads | `POST /leads` (import), `GET /leads`, `PATCH /leads/{id}` (stage), `POST /leads/{id}/reply` |
| Results and quality | `GET /metrics`, `GET /events`, `POST/GET /evals` |

---

## 12. Frontend

- **`public/app.js`** is one vanilla-JS SPA that renders both roles from the same code:
  - **Founder:** Approvals, Calendar, Results, Your brand.
  - **Agency workspace:** All clients, AI model.
  - **Agency, per client:** Setup, Strategy brief, Runs, Inbox, Calendar, Leads, Results, Quality.
  - The agency can also flip **View as founder** to see exactly what the founder sees.
- **Rendering:** each page is an async function returning HTML. A render sequence token drops stale renders, and skeleton loading states and toasts give feedback. Keyboard shortcuts in the inbox: `J`/`K` to move, `A` approve, `R` reject, `E` edit.
- **`public/styles.css`** is the design system: OKLCH tokens and responsive down to mobile.
- **`server.js`** (local) serves `public/` and proxies `/api/*` to `API_URL`, using only Node built-ins.
- **`api/proxy.js` + `vercel.json`** (Vercel): static `public/`, plus a serverless function that proxies `/api/*` to `API_URL`.

---

## 13. Deployment

```mermaid
flowchart LR
    U[User browser] --> V["Vercel<br/>growth-os-frontend-navy.vercel.app<br/>static SPA + /api proxy function"]
    V -- "API_URL" --> R["Render (free web service)<br/>growth-os-backend-r63t.onrender.com<br/>uvicorn app.main:app"]
    R --> O[OpenRouter API]
```

- **Backend:** `render.yaml` Blueprint, Python 3.11.9. Env vars:
  - `LLM_PROVIDER=openrouter`, with a free `LLM_MODEL` and `OPENROUTER_FALLBACKS`
  - `OPENROUTER_API_KEY`, entered in the Render dashboard and never committed
  - a generated `ADMIN_KEY`
  - `SEED_DEMO=1` and `DEMO_LOGIN=1`
  - health check `/api/meta`
- **Frontend:** Vercel project with `framework: null`, output `public/`, and the rewrite `/api/:path*` → `/api/proxy`. `API_URL` points at the Render URL.
- **Free-plan behaviour:**
  - The Render instance sleeps after about 15 minutes idle, so the first request takes about 50 seconds.
  - There's no persistent disk, so the SQLite data and UI-saved settings reset on every deploy or restart, and the demo re-seeds.
  - For real clients, add a disk with `GROWTH_DATA=/var/data` or move to Postgres.
- **OpenRouter free models** have a daily request cap: about 50 a day, or 1,000 a day once $10 of credits has ever been bought.

---

## 14. Design decisions and known limits

| Decision | Why | Upgrade path |
|----------|-----|--------------|
| SQLite + LangGraph SqliteSaver | Zero ops, one file, enough for an MVP | Postgres + `PostgresSaver` |
| Thread pool for cycles, single process | Simple. API calls return instantly. | A job queue (RQ or Celery) when there are many tenants |
| Scheduler thread inside the API process | No extra service to run | A separate worker or cron |
| Synthetic `publish()` | No LinkedIn or X API approvals needed for the demo | Real API clients inside `channels.publish()` |
| Leads come in by CSV | Apollo and Sales Navigator export CSV | A direct API integration |
| Deterministic guardrails before the LLM critic | Cheap, explainable and never skipped | More rules per client |
| Zero-dependency frontend | Nothing to build, fast and easy to deploy | A framework only if the UI grows a lot |
