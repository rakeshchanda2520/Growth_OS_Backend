# Growth OS — Backend

FastAPI + LangGraph multi-agent API for Growth OS. An agency uses it to run content marketing, personal branding and outbound lead generation for busy founders. Every client is a separate tenant. Nothing goes out without the founder's approval.

The full design is in `PROJECT.md`. The system architecture is in [`ARCHITECTURE.md`](ARCHITECTURE.md). Step-by-step local and online run and test instructions are in [`RUN.md`](RUN.md).

## Run

Install:

```powershell
python -m venv .venv; .venv\Scripts\pip install -r requirements.txt
```

Create your `.env`, then set `LLM_PROVIDER`, `LLM_MODEL` and `ADMIN_KEY` in it:

```powershell
copy .env.example .env
```

Start the API:

```powershell
.venv\Scripts\uvicorn app.main:app --port 8000
```

Interactive API docs: http://localhost:8000/docs

| Env | Purpose |
|-----|---------|
| `LLM_PROVIDER` | `ollama` · `openrouter` · `mock` (offline; output flagged *degraded*) |
| `LLM_MODEL` | e.g. `gemma4:e2b` (Ollama) or `openai/gpt-4o-mini` (OpenRouter) |
| `ADMIN_KEY` | Agency console key (`X-Admin-Key`) |
| `SEED_DEMO=1` | Creates 3 demo clients on first start; founder keys are written to `data/demo_keys.json` |
| `DEMO_LOGIN=1` | Shows one-click demo accounts (agency + seeded founders) on the sign-in page. Defaults to `SEED_DEMO`. Demo deployments only. |
| `SCHEDULER_SECONDS` | Autopilot tick interval (`SCHEDULER=0` turns it off) |

## Deploy on Render

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/rakeshchanda2520/Growth_OS_Backend)

1. Click the button above, or go to Render → **New → Blueprint** and pick this repo. `render.yaml` configures everything.
2. Paste your **OPENROUTER_API_KEY** when Render asks. Ollama can't run on Render.
3. Click **Apply**. When it's live, note the URL (for example `https://growth-os-backend.onrender.com`).
4. Find your agency key under **Environment → ADMIN_KEY** (Render generated it).

On the free plan the instance sleeps after about 15 minutes idle, so the first request then takes about 50 seconds. There's also no persistent disk: data and UI-saved settings reset on each deploy, and the demo re-seeds. For real clients, add a disk and set `GROWTH_DATA=/var/data`. `DEMO_LOGIN=1` lets anyone with the URL open the demo accounts, so give your OpenRouter key a spending limit.

## First run (agency)

1. Start this API and the frontend, then sign in to the portal as **Agency** with your `ADMIN_KEY`.
2. Go to **AI model**. Pick OpenRouter (paste your key) or Ollama, then click **Save & test**.
3. Go to **All clients → New client**. Paste the client's LinkedIn, X or website link and choose their services.
4. Click **Copy invite** and send it to the founder. The founder confirms their brief once, and autopilot runs from then on.

The AI model you save in the UI overrides the `LLM_*` env vars. The OpenRouter key is write-only: the API never returns it.

## Auth

- **Founder:** send `X-API-Key: <tenant key>`. The key is returned once, when the agency creates the client.
- **Agency:** send `X-Admin-Key: <ADMIN_KEY>`. Add `X-Tenant-Id: <id>` to act on one client.

## Test

This runs offline with the mock LLM. It covers guardrails, the HITL revise/approve flow, the scheduler, the funnel, the eval and tenant isolation.

```powershell
.venv\Scripts\python -m pytest -q
```

## Layout

```
app/main.py       routes, auth, validation, startup
app/graph.py      LangGraph supervisor, plugin registry, HITL interrupt, dispatch
app/agents.py     research, plan, brand, content, leadgen, reply, summary, learning
app/quality.py    guardrails, critic, reviser, gate, eval harness
app/scheduler.py  autopilot: calendar slots, publishing, funnel moves, buffer refill
app/channels.py   LinkedIn/X registry, calendar slots, publish() approval gate
app/llm.py        Ollama / OpenRouter / Mock providers
app/db.py         SQLite, tenant-scoped access
app/seed.py       demo clients (fictional)
```
