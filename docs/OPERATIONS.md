# Yekis Intelligence — Operations Runbook

This is the practical guide for running, deploying, monitoring, and recovering the service. It assumes you have read the [Project Guide](PROJECT_GUIDE.md) and understand the [API contract](API_REFERENCE.md).

---

## 1. Prerequisites

| Dependency | Version / notes |
|---|---|
| Python | 3.12 target (`requires-python >= 3.12`); the current host used for verification was 3.15 |
| PostgreSQL | 16 (compose uses `postgres:16-alpine`) |
| Redis | 7 (compose uses `redis:7-alpine`) |
| Docker / Compose | Docker 29 + Compose v5 were used during implementation |
| Telegram | An authorized Telethon session for collection/publishing |
| LLM (optional) | A Google Gemini (AI Studio) key or an OpenAI-compatible endpoint and key |

---

## 2. Environment bootstrap

```bash
cp .env.example .env
```

At minimum, set:

```env
DATABASE_URL=postgresql+psycopg://yekis_intel:yekis_intel_dev@localhost:5440/yekis_intelligence

# Generate long random keys; the example values are development-only.
AUTH_API_KEYS={"<admin-key>":{"role":"admin","name":"ops-admin"},"<reviewer-key>":{"role":"reviewer","name":"ops-reviewer"},"<collector-key>":{"role":"collector","name":"collector"},"<analyst-key>":{"role":"analyst","name":"analyst"}}
AUTH_ALLOW_ANONYMOUS_DEV=false

# Required for live collection and publishing.
TELEGRAM_ENABLED=false
# TELEGRAM_API_ID=123456
# TELEGRAM_API_HASH=...
TELEGRAM_SESSION_PATH=var/telegram_collector

# Keep publishing off until you have a private test channel.
PUBLISHING_ENABLED=false
PUBLISHING_ALLOWED_CHANNELS=
```

### Gemini extraction (optional)

Yekis Intelligence supports Google Gemini directly through the AI Studio key:

```env
EXTRACTION_PROVIDER=gemini
GEMINI_API_KEY=<your AI Studio key>
GEMINI_MODEL=gemini-2.5-flash
GEMINI_BASE_URL=https://generativelanguage.googleapis.com/v1beta
```

- Get the key from Google AI Studio and store it only in `.env` or a secret manager.
- `GEMINI_MODEL` must be a model enabled for that AI Studio project.
- The key is sent in the `x-goog-api-key` header; it is never placed in a URL or log.
- If the model is unavailable, rate-limited, blocked by safety, or returns invalid JSON/schema, extraction falls back to rules and the opportunity stores `extraction_method=rules_fallback`.
- Use `EXTRACTION_PROVIDER=llm` plus `LLM_API_KEY`/`LLM_BASE_URL`/`LLM_MODEL` only if you are using an OpenAI-compatible endpoint instead.

### NVIDIA NIM extraction (optional)

NVIDIA NIM is reached through the same OpenAI-compatible adapter; no separate provider is required.

```env
EXTRACTION_PROVIDER=llm
LLM_API_KEY=<your NVIDIA API key>
LLM_BASE_URL=https://integrate.api.nvidia.com/v1
LLM_MODEL=minimaxai/minimax-m3.1-flash
LLM_TIMEOUT_SECONDS=180
LLM_MAX_ATTEMPTS=2
LLM_RETRY_WAIT_SECONDS=5
```

- Get the key from NVIDIA Build. Store it only in `.env` or a secret manager; never commit it or paste it into a ticket or chat.
- `LLM_MODEL` must be the exact model id enabled for that key.
- **Latency:** NIM cold starts measured ~105 s per extraction with `minimaxai/minimax-m3.1-flash`. Keep `LLM_TIMEOUT_SECONDS` at 180 or higher, or requests will fall back to rules.
- **Bulk ingestion:** extraction runs synchronously inside the request, so `POST /api/v1/ingestion/manual` blocks for that long. Use the Celery collector/worker path for batch work.
- After changing `.env`, recreate the containers so they pick it up: `docker compose up -d --force-recreate api worker beat`.
- If a deployment rejects JSON mode, set `LLM_RESPONSE_FORMAT=none`; the strict Pydantic validation still applies to the returned JSON.
- For guided decoding, set `LLM_EXTRA_BODY` to a JSON object, for example `{"guided_json":{"type":"object"}}`.
- HTTP failures are typed: `401/403` credential, `429` rate limit (with `retry-after`), `5xx`/timeout unavailable. All fall back to rules extraction, so a provider outage never loses a post.

Live verification (uses the configured key and makes a real request):

```bash
.venv/Scripts/python.exe scripts/verify_nvidia_live.py
```

The command prints the model id, UTC test date, HTTP status, latency, and a field-by-field comparison against deterministic extraction, and it refuses to print anything containing the key. Results to date are recorded in `docs/audit/NVIDIA_NIM_VERIFICATION.md`.

Shared limits: `LLM_TIMEOUT_SECONDS`, `LLM_MAX_INPUT_CHARS`, and `LLM_MAX_OUTPUT_TOKENS` apply to both providers.

Rules:

- Never commit `.env`, `*.session*`, keys, or tokens.
- `AUTH_API_KEYS` must be valid JSON. Keys must be at least 16 characters.
- Outside `APP_ENV=development`, the app refuses to start with an empty `AUTH_API_KEYS`.
- `AUTH_ALLOW_ANONYMOUS_DEV=true` is local-only; do not use it on a shared host.

---

## 3. Local development

```bash
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# macOS/Linux:
# source .venv/bin/activate

pip install -e ".[dev]"
alembic upgrade head
uvicorn app.main:app --reload --port 8100
```

Open:

- `http://localhost:8100/health`
- `http://localhost:8100/admin/`
- `http://localhost:8100/docs` (development only)

`AUTO_CREATE_SCHEMA=true` can create tables on startup in development. The repeatable path is Alembic; set `AUTO_CREATE_SCHEMA=false` for anything shared.

---

## 4. Docker Compose

```bash
cp .env.example .env
# edit .env first
docker compose up --build api worker beat
```

| Service | Host port | Purpose |
|---|---|---|
| `db` | `5440` | PostgreSQL 16, named volume `intelligence_postgres`. |
| `redis` | `127.0.0.1:6382` | Redis broker/backend, loopback-bound. |
| `api` | `8100` | FastAPI (container port 8000). |
| `worker` | — | Celery worker, concurrency 1. |
| `beat` | — | Celery beat scheduler. |

The image now contains `alembic.ini` and `migrations/`, so migrations can run in the API image:

```bash
# One-off migration against the compose database
docker compose run --rm api alembic upgrade head

# Check model/migration parity
docker compose run --rm api alembic check

# Open a shell
docker compose run --rm api python -c "import app.main; print('ok')"
```

For controlled environments:

1. Set `AUTO_CREATE_SCHEMA=false`.
2. Run `alembic upgrade head` as a deployment step.
3. Keep one API replica while migrations are part of startup, or run migrations as a separate job.

Logs:

```bash
docker compose logs -f api
docker compose logs -f worker
docker compose logs -f beat
```

Stop without deleting data:

```bash
docker compose down
```

Delete the database volume (destructive, local only):

```bash
docker compose down -v
```

---

## 5. Database migrations

```bash
alembic upgrade head
alembic downgrade -1
alembic check
```

Alembic is the only schema authority. The application must never create the
tables on its own in a shared environment: `AUTO_CREATE_SCHEMA=false`.

Current revision chain:

```text
0001_initial
  0002_telegram_collector
    0003_job_pipeline
      0004_review_audit
        0005_publications
```

Rules:

- Add a migration for every model change.
- Run `alembic check` before merging; it must report `No new upgrade operations detected.`
- Test both upgrade and downgrade on a scratch database.
- The audit path uses SQLite; the real stack uses PostgreSQL. Re-run migrations against PostgreSQL before a release.

### `python -m scripts.migrate`

The migration entry point used by the scheduled job and by the API startup.
It runs `alembic upgrade head` and, when the database holds tables that
Alembic does not know about, reconciles them with the models and stamps the
revision first.

Use it instead of a bare `alembic upgrade head` whenever the API and a
scheduled job share one database. A bare `alembic upgrade head` fails with
`table sources already exists` on a database that the API created when it
booted, and it leaves an empty `alembic_version` table behind, so every
later run fails the same way.

```bash
python -m scripts.migrate
# schema is ready (upgraded)     # the database was migrated
# schema is ready (stamped)      # the database was created outside Alembic and repaired
```

The safety of the repair depends on the models and the migrations describing
the same database. `tests/test_schema_parity.py` enforces that, so run it
whenever a model changes.

### Repairing a partially created database

If `alembic upgrade head` fails with `DuplicateTable` and `alembic current` is `0002_telegram_collector`, the database already has the 0003-0005 tables but is missing the 0004 `opportunities` columns. Do not drop data. Run the one-off, idempotent repair:

```powershell
python scripts/repair_partial_schema.py
alembic current
alembic check
```

Expected:

```text
0005_publications (head)
No new upgrade operations detected.
```

The repair script refuses to run unless the 0003-0005 tables exist and the recorded revision is `0002_telegram_collector`.

---

## 6. API service runbook

### Start

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

### Health

```bash
curl -s http://localhost:8100/health
```

- `200` and `database: connected`: ready.
- `503` and `database: unavailable`: the DB probe failed; check PostgreSQL and `DATABASE_URL`.

### Keys and roles

```bash
export YI_ADMIN_KEY='...'
curl -s http://localhost:8100/api/v1/sources -H "X-API-Key: $YI_ADMIN_KEY"
```

- `401`: missing/invalid key.
- `403`: wrong role for the route.
- The dashboard uses the same header; connect it with an admin or reviewer key.

### Docs

`/docs` and `/openapi.json` are only available when `APP_ENV=development`. This is deliberate.

---

## 7. Collector runbook

### One-time registration

1. Create a source as an admin:

```bash
curl -s -X POST http://localhost:8100/api/v1/sources \
  -H "X-API-Key: $YI_ADMIN_KEY" -H 'Content-Type: application/json' \
  -d '{"name":"Approved channel","source_type":"telegram","source_url":"https://t.me/approved_channel","category":"software","is_active":true}'
```

Only public channel references (`t.me/name`, `@name`) are accepted. Invite links (`t.me/+...`) are rejected.

2. Set the Telegram credentials in `.env`:

```env
TELEGRAM_ENABLED=true
TELEGRAM_API_ID=...
TELEGRAM_API_HASH=...
TELEGRAM_SESSION_PATH=var/telegram_collector
```

3. Authorize the session once:

```bash
# User account — REQUIRED for reading channel history (the collector)
python -m app.integrations.telegram.login --as user

# Bot — optional, used for publishing
python -m app.integrations.telegram.login --as bot
```

**Telegram account model (important):** bots cannot read channel history. The API rejects `GetHistoryRequest` for bot accounts with `BotMethodInvalidError`. Therefore:

| Purpose | Account type | Session path |
|---|---|---|
| Collect messages | **User** (phone + code + optional 2FA) | `TELEGRAM_SESSION_PATH` (`var/telegram_user`) |
| Publish messages | Bot (token from BotFather) or user | `TELEGRAM_BOT_SESSION_PATH` (`var/telegram_bot`) |

A bot must already be a member/admin of the channel it publishes to. The session files are credentials: git-ignored, never copied into an image or a log.

**Provider latency and bulk collection.** Extraction runs synchronously per message. With NVIDIA NIM at a measured ~105 s per extraction, a 100-message backfill takes roughly three hours, which is longer than the default `COLLECT_INTERVAL_SECONDS` (900). The next scheduled run is then rejected by the job runner instead of duplicating work, so the result stays correct but the cadence is unrealistic. For bulk collection either select a faster model, use the rules extractor for the bulk path and refine at review time, or schedule collection much less frequently.

**Verify the pipeline without a Telegram account:**

```bash
.venv/Scripts/python.exe scripts/verify_collector_pipeline.py
```

It checks ingestion, duplicate prevention (both the checkpoint filter and the database constraint), checkpoint recovery, failure handling, and backoff against the live database. Pass `--provider configured` to exercise the provider configured in `.env`.

4. Run a collection:

```bash
python -m app.integrations.telegram.collector
# or one source:
python -m app.integrations.telegram.collector --source-id 1 --limit 50
```

Or run the worker + beat and let the `collect-telegram` schedule call it.

### Routing Telegram through Cloudflare

Telegram MTProto traffic can be routed through a SOCKS5 or HTTP proxy. This is the supported way to reach Telegram from a restricted network, and it is how a **Cloudflare** front-end is used for local development:

```env
TELEGRAM_PROXY_TYPE=socks5
TELEGRAM_PROXY_HOST=127.0.0.1
TELEGRAM_PROXY_PORT=40000
TELEGRAM_PROXY_RDNS=true
```

Common Cloudflare options:

| Setup | Proxy settings | Notes |
|---|---|---|
| **Cloudflare WARP** in proxy mode | `socks5` / `127.0.0.1` / `40000` | Simplest for local development. WARP's local SOCKS5 listener changes the egress IP for Telegram. |
| **Cloudflare Tunnel** (`cloudflared`) in front of a SOCKS5 endpoint | `socks5` / `<tunnel host>` / `<tunnel port>` | Same settings. |

The proxy is applied to the collector client, the publisher, and the login command, so all three paths behave identically.

**Host versus container.** Inside a container, `127.0.0.1` is the container itself, not your machine. The Compose services therefore override the proxy host with `host.docker.internal`, which Docker Desktop resolves to the host:

```yaml
# docker-compose.yml (api, worker, beat)
environment:
  TELEGRAM_PROXY_HOST: ${TELEGRAM_PROXY_HOST_CONTAINER:-host.docker.internal}
```

- Host CLI (`python -m app.integrations.telegram.collector`): keep `TELEGRAM_PROXY_HOST=127.0.0.1`.
- Containers: `host.docker.internal` by default; override with `TELEGRAM_PROXY_HOST_CONTAINER` in `.env` if your tunnel lives elsewhere.

Verify the proxy is listening before blaming the service:

```bash
# WARP proxy mode
python -c "import socket;s=socket.create_connection(('127.0.0.1',40000),3);print('proxy reachable')"
```

After changing the proxy settings, recreate the containers so they inherit them:

```bash
docker compose up -d --force-recreate api worker beat
```

### Check source health

```bash
curl -s http://localhost:8100/api/v1/sources -H "X-API-Key: $YI_ADMIN_KEY"
```

Look at:

- `last_collected_message_id` — checkpoint; should advance.
- `last_success_at` — last successful run.
- `next_attempt_at` — backoff window after failures.
- `consecutive_failures` — reset on success.
- `last_error` — bounded error text.

### Posts that are too old to matter

The channels carry years of history. Three rules keep that history out of the
queue:

- `COLLECTION_MAX_POST_AGE_DAYS` (default 30) - a post published longer ago
  is not collected at all. The collector counts it as `too_old`, moves its
  checkpoint past it and continues. Set it to 0 to keep every post.
- the stale sweep - a post that is already in the queue and is older than
  `AUTONOMY_STALE_AFTER_HOURS` is closed automatically, with a review event
  written for the audit trail.
- the fast-forward - when the checkpoint is far behind the newest message of
  the channel and the whole gap is older than the age limit, the collector
  jumps straight to the newest messages instead of walking the history one
  batch at a time. Without it, a channel with thousands of old messages
  needs hundreds of runs to reach the posts of today.

The age of a post is the date it was **published in the channel**, not the
day it was scraped. That date is stored on `collected_posts.published_at`.
Posts collected before that column existed have no date, so the first run of
the backfill script fills them in:

```bash
python -m scripts.backfill_post_dates
```

The scheduled workflow runs it as its own step, before the collection.

### Collector failure modes

| Symptom | Action |
|---|---|
| `skipped_reason=backoff` | Wait for `next_attempt_at`; investigate the previous error first. |
| `skipped_reason=source_inactive` | Re-activate the source with `PATCH /sources/{id}/status`. |
| `skipped_reason=not_a_telegram_source` | Source type must be `telegram`. |
| `TelegramNotConfigured` | Set `TELEGRAM_ENABLED`, `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`. |
| "Bots cannot read channel history" | The session was created with a bot token. | Log in with a user account: `python -m app.integrations.telegram.login --as user`. |
| "Telegram session is not authorized" | No user session exists at `TELEGRAM_SESSION_PATH`. | Run `python -m app.integrations.telegram.login --as user` once. |
| Collector output is `[]` | There is no active `telegram` source. | Register one with `source_type=telegram` and a public channel URL. |
| Session not authorized | Run the login command once; keep the session file safe. |
| Repeated `last_error` | Check channel access, account status, and network; the checkpoint does not advance on failure. |

---

## 8. Worker and beat runbook

### Start locally

```bash
celery -A app.worker.celery_app:celery_app worker --loglevel=INFO --concurrency=1
celery -A app.worker.celery_app:celery_app beat --loglevel=INFO
```

### What runs

| Task | Trigger | Purpose |
|---|---|---|
| `yekis.collect_telegram` | beat every `COLLECT_INTERVAL_SECONDS` or manual | Collect active Telegram sources. |
| `yekis.publish_due` | beat every 60 seconds | Publish scheduled/due publications. |
| `yekis.autonomy_evaluate` | beat every `AUTONOMY_EVALUATE_INTERVAL_SECONDS` | Classify waiting posts and apply the autonomy decision. |
| `yekis.autonomous_publish` | beat every `AUTONOMOUS_PUBLISH_INTERVAL_SECONDS` | Publish what the autonomy engine approved. |
| `yekis.ingest_post` | programmatic/worker use | Idempotent ingestion wrapper. |

### Inspect jobs

There is no jobs HTTP endpoint yet; use SQL:

```sql
-- Recent jobs
SELECT id, task_name, status, attempts, last_error, created_at, finished_at
FROM job_executions
ORDER BY id DESC
LIMIT 50;

-- Dead letters needing attention
SELECT d.id, d.task_name, d.idempotency_key, d.attempts, d.error, d.created_at
FROM dead_letter_jobs d
ORDER BY d.id DESC;
```

A dead-lettered job is not automatically retried. Fix the cause, then create a new job/key or requeue deliberately. Do not edit `dead_letter_jobs` as a retry mechanism; it is the evidence trail.

### Worker failure behavior

- Late acknowledgements and `task_reject_on_worker_lost` are enabled.
- Prefetch is 1 to avoid large in-memory batches.
- A running job blocks the same idempotency key. If a worker dies mid-job, the row can remain `running`; there is no stale-lock reaper yet. Inspect and reset it deliberately after confirming the work did not complete.

### Redis

Redis is a broker/result backend, not the source of truth. If Redis is lost:

- queued messages are lost;
- durable job rows and collected data remain in PostgreSQL;
- restart Redis and the worker/beat; safe work is re-driven by the schedule or by manual task submission.

Check Redis:

```bash
docker compose exec redis redis-cli ping
```

---

## 9. Publisher runbook

Publishing is off by default. Do not enable it against a real channel during development.

### Enable for a private test channel

```env
PUBLISHING_ENABLED=true
PUBLISHING_ALLOWED_CHANNELS=@your_private_test_channel
PUBLISHING_MAX_ATTEMPTS=3
```

Restart the API and worker/beat after changing environment values.

### Publish flow

1. Ingest and review an opportunity.
2. Approve it:

```bash
curl -s -X PATCH http://localhost:8100/api/v1/opportunities/1/review \
  -H "X-API-Key: $YI_REVIEWER_KEY" -H 'Content-Type: application/json' \
  -d '{"decision":"approved","reviewer_note":"Source verified"}'
```

3. Publish immediately:

```bash
curl -s -X POST http://localhost:8100/api/v1/opportunities/1/publish \
  -H "X-API-Key: $YI_REVIEWER_KEY" -H 'Content-Type: application/json' \
  -d '{"channel":"@your_private_test_channel"}'
```

4. Or schedule:

```bash
curl -s -X POST http://localhost:8100/api/v1/opportunities/1/publish \
  -H "X-API-Key: $YI_REVIEWER_KEY" -H 'Content-Type: application/json' \
  -d '{"channel":"@your_private_test_channel","scheduled_at":"2026-11-11T09:00:00Z"}'
```

5. Inspect publications:

```bash
curl -s http://localhost:8100/api/v1/publications -H "X-API-Key: $YI_REVIEWER_KEY"
```

### Publication states

| State | Action |
|---|---|
| `scheduled` | Wait for the beat task or publish immediately. |
| `pending` | The immediate publish did not complete; inspect/re-drive. |
| `sending` | **Do not blindly resend.** Check the channel; it may already be posted. |
| `published` | Replays return this row and send nothing. |
| `failed` | Read `error`; fix the cause; retry until `attempts` reaches the cap. |

### Recovering a `sending` row

This is a manual, high-care operation because Telegram has no idempotency key:

1. Check the destination channel for the message.
2. If it is present, mark the publication as published with a backup and the real message id:

```sql
BEGIN;
UPDATE publications
SET status = 'published',
    published_at = now(),
    external_message_id = '<message-id>',
    error = NULL,
    updated_at = now()
WHERE id = <publication-id>;
COMMIT;
```

3. If it is definitely absent, mark it `failed` with an explanatory error, then retry through the API if attempts remain:

```sql
BEGIN;
UPDATE publications
SET status = 'failed',
    error = 'manually verified: message not present in channel',
    updated_at = now()
WHERE id = <publication-id>;
COMMIT;
```

Back up the table before manual SQL. Never mark a row `published` without confirming the message exists.

### Disabling publishing quickly

```env
PUBLISHING_ENABLED=false
```

Restart the API and worker/beat. The API will return `409 publishing_disabled`; the beat task will skip.

---

## 9.1 Autonomous publishing runbook

Autonomous approval is **off by default** and defaults to `shadow` mode. The
full safety model is in
[`docs/audit/AUTONOMY_SAFETY_REPORT.md`](audit/AUTONOMY_SAFETY_REPORT.md).

### The schedule is best effort

GitHub Actions cron entries are **not** a reliable timer. The measured gap
between two runs of the collector on an `0 * * * *` schedule was eight hours,
and several entries were skipped entirely. The workflow therefore carries two
entries (one hourly, one every three hours as a safety net) and the dashboard
has a *Collect now* button that triggers it manually.

Consequences for the operator:

- the scraper publishes **when a run happens**, not every hour;
- a run that is late is not a failed run - the sources show `last_success_at`,
  which is the real answer to "is the collector alive";
- the workflow is safe to run twice: the collection is incremental and the
  publishing is idempotent.

```bash
curl -H "X-API-Key: $YI_ADMIN_KEY" http://localhost:8100/api/v1/sources
# last_success_at is the moment of the last successful collection
```

### The category allowlist speaks two vocabularies

`approved_categories` is a list of words. An entry matches when it equals the
category the extractor produced, a synonym of it, or a taxonomy
classification:

| Kind | Example entries |
|---|---|
| canonical categories | `software`, `design`, `marketing`, `media`, `writing`, `data`, `admin`, `education`, `other` |
| synonyms (mapped automatically) | `graphics` -> design, `animator` -> design, `illustrator` -> design, `motion graphics` -> design, `video editor` -> media, `teacher` -> education, `data analyst` -> data |
| taxonomy classifications | `freelance_job`, `consulting_opportunity`, `remote_contract` |

An empty list allows every category. An entry that matches nothing keeps the
opportunity in human review, and the decision log says which category was
rejected and what the list held.

### The queue has to move

The autonomy cycle classifies the posts it has not classified yet. It keeps
track of that with two columns on the opportunity:

- `last_evaluated_at` - when the cycle last looked at the post (NULL = never);
- `evaluation_attempts` - how many times it tried.

A post is offered again only after `AUTONOMY_EVALUATION_RETRY_SECONDS` (6
hours by default), so a post that could not be classified because the model
was unavailable gets a second chance instead of a new decision every hour.
Posts older than `AUTONOMY_STALE_AFTER_HOURS` (30 days by default) are closed
automatically: they are not worth a model call and not worth a human
decision.

If the backlog does not shrink, look at these three numbers first:

```sql
SELECT count(*), min(created_at), max(created_at)
FROM opportunities
WHERE review_status IN ('pending_review', 'needs_review')
  AND approval_method IS NULL
  AND (last_evaluated_at IS NULL OR last_evaluated_at < now() - interval '6 hours');
```

### Check the current state

```bash
curl -H "X-API-Key: $YI_ADMIN_KEY" http://localhost:8100/api/v1/autonomy/settings
curl -H "X-API-Key: $YI_ADMIN_KEY" http://localhost:8100/api/v1/autonomy/overview
```

### Run one evaluation pass manually

```bash
celery -A app.worker.celery_app:celery_app call yekis.autonomy_evaluate
```

In shadow mode this records `would_auto_approve` and `would_auto_reject`
decisions and changes nothing else. Compare them with the human decisions on
the review queue before enabling anything else.

### Run one publishing cycle manually

```bash
celery -A app.worker.celery_app:celery_app call yekis.autonomous_publish
```

The cycle publishes nothing when the engine is disabled, when the mode is
`shadow`, when the channel is not in `PUBLISHING_ALLOWED_CHANNELS`, when the
daily limit is reached, or when the minimum interval has not elapsed.

### Stop autonomous publishing immediately

```bash
curl -X PATCH -H "X-API-Key: $YI_ADMIN_KEY" -H "Content-Type: application/json"   -d '{"enabled": false}' http://localhost:8100/api/v1/autonomy/settings
```

This takes effect on the next cycle. Already approved opportunities stay in the
review queue and are never sent.

### Rollback the code

```bash
git switch <previous-ref>
docker compose up --build -d api worker beat
```

The classification columns are additive, so the previous code keeps working on
the migrated schema. `alembic downgrade -1` removes them if they must go.

## 9.2 Morning quote runbook

A plain-text motivation quote is posted to the channel every morning, with a
rendered image card. The quote comes from a free public API; the card is drawn
locally, so nothing is billed and no key is required.

### Enable it

```bash
MORNING_QUOTE_ENABLED=true                    # beat only; see "Where it is scheduled"
MORNING_QUOTE_CHANNEL=@yekis_channel          # must be in PUBLISHING_ALLOWED_CHANNELS
MORNING_QUOTE_TIMEZONE=Africa/Addis_Ababa     # the owner's wall clock
MORNING_QUOTE_HOUR=7
MORNING_QUOTE_MINUTE=0
```

Disabled by default: turning it on starts real publishing. The channel falls
back to AUTONOMY_TARGET_CHANNEL, and a channel outside
PUBLISHING_ALLOWED_CHANNELS is refused before anything is fetched.

### Where it is scheduled

Two deployments are supported. Both are safe, and safe to run together,
because the local date is the idempotency key and it is checked before the
quote is fetched.

- **Celery beat** (docker compose): MORNING_QUOTE_ENABLED=true registers the
  entry, and MORNING_QUOTE_SLOT_MINUTES fires several attempts inside the
  window.
- **GitHub Actions** (.github/workflows/morning-quote.yml): a scheduled
  workflow has no beat process, so cron calls
  `python -m scripts.send_morning_quote` instead. Those entries are UTC and
  run 04:00-06:00, which is 07:00-09:00 in Africa/Addis_Ababa. A different
  MORNING_QUOTE_TIMEZONE means editing those hours: cron cannot read the
  setting. Several entries exist because a scheduled workflow is best effort,
  and this repo has seen hour-scale delays on the collector workflow.

MORNING_QUOTE_MAX_LATENESS_MINUTES (180 by default) is how late a run may
still deliver that morning. A run that lands outside it posts nothing, which
is what keeps the quote in the morning instead of arriving at 21:00.

### Why it follows local time, not the container clock

Beat runs in UTC. The entry is converted from MORNING_QUOTE_TIMEZONE when the
schedule is built, using the smaller of the winter and summer offsets so the
cron can only ever fire early. The job then recomputes the local morning from
the same zone before sending, so:

- a skipped, duplicated, or late beat slot cannot post the quote at the wrong
  hour, or post it twice;
- the local date is the idempotency key, so at most one delivery exists per
  morning even across restarts, retries, and several slots.

MORNING_QUOTE_SLOT_MINUTES fires several attempts inside the window
(0,3,6,9,12 by default). The first success wins; later slots report
already_delivered without contacting Telegram. A delivery that failed is
recorded as a failed job row and stays claimable, so the next slot retries it
rather than the morning being written off.

### Check it without sending

```bash
python -m scripts.send_morning_quote --preview
```

Prints the local time, the computed window, the target channel, whether the
allowlist accepts it, and the caption, and writes the card to
var/morning-quote-preview.png. No network calls, nothing is posted.

```bash
python -m scripts.send_morning_quote            # deliver if inside the window
python -m scripts.send_morning_quote --force    # ignore the window, still once per day
```

Both exit non-zero when the run could not deliver for a reason that will not
fix itself (a channel outside the allowlist, a refused send), and zero when
there was simply nothing to do (outside the window, already delivered). A
green scheduled run therefore means a delivered quote, not just a run that
finished.

### Failure behavior

| Failure | Result |
|---|---|
| Both quote APIs down | Built-in quote from FALLBACK_QUOTES; nothing to credit |
| Pillow missing or the card fails | The text is still sent, without an image |
| No TELEGRAM_BOT_TOKEN | The text is sent; the image needs the Bot API |
| Telegram refuses the send | failed job row, retried by the next slot |
| Channel outside PUBLISHING_ALLOWED_CHANNELS | Refused before fetching; the scheduled run exits non-zero |
| Invalid MORNING_QUOTE_TIMEZONE | Logged as an error; no beat entry registered |

The card is drawn locally with Pillow, using a system serif face when one is
available. MORNING_QUOTE_FONT_PATH and MORNING_QUOTE_FONT_BOLD_PATH pin a
specific font for a deployment without one.

### Disable it immediately

```bash
MORNING_QUOTE_ENABLED=false
docker compose up -d worker beat
```

The beat entry is only registered when the flag is on, so this stops the quote
without touching anything else. A quote already fetched is not sent.

---

## 10. Monitoring

### Health and availability

| Check | How |
|---|---|
| API process | `GET /health` (503 on DB failure) |
| PostgreSQL | container healthcheck or `pg_isready` |
| Redis | `redis-cli ping` |
| Worker | `celery -A app.worker.celery_app:celery_app inspect ping` |
| Beat | process/log presence; one beat instance only |

### Metrics worth watching

- collected posts per hour and `last_success_at` per source;
- `consecutive_failures` and `last_error` per source;
- `job_executions` failures and `dead_letter_jobs` count;
- publication `failed` count and `sending` age;
- `autonomy_decisions` rows per hour and `would_auto_approve` volume;
- `needs_review` and `pending_review` queue depth;
- API 401/403 rates and 5xx rates;
- database connections and disk usage.

### Useful SQL

```sql
-- Review queue depth
SELECT review_status, count(*) FROM opportunities GROUP BY review_status;

-- Sources in backoff
SELECT id, name, consecutive_failures, next_attempt_at, last_error
FROM sources
WHERE next_attempt_at IS NOT NULL AND next_attempt_at > now()
ORDER BY next_attempt_at;

-- Failed publications
SELECT id, opportunity_id, channel, attempts, error, updated_at
FROM publications
WHERE status = 'failed'
ORDER BY id DESC;

-- Stuck sending publications
SELECT id, opportunity_id, channel, updated_at
FROM publications
WHERE status = 'sending'
ORDER BY updated_at;
```

---

## 11. Backup and restore

The only durable state is PostgreSQL. Redis is a broker; the session file is a credential, not a backup target.

### Backup

```bash
docker compose exec -T db pg_dump -U yekis_intel -d yekis_intelligence > yekis_intelligence_$(date +%Y%m%d_%H%M%S).sql
```

Store backups encrypted and access-controlled. They contain collected content, reviewer identities, and publication records.

### Restore (into a separate database first)

```bash
# Create a scratch database and restore there before touching production.
docker compose exec -T db createdb -U yekis_intel yekis_intelligence_restore
docker compose exec -T db psql -U yekis_intel -d yekis_intelligence_restore < backup.sql
```

Validate counts and the Alembic revision, then switch over deliberately.

### Bot session files

Back up the Telegram session only if you have a secure secret store. If a session is lost, re-run the login command; if it is leaked, revoke the session from Telegram immediately.

---

## 12. Security checklist

Before exposing the service to any shared network:

- [ ] `APP_ENV` is not `development`.
- [ ] `AUTH_API_KEYS` has strong, distinct keys per role, and the dev example keys are removed.
- [ ] `AUTH_ALLOW_ANONYMOUS_DEV=false`.
- [ ] `/docs` and `/openapi.json` are disabled (automatic outside development).
- [ ] TLS terminates at a trusted reverse proxy; the app itself does not terminate TLS.
- [ ] PostgreSQL and Redis are not publicly exposed.
- [ ] `PUBLISHING_ENABLED=false` unless an approved private channel is configured.
- [ ] `PUBLISHING_ALLOWED_CHANNELS` contains only intended channels.
- [ ] `CORS_ORIGINS` is explicit if a browser frontend is hosted elsewhere.
- [ ] `.env`, `*.session*`, tokens, and session strings are absent from the image and VCS.
- [ ] Every key that was ever committed to the repository is revoked. A public
      repository is a public key store: reverting the commit does not remove
      the key from the history. `pytest tests/test_deployment_contract.py`
      fails when a credential-shaped string is committed again.
- [ ] Database backups are encrypted and access-controlled.
- [ ] Rate limiting and request-body caps are provided by the proxy until application-level limits land.
- [ ] Logs are aggregated and searched for credentials and message bodies (the code does not log them).

Known security gaps in the current code:

- static long-lived API keys with manual rotation;
- no application-level rate limiting or body-size cap;
- no key-management UI;
- no stale-lock reaper for `running` jobs;
- the dashboard stores the key in `localStorage` (same-origin internal tool).

---

## 13. Incident playbooks

### API returns 503 on `/health`

1. Check PostgreSQL: `docker compose ps db`, `pg_isready`.
2. Check `DATABASE_URL` and credentials.
3. Check DB disk space and connection saturation.
4. Restore DB service; `/health` should return 200.
5. If the DB was restored from backup, re-run `alembic upgrade head`.

### Redis is down / worker is idle

1. `docker compose ps redis`; `redis-cli ping`.
2. Restart Redis, then worker and beat.
3. Durable job rows remain in PostgreSQL; dead-lettered or `failed` jobs can be inspected.
4. Re-drive collection/publishing intentionally; do not assume queued messages survived.

### Duplicate posts or repeated ingestion

- `(source_id, external_id)` is the dedupe key. A duplicate returns `409` and does not create a row.
- If a source emits the same text under different message ids, that is **not** deduplicated. Decide whether to fix the collector mapping or add a cross-source dedupe feature; do not delete data casually.
- The collector's checkpoint prevents re-reading the same message on normal runs.

### Suspicious or scam content

1. Risk flags route the opportunity to `needs_review`; they do not reject it.
2. Inspect the original post via `GET /api/v1/ingestion/posts`.
3. Reject the opportunity with a note; the audit event records the actor.
4. Do not publish a flagged item unless a human has explicitly approved it after review.
5. If a source is consistently malicious, deactivate it (`PATCH /sources/{id}/status`) and keep the records for audit.

### Publication failed

1. Read the publication row (`GET /api/v1/publications/{id}`).
2. Check `error` and `attempts`.
3. Check the channel allowlist and Telegram session.
4. Fix the cause; retry while attempts remain.
5. If the row is `sending`, follow the reconciliation procedure above; never blind-resend.

### Leaked API key

1. Remove the key from `AUTH_API_KEYS`.
2. Restart the API (and any process that caches settings).
3. Review `review_events` and `publications.created_by` for actions by that identity.
4. Rotate related keys and invalidate the Telegram session if it may be exposed.

### Worker backlog

1. Check `celery -A app.worker.celery_app:celery_app inspect active`.
2. Check `job_executions` and `dead_letter_jobs`.
3. Scale worker replicas only after confirming jobs are safe to run concurrently; the job runner prevents duplicate execution per idempotency key, but collection sources share checkpoints.
4. Keep a single beat instance.

### Accidental publication

1. Disable publishing immediately (`PUBLISHING_ENABLED=false`) and restart.
2. Delete or edit the message in Telegram manually; the service cannot unsend it.
3. Record the incident; preserve the publication row and review events.
4. Do not delete rows from the database; they are the audit evidence.

---

## 14. Deployment checklist

### 14.1 Single host (Docker Compose)

#### Before deploy

- [ ] `pytest -q` passes.
- [ ] `ruff check app tests migrations` passes.
- [ ] `alembic check` is clean.
- [ ] `docker compose config -q` passes.
- [ ] New migrations are tested against PostgreSQL, both upgrade and downgrade.
- [ ] `.env` has production keys and no dev/example credentials.
- [ ] `PUBLISHING_ENABLED` is correct for the environment.
- [ ] Backups are current.

#### Deploy

1. Run `alembic upgrade head` as a separate step.
2. Deploy the API with `AUTO_CREATE_SCHEMA=false`.
3. Deploy one worker and one beat; verify `/health`.
4. Verify a read endpoint with a key, then the dashboard.
5. Verify collection on a test source; verify a scheduled publication on a private test channel only.

#### After deploy

- Watch `/health`, API 5xx, worker logs, dead letters, and publication failures.
- Confirm `last_success_at` advances for active sources.
- Confirm no secret appeared in logs.
- Keep the previous image available for rollback; database rollback is separate and must be planned.

### 14.2 Split deployment: Vercel (API) + GitHub Actions (collector)

Vercel serves the API and the dashboard. The GitHub Actions workflow is the
only process that can publish: it collects the posts, classifies them, and
runs the autonomous publishing cycle. There is no Celery worker on Vercel.

Both sides use the **same database** and therefore share the schema. That
single fact is the source of most deployment failures, so the rules below are
not optional.

#### Environment

| Variable | Where | Required | Notes |
|---|---|---|---|
| `DATABASE_URL` | Vercel env, Actions secret | yes | The same PostgreSQL database on both sides. |
| `AUTH_API_KEYS` | Vercel env | yes | JSON map of key to role. The dashboard uses it. |
| `AUTO_CREATE_SCHEMA` | Vercel env | yes | Keep it `true` so the API can prepare the database, or `false` when a migration step runs first. |
| `CORS_ORIGINS` | Vercel env | yes | The dashboard origin, never `*`. |
| `PUBLISHING_ALLOWED_CHANNELS` | Vercel env **and** Actions secret | yes | Both sides read the allowlist from their own environment. |
| `TELEGRAM_API_ID` / `TELEGRAM_API_HASH` | Actions secret | yes | Collection only. |
| `TELEGRAM_SESSION_B64` | Actions secret | yes | The base64 of the authorized user session. |
| `TELEGRAM_BOT_TOKEN` | Actions secret | yes | Publishing only. |
| `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL` | Actions secret | yes | The model endpoint. |
| `LLM_TIMEOUT_SECONDS` | Actions secret | no | The workflow defaults it to `180`, which the NVIDIA NIM endpoint needs: it answers in 90-180 seconds. |
| `LLM_MAX_ATTEMPTS`, `LLM_RETRY_WAIT_SECONDS` | Actions secret | no | The workflow defaults them to `2` and `5`. |
| `CLASSIFICATION_PROVIDER` | Actions secret | no | The workflow defaults it to `llm`. With `rules` no post can ever reach the automatic approval threshold. |
| `EXTRACTION_PROVIDER` | Actions secret | no | The workflow defaults it to `llm`. |
| `AUTONOMY_ENABLED`, `AUTONOMY_MODE` | Actions secret | yes | `true` and `supervised` for a pilot, then `production`. |
| `AUTONOMY_TARGET_CHANNEL` | Actions secret | yes | Must also be in `PUBLISHING_ALLOWED_CHANNELS`. |
| `AUTONOMY_APPROVED_SOURCE_IDS` | Actions secret | yes | The ids shown by `python -m scripts.preflight`. |
| `PUBLISHING_ENABLED` | Actions secret | no | The workflow sets it to `true` for the collector. |
| `PUBLISHING_ALLOWED_CHANNELS` | Actions secret | yes | Same value as on Vercel. |

The autonomy settings themselves live in the `autonomy_settings` table and are
owned by the dashboard. A value saved in the dashboard wins over the
environment, so the dashboard and the collector always agree about the
channel, the mode, and the approved sources.

#### Before deploy

- [ ] `pytest -q` passes and `ruff check app tests migrations scripts` passes.
- [ ] The keys from the previous deployment are revoked. A key that was ever
      committed to a public repository is compromised; see §12.
- [ ] The database is reachable from both sides.
- [ ] `python -m scripts.preflight` reports no blocker.

#### Deploy

1. Merge to `main`. The Vercel deployment picks up the API and the dashboard.
2. Set the Actions secrets listed above.
3. Trigger the workflow manually (`workflow_dispatch`) and read the
   **Preflight Diagnostics** step. It prints the effective configuration and
   every reason why nothing would be published.
4. The workflow migrates the database first (`python -m scripts.migrate`), so
   a database that was created by an earlier API boot is repaired instead of
   breaking the job.
5. Keep the autonomy mode `shadow` for the first runs. The dashboard shows
   what the engine would have approved.
6. Switch to `supervised` and then to `production` from the dashboard.

#### After deploy

- [ ] The `Preflight Diagnostics` step of every run lists no blocker.
- [ ] `last_success_at` advances for the active sources.
- [ ] The dashboard shows `publishing_blocked_reason: null`.
- [ ] The first messages appear in the channel, and the count per UTC day
      stays inside `AUTONOMY_DAILY_PUBLISH_LIMIT`.

### 14.3 Rotating the API keys

The API keys live in `AUTH_API_KEYS`. They are the only thing the dashboard
and the collectors use to authenticate, so rotating them means changing the
value in two places and restarting both sides.

1. Generate a new key of at least 16 characters.
2. Add it to `AUTH_API_KEYS` in the Vercel environment and in the
   `AUTH_API_KEYS` secret of the workflow.
3. Redeploy the API and re-run the workflow.
4. Remove the old key from both places and redeploy again.
5. Confirm that the old key no longer authenticates:
   `curl -H "X-API-Key: <old key>" https://<deployment>/api/v1/health`.

A key that has been committed to a public repository has to be revoked, not
just replaced. The history of the repository stays readable after a commit is
reverted.

---

## 15. Known operational gaps

- No CI pipeline is committed; run the quality gates locally.
- No jobs/publications admin UI for dead-letter requeue or manual publication reconciliation.
- No stale-lock reaper for `running` job rows.
- No automatic key rotation or secret manager integration.
- No application-level rate limiting or request-body caps.
- No alerting integration; use your platform's log/metric alerts on the queries above.
- Analytics is in-process SQL; revisit if data volume grows.
- The schema repair path relies on the models and the migrations describing the
  same database. `tests/test_schema_parity.py` enforces it, but a migration
  that is added without the matching model change (or the other way round)
  breaks the repair. Run `alembic check` before every deploy.
- The model calls of a scheduled run are still sequential. A backlog of new
  posts is spread over several runs by `COLLECTION_TIME_BUDGET_SECONDS`; it is
  not processed faster than that.