# Lead Intake & Triage Pipeline

Turns messy inbound leads (emails, form messages, DMs, CSV files) into structured, verified, routed records, with a human review queue and an outbound webhook.

**Live app:** YOUR_LIVE_URL
**API docs (interactive):** YOUR_LIVE_URL/docs

> The app is hosted on a free tier. If it has been idle, the first request can take up to about a minute to wake it up.

## Try the webhook

```bash
curl -X POST YOUR_LIVE_URL/api/ingest \
  -H "Content-Type: application/json" \
  -d '{"source":"email","raw_text":"Hey team, I am Rohan from Acme Logistics (rohan@acmelogistics.io). Looking to automate our invoice processing ASAP. Budget around $8k, need something live next month."}'
```

Returns `201` with `lead_id`, `status` (`AUTO_QUALIFIED | NEEDS_REVIEW | REJECTED`), `extracted`, `enrichment` and `routing_reason`. Submitting the same text again returns `200` with the original lead and `"duplicate": true`.

Missing, empty, or non-string `raw_text` returns `400`:

```bash
curl -i -X POST YOUR_LIVE_URL/api/ingest -H "Content-Type: application/json" -d '{"source":"email"}'
# {"error":"raw_text is required and must be a non-empty string","field":"raw_text"}
```

## What it does

1. **Ingest:** web form (with sample presets), CSV upload (live per-row progress), or `POST /api/ingest`.
2. **Extract:** an LLM (Groq, Llama 3.3 70B) returns structured fields. Every response is validated with Pydantic. Missing values are `null` and listed in `missing_fields`.
3. **Enrich (live, not mocked):** DNS/MX lookup, free-email detection, and an HTTP check of the company website (5 s timeout, status code and `<title>`).
4. **Route (deterministic code, no LLM):** `REJECTED`, `AUTO_QUALIFIED` or `NEEDS_REVIEW`. Every decision stores a plain-English reason.
5. **Review:** dashboard filters, edit fields, Approve or Reject, full audit trace per lead.
6. **Deliver:** qualified or approved leads are POSTed to a configurable webhook (set it in the page header) with attempt logging and a Retry button.
7. **Persist and export:** PostgreSQL (Neon), CSV export of the current filtered view.

## Routing rules

| Status | Condition |
|---|---|
| `REJECTED` | intent is `SPAM`, or intent `UNKNOWN` with confidence below 0.30 |
| `AUTO_QUALIFIED` | intent `SALES` or `PARTNERSHIP`, confidence at least 0.75, an email is present, it is not a free provider, and the email domain has MX records or the company website is live |
| `NEEDS_REVIEW` | everything else: low confidence, no email, free email, `SUPPORT`, failed enrichment, LLM failure, or instruction-like text in the lead |

## API

| Method and path | Purpose |
|---|---|
| `POST /api/ingest` | Public webhook (no auth) |
| `POST /api/leads` | Same, used by the UI form |
| `POST /api/batch` | Upload CSV (`source`, `raw_text`, optional `external_id`) |
| `GET /api/batch/{id}` | Batch progress and per-row status |
| `GET /api/leads?status=&q=` | List and filter (`all`, `auto_qualified`, `needs_review`, `approved`, `rejected`) |
| `GET /api/leads/{id}` | Full detail and audit trace |
| `PATCH /api/leads/{id}` | Edit extracted fields (re-runs enrichment) |
| `POST /api/leads/{id}/approve` / `reject` | Review actions |
| `POST /api/leads/{id}/retry-webhook` | Retry delivery |
| `GET/PUT /api/settings` | Outbound webhook URL |
| `GET /api/export.csv?status=&q=` | CSV export of the filtered view |

## Run locally

```bash
python -m venv venv
venv\Scripts\activate          # Windows (use "source venv/bin/activate" on macOS/Linux)
pip install -r requirements.txt
cp .env.example .env           # then put your free Groq key in .env
uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000. Without `DATABASE_URL` it uses a local SQLite file.

| Variable | Purpose |
|---|---|
| `GROQ_API_KEY` | Free key from console.groq.com |
| `GROQ_MODEL` | Default `llama-3.3-70b-versatile` |
| `DATABASE_URL` | Postgres URL in production, SQLite locally |

## Stack

FastAPI, SQLAlchemy, PostgreSQL (Neon), Groq, httpx, dnspython, plain HTML/JS frontend. Hosted on Render. All free tiers. Secrets live only in server environment variables.

See `DECISIONS.md` for architecture and trade-offs.