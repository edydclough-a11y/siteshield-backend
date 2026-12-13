# SiteShield Backend

Automated construction site diary API. Site notes (typed, photo, or voice)
are ingested, auto-classified into diary categories
(`safety · defect · quality · progress · environmental · general`), stored
with attachments, and rolled up into a daily site diary.

Rebuilt from Mario's original Perplexity session (2 Oct 2026) after the
Replit deployment stalled. This codebase runs anywhere: locally, Replit,
Railway, Render, or any Docker host.

## Quick start (local)

```bash
cd siteshield-backend
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python main.py                   # http://localhost:8080  (docs at /docs)
```

With no environment variables set it uses a local SQLite database
(`siteshield.db`) and local file storage (`uploads/`) — zero config.
Auth is off in this dev mode; the startup log and `GET /` say so.

## Test it

```bash
# Health
curl http://localhost:8080/

# Ingest a defect note -> expect "category": "defect"
curl -X POST http://localhost:8080/ingest \
  -F "user_id=usr_mario" \
  -F "project_id=proj_heathfield" \
  -F "raw_text=Crack in east wall near window 3. Recommend sealing." \
  -F "title=East Wall Inspection" \
  -F "source=site-walk"

# Ingest with a photo attached
curl -X POST http://localhost:8080/ingest \
  -F "user_id=usr_mario" \
  -F "project_id=proj_heathfield" \
  -F "raw_text=Scaffold not secured on north elevation, fall hazard" \
  -F "file=@scaffold.jpg"

# List / filter
curl "http://localhost:8080/ingest?project_id=proj_heathfield&category=safety"

# Daily diary rollup
curl "http://localhost:8080/projects/proj_heathfield/diary"

# Move a record through its lifecycle
curl -X PATCH http://localhost:8080/ingest/<record-id> \
  -H "Content-Type: application/json" \
  -d '{"status": "actioned"}'

# Voice note (stub transcript until a speech key is set — see below)
curl -X POST http://localhost:8080/ingest/voice \
  -F "user_id=usr_mario" \
  -F "project_id=proj_heathfield" \
  -F "language=ro" \
  -F "file=@note.m4a"
```

Run the test suite (72 tests: classification cases from the original
session, CRUD, diary rollup, voice stub, auth, projects/snags,
daily-log mirror, Supabase-mode UUID validation, v1.1 snag
workflow/photos, variations, diary export, project summary, search,
upload guards and request IDs, the AI fallback chain, and Sprint 1
site_logs persistence + RAMS audit — all with mocked AI providers,
no network):

```bash
pip install pytest httpx
pytest -q
```

## API summary

| Endpoint | Method | Purpose |
|---|---|---|
| `/` | GET | Health + mode (auth/persistence) |
| `/ingest` | POST | Ingest a note (multipart). Returns record + `category`, `confidence`, `matched_keywords` |
| `/ingest/voice` | POST | Ingest an audio note; transcribes/translates, classifies, stores |
| `/ingest` | GET | List records. Filters: `project_id`, `category`, `status`, `user_id`; `limit`/`offset` pagination |
| `/ingest/{id}` | GET | One record with attachments |
| `/ingest/{id}` | PATCH | Update `status`: `new → reviewed → actioned → closed` |
| `/projects/{project_id}/diary?date=YYYY-MM-DD` | GET | Daily diary rollup grouped by category |
| `/projects/{project_id}/diary/export?from=&to=&format=md\|csv` | GET | Diary evidence pack for a date range (Markdown or CSV download) |
| `/projects/{project_id}/summary?from=&to=` | GET | Weekly-report numbers: diary activity, snag position, variation exposure (default last 7 days) |
| `/projects` | GET | List projects |
| `/projects` | POST | Create a project (`project_name`, `project_code`, `address`, `client_name`, `user_id`) |
| `/projects/{project_id}/snags` | GET | Snags for a project. Filters: `status`, `trade_assigned`, `severity`; paging |
| `/snags` | POST | Create a snag |
| `/snags/{id}` | GET / PATCH | One snag; PATCH moves the workflow `open → in_progress → ready_for_inspection → closed` (or `rejected`), reassigns trade/severity |
| `/snags/{id}/photos` | POST | Attach a photo to a snag (multipart); stored path becomes `media_url` |
| `/variations` | POST | Record a variation/daywork (`title`, `delay_hours`, `estimated_cost`, `cost_impact_flag`) |
| `/projects/{project_id}/variations` | GET | Variations with estimated-cost and delay-hour totals |
| `/variations/{id}` | PATCH | Variation lifecycle: `draft → submitted → agreed` (or `rejected`) |
| `/ai/structure-diary` | POST | Raw transcript → structured diary JSON via AI fallback chain (below). Body: `{transcript, language?}` |
| `/api/v1/process-log` | POST | Voice transcript → `StructuredSiteEntry` (site_logs shape, variation shield), auto-saved to `site_logs`. Body: `{project_name, contract_type?, raw_transcript}`; response adds `saved` / `save_error` |
| `/api/v1/audit-rams` | POST | RAMS audit → `RamsAuditResult`. Body: `{project_name, contractor_name, activity_title, rams_text}` |

`GET /ingest` also takes `q=` for free-text search over note text and
titles, and list responses carry `has_more` / `next_offset` for paging.
Uploads are capped (`SITESHIELD_MAX_UPLOAD_MB`, default 25 MB → HTTP 413)
and limited to evidence types (photos, PDF, audio → HTTP 415 otherwise);
note text is capped at 10,000 characters. Every response carries an
`X-Request-ID` header for support tracing, and CORS origins can be
locked down with `SITESHIELD_CORS_ORIGINS` (comma-separated).

`/ingest` and `/ingest/voice` also accept `?create_snag=true`: when the
note classifies as a **defect**, a snag is opened automatically
(`description` = the note, `severity` from classifier confidence:
≥0.8 high, ≥0.5 medium, else low, `status` = `open`) and returned in
the response as `snag`.

In Supabase mode `project_id` must be the UUID of an existing project
(create one with `POST /projects` first); anything else returns a clear
422. SQLite mode accepts free-text project ids. Every ingested note is
also mirrored into `daily_logs` (one row per project per day,
transcripts appended) so the existing diary table stays the diary of
record; that mirror is best-effort and never fails an ingest.
| `/docs` | GET | Swagger UI |

**Multipart, always.** `/ingest` accepts `multipart/form-data` only.
Sending JSON to it was the cause of the original 500 errors — the Flutter
client in `flutter/` is written to match.

## Configuration

Copy `.env.example` and set what you need (host dashboards: Replit
Secrets, Railway Variables, Render Environment):

| Variable | Effect |
|---|---|
| `SITESHIELD_API_KEY` | When set, requests need header `X-API-Key: <value>`. Unset = dev mode, no auth. **Set this before going public.** |
| `SUPABASE_URL` + `SUPABASE_KEY` | Switches persistence + file storage to Supabase (run `supabase_schema.sql` first). Use the **service_role** key server-side only. |
| `SUPABASE_STORAGE_BUCKET` | Attachment bucket name (default `site-attachments`). |
| `OPENAI_API_KEY` | Real voice transcription + English translation (Whisper). |
| `DEEPGRAM_API_KEY` | Real voice transcription (Deepgram Nova-2). |
| `GEMINI_API_KEY` | AI chain provider 1 — Gemini Flash (free tier, Google AI Studio). |
| `GROQ_API_KEY` | AI chain provider 2 — Groq Llama-3.3-70B (free tier). |
| `OPENROUTER_API_KEY` | AI chain provider 3 — OpenRouter free models. |
| `GEMINI_MODEL` / `GROQ_MODEL` / `OPENROUTER_MODEL` | Optional model overrides for the AI chain. |
| `SITESHIELD_DB_PATH`, `UPLOAD_DIR` | Local SQLite/uploads locations (no-Supabase mode). |
| `PORT` | Listen port (default 8080). |

## Supabase setup (production persistence)

Mario's SiteShield project already exists: ref `lnbndxawnxcvgootbgbm`,
URL `https://lnbndxawnxcvgootbgbm.supabase.co` (SiteShield org).

1. SQL Editor → paste and run `supabase_schema.sql` (adds `site_records`
   and `attachments` alongside the existing `projects`/`daily_logs`/
   `snags` tables, indexes, RLS deny-by-default, and the
   `site-attachments` storage bucket). Already applied 2026-12-07.
2. Project Settings → API Keys: copy the **secret** (service_role) key
   into `SUPABASE_KEY` on your host. `SUPABASE_URL` is pre-filled in
   `.env.example`.
3. Restart the backend — `GET /` should report `"persistence": "supabase"`.

Status 2026-12-07: **schema applied** — `site_records` and `attachments`
were created alongside Mario's pre-existing `projects`, `daily_logs`,
`profiles`, `snags` and `variations` tables, plus the private
`site-attachments` bucket (`supabase_schema.sql` now records the
as-applied version; `site_records.project_id` is a uuid FK to the
existing `projects.id`). The backend is aligned to this schema:
Supabase mode requires UUID project ids (clear 422 otherwise), mirrors
every ingested note into `daily_logs` (the diary of record, best-effort),
and exposes `GET/POST /projects`, `GET /projects/{id}/snags`,
`POST /snags`, plus `?create_snag=true` on ingest to open a snag for
defect notes.

**Still blocked on the key:** the secret key stored for this project was
rejected by PostgREST with `401 Invalid API key` again on 2026-12-07
after re-entry, so the cloud round-trip smoke test could not run. The
key entered must be the **secret (service_role) key from this project's**
Settings → API Keys page (ref `lnbndxawnxcvgootbgbm`) — not the Allied
Recovery project's key and not a publishable/anon key. Once the correct
key is stored, re-run the smoke test (insert project + defect record,
read back, delete). Until then the backend runs on its SQLite fallback,
which is fully tested (27 tests).

The Flutter app never holds Supabase keys; it talks only to this API.

## Deploy

### Replit (Mario's original target)
1. Create/import a Python Repl and add these files (`main.py`,
   `requirements.txt`, `.replit` are already shaped for it).
2. Shell: `pip install -r requirements.txt`
3. Set Secrets: `SITESHIELD_API_KEY`, plus Supabase keys if used.
4. Run, then **Deploy → Reserved VM** (not Static — that caused the
   original "no previewable artifacts" 404).
5. Test: `curl -X POST https://<your-app>.replit.app/ingest -F ...`
   and check `"category": "defect"` comes back for the crack example.

### Railway / Render
- Railway: New Project → Deploy from GitHub/Dockerfile → set env vars →
  generate a public domain. The included `Dockerfile` is detected
  automatically.
- Render: New Web Service → Docker → set env vars → deploy. Add a
  persistent disk mounted at `/app/data` if not using Supabase.

### Any Docker host
```bash
docker build -t siteshield .
docker run -p 8080:8080 -e SITESHIELD_API_KEY=choose-a-long-random-value siteshield
```

## Flutter client

`flutter/` contains `api_service.dart`, `main.dart` (ambient record-button
home screen with recent entries) and `ingest_screen.dart` (manual note +
photo/file form). Drop them into a Flutter project:

```bash
flutter create siteshield
# copy flutter/*.dart into siteshield/lib/
# pubspec.yaml dependencies: http, image_picker, file_picker
# (add record + path_provider + permission_handler when wiring the mic)
flutter pub get
flutter run --dart-define=SITESHIELD_BASE_URL=https://your-deployed-backend
```

Point `SITESHIELD_BASE_URL` at wherever the backend is deployed (Replit,
Railway, Render…). If `SITESHIELD_API_KEY` is set on the server, pass the
same value with `--dart-define=SITESHIELD_API_KEY=...`. API errors now
surface the server's message in the app instead of a bare failure.

## Classification

Weighted keyword scoring across the six categories (see `KEYWORDS` in
`main.py` — tune weights/terms freely; UK site vocabulary included:
RAMS, Permit to Dig, snagging, MVHR, first/second fix…). Responses carry
`category`, `confidence` (winning share of matched weight),
`matched_keywords`, and per-category `scores`. Safety wins ties by design.

## Voice pipeline

`POST /ingest/voice` accepts an audio file + optional `language`
(`ro`, `pl`, `en`, …). With `OPENAI_API_KEY` it transcribes with Whisper
and translates to English; with `DEEPGRAM_API_KEY` it transcribes with
Nova-2. With neither, it stores a clearly-marked stub transcript so the
app flow is testable today. The English text is classified and stored as
the diary entry; the audio is kept as an attachment.

## AI routing chain

`ai_router.py` implements the directive fallback chain —
**Gemini Flash → Groq Llama-3.3-70B → OpenRouter free tier** — with
strict Pydantic JSON schema enforcement. Providers without a key are
skipped; each configured provider gets one retry, then the chain falls
through on timeout, rate limit, HTTP error, invalid JSON, or schema
validation failure. A malformed answer is never returned.

Schemas: `DiaryEntry` (voice-note structuring), `StructuredSiteEntry`
(voice-log → site_logs columns, migration 003), `VariationRecord`
(carries JCT Relevant Event/Matter or NEC4 Compensation Event
Clause 60.1 reference fields), `RamsAuditResult` + `ComplianceGap`
(RAMS audit, below). All reject extra fields.

`POST /ai/structure-diary` (X-API-Key auth as elsewhere):

```json
// request
{"transcript": "duct clash in ceiling void, flame to re-route before friday", "language": "en"}
// 200 response
{"diary_entry": {"title": "...", "summary_en": "...", "category": "defect",
  "safety_flag": false, "confidence": 0.9, "...": "..."},
 "provider": "gemini", "model": "gemini-2.5-flash", "latency_ms": 812}
```

`POST /api/v1/process-log` (X-API-Key auth; Mario reference flow
2026-12-13) runs the same chain with the UK Senior Commercial Manager /
QS system prompt verbatim and returns the site_logs-shaped entry:

```json
// request
{"project_name": "Heathfield House", "contract_type": "JCT_DB",
 "raw_transcript": "eight lads on site, drawings came late..."}
// 200 response
{"entry": {"cleaned_english_entry": "...", "labour_count": 8,
  "weather_delay_hours": 0.0, "is_variation_trigger": true,
  "contract_clause_ref": "JCT DB 2016 cl. 2.29.2 — late instruction",
  "commercial_notice_draft": "..."},
 "provider": "gemini", "model": "gemini-2.5-flash", "latency_ms": 812,
 "saved": true, "save_error": null}
```

Every process-log entry auto-saves into `site_logs`
(`migrations/003_site_logs_variation_shield.sql`): the project is
found or created by `project_name` + `contract_type` (a same-name
project created earlier without a contract type is adopted), and the
row maps `raw_transcript`, `cleaned_english_entry`,
`weather_delay_hours`, `labour_count`, `is_variation_trigger`,
`contract_clause_ref`, `commercial_notice_draft`, with
`estimated_cost_impact` defaulting to 0 and `status` `DRAFT`.
Persistence is best-effort and never fails the AI reply: if migration
003 is not applied yet or Supabase keys are missing/invalid, the
response is still 200 with `"saved": false` and `"save_error"` set to
the reason. SQLite mode mirrors the same `site_logs` table locally.

`POST /api/v1/audit-rams` (X-API-Key header auth; Mario reference
2026-12-13) audits a RAMS with the UK Tier-1 Principal Contractor
Senior Site Manager & H&S Auditor (SMSTS/NEBOSH) system prompt —
CDM 2015, HSWA 1974, WAHR 2005, LOLER 1998, COSHH/silica RPE
face-fit, HSG47 CAT & Genny/permit to dig; generic boilerplate,
missing PPE ratings (EN388, FFP3 + face-fit, S3), plant/lifting
competency (CPCS/NPORS, lift plan, exclusion zones), missing
emergency rescue plan and sequencing contradictions:

```json
// request
{"project_name": "Heathfield House", "contractor_name": "SteelCo Ltd",
 "activity_title": "Structural steel erection", "rams_text": "..."}
// 200 response
{"audit": {"approval_status": "REJECTED", "overall_score": 38,
  "cdm_2015_compliant": false, "summary": "...",
  "gaps": [{"category": "Plant & Lifting", "severity": "CRITICAL",
            "issue": "...", "required_amendment": "..."}],
  "rejection_email_draft": "..."},
 "provider": "gemini", "model": "gemini-2.5-flash", "latency_ms": 812}
```

Gap categories are `CDM 2015` / `PPE` / `Plant & Lifting` /
`Sequencing` / `Emergency`; severities `CRITICAL` / `MAJOR` /
`ADVISORY`; `overall_score` is enforced 0–100. Any `CRITICAL` gap
forces `approval_status` to `REJECTED` in schema validation, whatever
the model returned.

No provider key configured → `503 {"detail": {"error":
"ai_not_configured", "missing_env_vars": [...]}}`. Every configured
provider failing → `502` with per-provider reasons. Enable by setting
any one of `GEMINI_API_KEY` / `GROQ_API_KEY` / `OPENROUTER_API_KEY`
(all have free tiers) in the host's environment — no code change.

## Project layout

```
siteshield-backend/
├── main.py               FastAPI app (API, classifier, storage, voice)
├── ai_router.py          AI fallback chain (Gemini -> Groq -> OpenRouter)
├── test_main.py          pytest suite
├── test_ai_router.py     AI chain tests (mocked providers, no network)
├── test_sprint1_backend.py  Sprint 1: site_logs persistence + RAMS audit
├── migrations/003_site_logs_variation_shield.sql  site_logs + contract_type
├── requirements.txt
├── .replit               Replit run config
├── Dockerfile
├── .env.example
├── supabase_schema.sql   Supabase/Postgres schema + RLS + storage bucket
├── README.md
└── flutter/
    ├── api_service.dart  API client (multipart, error surfacing)
    ├── main.dart         Ambient record-button home screen
    └── ingest_screen.dart Manual note + photo/file form
```
