# Growth OS: Run & Test Guide

This guide covers two things:

- **Part A:** running and testing the whole product on your own machine, backend and frontend.
- **Part B:** testing the deployed version online, and deploying your own copy.

For how the system is built, see `ARCHITECTURE.md`.

---

## Part A: Run locally

### A1. Prerequisites

| Tool | Version | Check |
|------|---------|-------|
| Python | 3.11 (3.10+ works) | `python --version` |
| Node.js | 18 or newer | `node --version` |
| Git | any | `git --version` |
| An AI model | **one** of the options below | |

AI model options (pick one):

- **Ollama (free, local, no key).**
  1. Install it from https://ollama.com.
  2. Pull a model with `ollama pull gemma4:e2b`.
  3. Ollama then serves at `http://localhost:11434`. It runs on a CPU, but slowly: one agent cycle can take 10–30 minutes without a GPU.
- **OpenRouter (cloud, fast).** Create a key at https://openrouter.ai/keys.
  - Free models such as `nvidia/nemotron-3.5-super-vl:free` cost nothing. They're capped at about 50 requests a day, or 1,000 a day once $10 of credits has ever been bought.
  - Paid models such as `openai/gpt-4o-mini` are faster and cost a few cents per cycle.
- **Mock (no AI at all).** Set `LLM_PROVIDER=mock`. Every agent uses its template fallback, and drafts are marked "Template draft". It's useful for clicking through the UI and running tests offline.

### A2. Get the code

Clone both repos into the same parent folder:

```powershell
mkdir growth-os
```

```powershell
cd growth-os
```

```powershell
git clone https://github.com/rakeshchanda2520/Growth_OS_Backend.git backend
```

```powershell
git clone https://github.com/rakeshchanda2520/Growth_OS_Frontend.git frontend
```

### A3. Start the backend (terminal 1)

```powershell
cd backend
```

Create a virtual environment and install dependencies:

```powershell
python -m venv .venv
```

```powershell
.venv\Scripts\pip install -r requirements.txt
```

On macOS or Linux, use `.venv/bin/pip` and `.venv/bin/uvicorn` instead of `.venv\Scripts\...`.

Create your config file:

```powershell
copy .env.example .env
```

Edit `.env` for the model you chose:

```ini
# Option 1: Ollama (local)
LLM_PROVIDER=ollama
LLM_MODEL=gemma4:e2b
OLLAMA_URL=http://localhost:11434

# Option 2: OpenRouter (cloud)
# LLM_PROVIDER=openrouter
# LLM_MODEL=nvidia/nemotron-3.5-super-vl:free
# OPENROUTER_FALLBACKS=baidu/ernie-5.5-flash-preview:free,google/gemma-4-31b-it:free
# OPENROUTER_API_KEY=sk-or-...

# Option 3: no AI
# LLM_PROVIDER=mock

ADMIN_KEY=change-me      # agency sign-in key: pick your own
SEED_DEMO=1              # create 3 demo clients on first start
DEMO_LOGIN=1             # one-click demo accounts on the sign-in page (local/demo only)
SCHEDULER_SECONDS=60     # autopilot tick
RUN_WORKERS=2            # agent cycles that can run at once (use 1 on a CPU-only Ollama box)
```

Start the API:

```powershell
.venv\Scripts\uvicorn app.main:app --port 8000
```

Check it's up:

- http://localhost:8000/api/meta should return JSON listing the services and channels.
- http://localhost:8000/docs has interactive docs for every endpoint.

On the first start, the demo seed creates three clients: Asha Rao (brand + content), Marcus Lee (lead gen) and Priya Nair (all three). The Research Agent then builds a strategy brief for each in the background. Founder keys are written to `data/demo_keys.json`.

### A4. Start the frontend (terminal 2)

```powershell
cd frontend
```

```powershell
npm start
```

It has no dependencies, so there's no `npm install` step. The portal runs at **http://localhost:3000** and proxies `/api/*` to `http://127.0.0.1:8000`.

If your backend runs on another address or port, set `API_URL` (and `PORT` for the portal) in the same PowerShell window before starting:

```powershell
$env:API_URL = "http://127.0.0.1:8001"; $env:PORT = "3001"; npm start
```

### A5. Sign in

Open http://localhost:3000.

- **One-click demo accounts** (shown when `DEMO_LOGIN=1`): **Agency team**, **Asha Rao**, **Marcus Lee** or **Priya Nair**.
- **Manual sign-in:**
  - **Agency:** paste your `ADMIN_KEY`.
  - **Founder:** paste that client's key from `data/demo_keys.json`, or the key shown when you created the client.

### A6. Test the product by hand (local checklist)

Work through these as the **Agency team** unless a step says otherwise.

1. **AI model.**
   - Go to **AI model** and pick Ollama or OpenRouter. For OpenRouter, paste your key; it's write-only.
   - Click **Save & test**. Both *writer* and *judge* should show OK with a response time.
2. **All clients.** You should see the 3 demo clients with services, brief status, inbox counts, cadence and last run.
3. **New client from a link.**
   - Click **New client** and paste a public link, for example `https://www.linkedin.com/company/figma/` or a company website.
   - Keep the services and click **Create client**.
   - You get a one-time key and an invite (**Copy invite**).
   - The **Strategy brief** page fills in after the research agent finishes: about 1 minute on OpenRouter, longer on CPU Ollama.
   - If LinkedIn blocks the page, you see a clear message. Paste the profile text and posts on **Setup → Founder profile** instead.
4. **Strategy brief.** Check voice, tone rules, pillars, ICP, competitors and proof points, then click **Looks right** to confirm.
5. **Setup** (open Priya, who has all three services):
   - Toggle services, set cadence (posts per week, days, time) and timezone, set goal and lead targeting, and switch autopilot on or off. Click **Save setup**.
   - In **Guardrails**, add a deny term such as `guaranteed` and click **Save guardrails**. Pending drafts that contain it become blocked.
   - **Reset key & new invite** issues a new founder key, and the old one stops working.
6. **Runs.**
   - Open Asha, choose **Runs**, then **Start cycle**.
   - Watch the pipeline go Research → Plan → Brand → Content → Quality gate → Summary → Approval.
   - When it reaches *Awaiting approval*, check the supervisor plan, the founder summary and every draft with its score.
7. **Inbox.**
   - Approve, edit or reject drafts. Shortcuts: `J`/`K` to move, `A` approve, `E` edit, `R` reject.
   - **Approve all** approves everything pending.
   - The **Blocked by guardrails** panel lists drafts the founder never sees, with the rule each one broke.
   - Open the summary, type feedback and click **Send to your team**. Pending drafts are rewritten with your feedback.
8. **Calendar.** Within one scheduler tick (60 s), approved posts appear in the next open cadence slots, and due posts become *Published*.
9. **Lead gen** (Marcus):
   - **Leads → Import CSV** with a header row `name,title,company,industry,channel,handle,notes`.
   - **Runs → Start cycle**. Leads get scores with reasons, and off-ICP leads are *Disqualified*.
   - Approve a first message in the **Inbox** (**Messages** tab). After a tick, the lead becomes *Contacted*.
   - On **Leads**, click **Simulate reply** on that lead. A meeting-proposal reply appears in the Inbox.
10. **Quality.** Click **Run eval** (a few minutes) to get a baseline vs. quality-gate table and a side-by-side draft comparison. The **audit log** lists every block, decision and publish.
11. **Results.** KPIs (published, approval rate, average quality, meetings), the outbound funnel, posting cadence vs. plan and content buffer.
12. **Founder view.**
    - Sign out and sign in as **Asha Rao**. She only sees Approvals, Calendar, Results and Your brand.
    - As the agency, the **View as founder** switch shows the same thing.
13. **Tenant isolation.** As Marcus, you never see Asha's drafts, leads or runs. The API returns 404 for another tenant's ids.

### A7. Automated tests (offline)

These run with the mock model, need no network or AI, and take about a minute:

```powershell
.venv\Scripts\python -m pytest -q
```

They cover:

- guardrails and placeholders
- the full HITL flow with tenant isolation
- a failing plug-in not breaking the others
- ICP title matching
- the claim checker and invented-figure trimming
- name slots filled from the lead record
- the link reader, offline, including the blocked company-page message
- AI settings and quick client creation
- demo login being off by default
- founder key reset
- OpenRouter JSON mode, retries and fallback models
- the rule that saving AI settings never wipes the env key

### A8. API smoke test with curl (optional)

```powershell
curl.exe http://localhost:8000/api/meta
```

```powershell
curl.exe -H "X-Admin-Key: change-me" http://localhost:8000/api/admin/overview
```

```powershell
curl.exe -X POST -H "X-Admin-Key: change-me" http://localhost:8000/api/admin/llm/test
```

### A9. Reset local data

Stop the backend, delete the `data` folder (or the `GROWTH_DATA` folder if you set one), and start again. The demo re-seeds.

```powershell
Remove-Item -Recurse -Force data
```

### A10. Troubleshooting

| Symptom | Fix |
|---------|-----|
| The portal says it can't reach the API | Is the backend running on port 8000? Does `API_URL` match? |
| *Not tested yet* on AI model, or runs fail with "OpenRouter needs an API key" | Paste the key on the AI model page, or set `OPENROUTER_API_KEY` in `.env`, then click **Save & test** |
| `OpenRouter error 429 … free-models-per-day` | The free daily cap is used up. Switch to Ollama or a paid model, or wait for the reset at 00:00 UTC |
| Ollama runs are very slow | It's normal on a CPU. Set `RUN_WORKERS=1`, use OpenRouter, or use a GPU |
| Drafts show *Template draft* | The model returned unusable output, or `LLM_PROVIDER=mock`. Try a stronger model |
| A LinkedIn link can't be read | LinkedIn blocks many anonymous reads. Paste the about text and posts on Setup → Founder profile |
| `uvicorn` not found | Run it from the venv, `.venv\Scripts\uvicorn`, or activate it with `.venv\Scripts\activate` |

---

## Part B: Test online

### B1. Live URLs

| | URL |
|---|---|
| Portal (frontend, Vercel) | https://growth-os-frontend-navy.vercel.app |
| API (backend, Render) | https://growth-os-backend-r63t.onrender.com/api/meta |
| API docs | https://growth-os-backend-r63t.onrender.com/docs |

Before you test:

- **Cold start:** the backend runs on Render's free plan, which sleeps after about 15 minutes idle. Open the API URL above and wait up to about 50 seconds for JSON before using the portal.
- **Fresh data:** demo data resets on every deploy or restart (there's no persistent disk), so you always start from three clean demo clients.
- **AI limits:** the live site uses a free OpenRouter model with automatic fallbacks. A full cycle takes about 5 minutes, and the free tier has a daily request cap. If runs fail with `429 … free-models-per-day`, the cap is used up until 00:00 UTC.

### B2. Manual online checklist

1. Open the portal and click **Agency team**.
2. **AI model → Save & test.** Writer and judge should both be OK. This uses 2 requests.
3. **All clients** shows the 3 demo clients with their briefs ready.
4. **New client** from a public link. You get a key and an invite, and the brief appears after about 1 minute.
5. **Runs → Start cycle** for one client. Wait about 5 minutes for *Awaiting approval*, then review it in the **Inbox**.
6. Approve a few drafts, then check the **Calendar** after about a minute.
7. As Marcus: **Leads** shows scores and reasons. Approve a message, then use **Simulate reply** to get a meeting proposal in the inbox.
8. Sign out and sign in as **Asha Rao** to check the founder view.
9. Use Part A's checklist (A6) for everything else. The steps are the same.

To save daily requests on the free tier, test runs on one or two clients rather than all of them.

### B3. Automated live regression suite

This runs against the deployed site through the frontend's `/api` proxy. It needs `DEMO_LOGIN=1` on the backend, which is set in `render.yaml`. It makes about 50 small model calls and creates a few `zz-regression` clients.

```powershell
$env:LIVE_URL = "https://growth-os-frontend-navy.vercel.app"; .venv\Scripts\python -m pytest tests/test_live.py -v
```

It checks, one test each:

- the site and the `/api` proxy
- auth and roles
- tenant isolation
- input validation
- the link reader and its SSRF guard
- AI settings
- the full journey: new client → brief → cycle → approvals → revise
- the content cycle and calendar
- the agency overview
- the remaining features: leads, replies, metrics, events and eval
- guardrail changes re-checking pending drafts

Redeploy the backend afterwards to reset the demo data.

### B4. Deploy your own copy

**Backend on Render:**

1. Fork or push `Growth_OS_Backend` to your GitHub.
2. In Render, go to **New → Blueprint** and pick the repo. `render.yaml` configures the service.
3. Paste your `OPENROUTER_API_KEY` when asked.
4. Click **Apply** and wait for *Live*. Copy the service URL.
5. Your agency key is under **Environment → ADMIN_KEY** (generated).
6. To change the model, edit `LLM_MODEL` or `OPENROUTER_FALLBACKS` under **Environment**, then **Save, rebuild, and deploy**. Or switch it on the portal's AI model page, which resets on the next deploy on the free plan.

**Frontend on Vercel:**

1. Import `Growth_OS_Frontend` in Vercel. `vercel.json` already sets the output to `public/` and the `/api` rewrite.
2. Add the environment variable `API_URL` = your Render URL, for example `https://growth-os-backend-xxxx.onrender.com`, without a trailing slash.
3. Deploy and open the Vercel URL.

**For real clients (not a demo):**

- Set `DEMO_LOGIN=0` and `SEED_DEMO=0`, and use a strong `ADMIN_KEY`.
- Add a persistent disk with `GROWTH_DATA=/var/data`, or move to Postgres.
- Give your OpenRouter key a spending limit.
