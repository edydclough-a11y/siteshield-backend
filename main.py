"""
SiteShield backend — automated construction site diary.

FastAPI service that ingests site notes (typed or voice) from the SiteShield
Flutter client, auto-classifies them into diary categories, stores them with
optional photo/file attachments, and rolls them up into a daily site diary.

Contract (from Mario's original Perplexity session, 2 Oct 2026):
  POST /ingest          multipart/form-data: user_id, project_id, raw_text
                        (required); title, source, file (optional).
                        Returns the stored record including `category`.
  GET  /ingest          list records (filters + pagination)
  GET  /ingest/{id}     fetch one record
  PATCH /ingest/{id}    update status (new/reviewed/actioned/closed)
  GET  /projects/{project_id}/diary?date=YYYY-MM-DD   daily diary rollup
  GET  /projects        list projects
  POST /projects        create a project (project_name, project_code,
                        address, client_name, user_id)
  GET  /projects/{project_id}/snags   snags for a project (filters + paging)
  POST /snags           create a snag (ingest also accepts
                        ?create_snag=true to open one for defect notes)
  GET  /snags/{id}      fetch one snag
  PATCH /snags/{id}     snag workflow: open -> in_progress ->
                        ready_for_inspection -> closed (or rejected)
  POST /snags/{id}/photos   attach a photo to a snag (multipart)
  POST /variations      record a variation/daywork (delay hours, est. cost)
  GET  /projects/{project_id}/variations   variations + cost/delay totals
  PATCH /variations/{id}   variation lifecycle: draft/submitted/agreed/rejected
  GET  /projects/{project_id}/diary/export?from=&to=&format=md|csv
                        diary evidence pack for a date range
  GET  /projects/{project_id}/summary?from=&to=   weekly-report numbers
  POST /ingest/voice    audio upload -> transcript/translation -> record
  POST /api/v1/process-log  voice transcript -> StructuredSiteEntry (site_logs);
                        auto-saves to site_logs, response carries
                        saved/save_error (save failure never fails the AI reply)
  POST /api/v1/audit-rams   RAMS text -> RamsAuditResult (approval status,
                        score, CDM 2015 compliance, compliance gaps,
                        rejection email draft; CRITICAL gap => REJECTED)
  POST /api/v1/public/audit-rams  same audit, no API key (lead magnet):
                        + email (validated) / company?, IP rate limit
                        5/day, lead logged to rams_leads (lead_saved),
                        optional ALERT_WEBHOOK_URL founder alert
  POST /ai/structure-diary  raw transcript -> structured diary JSON via
                        AI fallback chain (Gemini -> Groq -> OpenRouter;
                        see ai_router.py, keys from env)
  GET  /                health check
  /docs                 Swagger UI

v1.1 hardening: free-text search (?q=) on GET /ingest, has_more/next_offset
pagination fields, upload size cap (SITESHIELD_MAX_UPLOAD_MB, default 25 MB,
413) and evidence-only content types (415), note/title length caps,
enum validation on snag/variation fields, X-Request-ID on every response,
CORS origins via SITESHIELD_CORS_ORIGINS.

Persistence:
  - Supabase (Postgres via supabase-py) when SUPABASE_URL and SUPABASE_KEY
    environment variables are set. Matches Mario's live schema: projects
    (uuid id), daily_logs (diary of record — ingest mirrors each note into
    the day's log, best-effort), snags, site_records, attachments.
    project_id must be a UUID of an existing project in this mode.
  - Local SQLite fallback otherwise, so the service runs anywhere with
    zero configuration (Replit, Railway, Render, a laptop). SQLite mode
    accepts free-text project ids and mirrors the same tables.

Auth:
  - X-API-Key header checked against SITESHIELD_API_KEY when that env var
    is set. When unset the API runs in documented dev mode (no auth) so
    local testing works out of the box. Set the key before deploying
    publicly.
  - POST /api/v1/process-log and /api/v1/audit-rams additionally accept
    a partner key in X-SiteShield-Key, validated by SHA-256 hash
    against partner_api_keys (migration 004; active flag + daily rate
    limit). Supabase/table unavailable => partner key 401, X-API-Key
    path unaffected. POST /api/v1/public/audit-rams needs no key.

Known historical bug fixed here: an earlier backend expected a JSON body
while the Flutter client sent multipart/form-data, producing HTTP 500s.
Every ingest endpoint below accepts multipart form-data explicitly.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator

logger = logging.getLogger("siteshield")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = str(BASE_DIR / "siteshield.db")
DEFAULT_UPLOAD_DIR = str(BASE_DIR / "uploads")

CATEGORIES = ("safety", "defect", "quality", "progress", "environmental", "general")
STATUSES = ("new", "reviewed", "actioned", "closed")
SNAG_STATUSES = ("open", "in_progress", "ready_for_inspection", "closed", "rejected")
SNAG_SEVERITIES = ("critical", "high", "medium", "low", "cosmetic")
VARIATION_STATUSES = ("draft", "submitted", "agreed", "rejected")

# Supabase schema stores capitalised labels (CHECK constraints); the API
# speaks lowercase workflow values. Translate at the store boundary.
SNAG_STATUS_TO_DB = {
    "open": "Open",
    "in_progress": "In Progress",
    "ready_for_inspection": "Ready for Inspection",
    "closed": "Closed",
    "rejected": "Rejected",
}
SNAG_STATUS_FROM_DB = {v: k for k, v in SNAG_STATUS_TO_DB.items()}
SNAG_STATUS_FROM_DB["Resolved"] = "closed"  # legacy label
SNAG_SEVERITY_TO_DB = {
    "critical": "Critical",
    "high": "High",
    "medium": "Medium",
    "low": "Low",
    "cosmetic": "Cosmetic",
}
SNAG_SEVERITY_FROM_DB = {v: k for k, v in SNAG_SEVERITY_TO_DB.items()}
VARIATION_STATUS_TO_DB = {
    "draft": "Draft",
    "submitted": "Submitted",
    "agreed": "Approved",
    "rejected": "Rejected",
}
VARIATION_STATUS_FROM_DB = {v: k for k, v in VARIATION_STATUS_TO_DB.items()}


def _snag_to_db(snag: dict[str, Any]) -> dict[str, Any]:
    row = dict(snag)
    if row.get("status") in SNAG_STATUS_TO_DB:
        row["status"] = SNAG_STATUS_TO_DB[row["status"]]
    if row.get("severity") in SNAG_SEVERITY_TO_DB:
        row["severity"] = SNAG_SEVERITY_TO_DB[row["severity"]]
    return row


def _snag_from_db(row: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    if not row:
        return row
    out = dict(row)
    if out.get("status") in SNAG_STATUS_FROM_DB:
        out["status"] = SNAG_STATUS_FROM_DB[out["status"]]
    if out.get("severity") in SNAG_SEVERITY_FROM_DB:
        out["severity"] = SNAG_SEVERITY_FROM_DB[out["severity"]]
    return out


def _variation_to_db(variation: dict[str, Any]) -> dict[str, Any]:
    row = dict(variation)
    if row.get("status") in VARIATION_STATUS_TO_DB:
        row["status"] = VARIATION_STATUS_TO_DB[row["status"]]
    return row


def _variation_from_db(row: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    if not row:
        return row
    out = dict(row)
    if out.get("status") in VARIATION_STATUS_FROM_DB:
        out["status"] = VARIATION_STATUS_FROM_DB[out["status"]]
    return out

MAX_RAW_TEXT_CHARS = 10_000
MAX_TITLE_CHARS = 200
MAX_SOURCE_CHARS = 100
DEFAULT_MAX_UPLOAD_MB = 25

# Attachment content types accepted on ingest / snag photos. Site evidence
# is photos, PDFs (tickets, RAMS) and audio; anything else is rejected so
# the evidence store cannot be used as a general file dump.
ALLOWED_UPLOAD_PREFIXES = ("image/", "audio/")
ALLOWED_UPLOAD_TYPES = {
    "application/pdf",
    "text/plain",
    "application/octet-stream",  # some Android recorders/cameras send this
}


class UploadTooLargeError(ValueError):
    """Raised when an upload exceeds SITESHIELD_MAX_UPLOAD_MB."""


class UnsupportedUploadTypeError(ValueError):
    """Raised when an upload's content type is not site evidence."""


def max_upload_bytes() -> int:
    try:
        mb = float(os.environ.get("SITESHIELD_MAX_UPLOAD_MB", DEFAULT_MAX_UPLOAD_MB))
    except ValueError:
        mb = DEFAULT_MAX_UPLOAD_MB
    return int(mb * 1024 * 1024)


def check_upload(content: bytes, content_type: Optional[str]) -> None:
    if len(content) > max_upload_bytes():
        raise UploadTooLargeError(
            f"file exceeds the {max_upload_bytes() // (1024 * 1024)} MB upload limit"
        )
    ctype = (content_type or "").lower()
    if ctype and not (
        ctype.startswith(ALLOWED_UPLOAD_PREFIXES) or ctype in ALLOWED_UPLOAD_TYPES
    ):
        raise UnsupportedUploadTypeError(
            f"unsupported file type {ctype!r} — upload a photo, PDF or audio file"
        )

# --------------------------------------------------------------------------
# Classification engine
#
# Weighted keyword scoring. Each category owns a dict of keyword/phrase ->
# weight. Matching is case-insensitive and word-boundary aware for single
# words; multi-word phrases match as substrings. The winning category is the
# highest total weight; ties break by CATEGORY_PRIORITY (safety first: on a
# building site a safety signal must never lose to a progress signal).
# Confidence = winning weight / total matched weight across all categories,
# so a note matching only one category scores 1.0.
# --------------------------------------------------------------------------

CATEGORY_PRIORITY = ("safety", "defect", "environmental", "quality", "progress", "general")

KEYWORDS: dict[str, dict[str, float]] = {
    "safety": {
        "scaffold": 3.0, "fall": 3.0, "hazard": 3.0, "unsafe": 3.0,
        "injury": 3.0, "injured": 3.0, "accident": 3.0, "near miss": 3.0,
        "not secured": 3.0, "unsecured": 3.0, "harness": 2.5,
        "permit to dig": 2.5, "confined space": 2.5, "hot works": 2.5,
        "ppe": 2.0, "hard hat": 2.0, "hi-vis": 2.0, "hi vis": 2.0,
        "guardrail": 2.5, "edge protection": 2.5, "trip hazard": 3.0,
        "fire": 2.5, "asbestos": 3.0, "gas leak": 3.0, "electric shock": 3.0,
        "rams": 1.5, "toolbox talk": 1.5, "risk assessment": 2.0,
        "danger": 2.5, "dangerous": 2.5, "collapse": 3.0, "collapsed": 3.0,
        "ladder": 1.5, "excavation unsupported": 3.0, "shoring": 1.5,
    },
    "defect": {
        "crack": 3.0, "cracked": 3.0, "damage": 2.5, "damaged": 2.5,
        "water damage": 3.0, "leak": 2.5, "leaking": 2.5, "broken": 2.5,
        "defect": 3.0, "snag": 2.5, "snagging": 2.5, "fault": 2.0,
        "faulty": 2.5, "not working": 2.0, "failed": 2.0, "failure": 2.0,
        "damp": 2.0, "mould": 2.0, "mold": 2.0, "stain": 1.5,
        "misaligned": 2.0, "out of plumb": 2.5, "out of level": 2.5,
        "missing": 1.5, "loose": 1.5, "chipped": 2.0, "scratched": 1.5,
        "dent": 1.5, "dented": 1.5, "hole": 1.5, "gap": 1.0,
        "repair": 1.5, "rectify": 2.0, "remedial": 2.0, "make good": 2.0,
        "settlement": 2.0, "subsidence": 2.5, "spalling": 2.5,
        "delamination": 2.5, "blown": 1.5,
    },
    "quality": {
        "smudge": 2.0, "smudges": 2.0, "smudged": 2.0, "finish": 1.5,
        "finishes": 1.5, "tolerance": 2.0, "tolerances": 2.0,
        "workmanship": 2.5, "poor quality": 2.5, "standard": 1.0,
        "specification": 1.5, "spec": 1.0, "inspection": 1.5,
        "inspect": 1.5, "sign off": 2.0, "signed off": 2.0,
        "benchmark": 2.0, "sample panel": 2.0, "mock-up": 2.0, "mockup": 2.0,
        "uneven": 2.0, "rough": 1.5, "smooth": 1.0, "lipping": 2.5,
        "grout": 1.5, "sealant": 1.5, "paint run": 2.0, "overspray": 2.0,
        "mortar smudges": 2.5, "clean": 1.0, "tidy": 1.0,
        "rework": 2.5, "redo": 2.0, "reject": 2.0, "rejected": 2.0,
    },
    "progress": {
        "completed": 2.5, "complete": 2.0, "finished": 2.0, "installed": 2.0,
        "brickwork": 2.0, "blockwork": 2.0, "concrete pour": 2.5,
        "poured": 2.0, "erected": 2.0, "framing": 1.5, "framed": 2.0,
        "roof": 1.0, "roofing": 1.5, "tiling": 1.5, "tiled": 1.5,
        "plastered": 2.0, "plastering": 1.5, "first fix": 2.0,
        "second fix": 2.0, "fit-out": 1.5, "fit out": 1.5,
        "delivered": 1.5, "delivery": 1.0, "on programme": 2.0,
        "ahead of programme": 2.5, "behind programme": 2.0, "delay": 1.5,
        "delayed": 1.5, "started": 1.5, "commenced": 1.5, "underway": 1.5,
        "milestone": 2.0, "handover": 2.0, "plot": 1.0, "foundation": 1.5,
        "foundations": 1.5, "drainage installed": 2.5, "ducting": 1.5,
        "cabling": 1.5, "cladding": 1.5, "joinery": 1.5, "mvhr": 1.5,
    },
    "environmental": {
        "rain": 2.5, "heavy rain": 3.0, "storm": 2.5, "flood": 3.0,
        "flooding": 3.0, "drainage": 2.0, "blocked drain": 3.0,
        "drainage blocked": 3.0, "water ingress": 2.5, "puddle": 2.0,
        "standing water": 2.5, "mud": 1.5, "muddy": 1.5, "frost": 2.0,
        "snow": 2.0, "ice": 1.5, "wind": 1.5, "high winds": 2.5,
        "heat": 1.5, "heatwave": 2.5, "dust": 1.5, "noise": 1.5,
        "spill": 2.5, "oil spill": 3.0, "diesel spill": 3.0,
        "contamination": 2.5, "contaminated": 2.5, "waste": 1.5,
        "skip": 1.0, "recycling": 1.5, "wildlife": 2.0, "nesting": 2.0,
        "tree": 1.0, "roots": 1.5, "weather": 1.5, "groundwater": 2.0,
        "water table": 2.0, "silt": 2.0, "runoff": 2.0,
    },
    "general": {},
}


def _keyword_matches(text_lower: str, keyword: str) -> bool:
    if " " in keyword or "-" in keyword:
        return keyword in text_lower
    return re.search(rf"\b{re.escape(keyword)}\b", text_lower) is not None


def classify(raw_text: str) -> dict[str, Any]:
    """Classify a site note. Returns category, confidence, matched keywords, scores."""
    text_lower = (raw_text or "").lower()
    scores: dict[str, float] = {}
    matched: dict[str, list[str]] = {}
    for category, keywords in KEYWORDS.items():
        total = 0.0
        hits: list[str] = []
        for keyword, weight in keywords.items():
            if _keyword_matches(text_lower, keyword):
                total += weight
                hits.append(keyword)
        if total > 0:
            scores[category] = total
            matched[category] = hits

    if not scores:
        return {
            "category": "general",
            "confidence": 0.0,
            "matched_keywords": [],
            "scores": {},
        }

    best = max(scores.values())
    winners = [c for c, s in scores.items() if s == best]
    category = next(c for c in CATEGORY_PRIORITY if c in winners)
    total_weight = sum(scores.values())
    confidence = round(best / total_weight, 3) if total_weight else 0.0
    return {
        "category": category,
        "confidence": confidence,
        "matched_keywords": matched.get(category, []),
        "scores": {k: round(v, 2) for k, v in scores.items()},
    }


# --------------------------------------------------------------------------
# Storage layer
# --------------------------------------------------------------------------

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id() -> str:
    return str(uuid.uuid4())


# Sprint 3: public RAMS audit + partner keys (migration 004).
PUBLIC_AUDIT_DAILY_IP_LIMIT = 5
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def hash_partner_key(partner_key: str) -> str:
    """SHA-256 hex of a partner key — the only form stored in
    partner_api_keys.key_hash (see migration 004 for provisioning)."""
    return hashlib.sha256(partner_key.encode("utf-8")).hexdigest()


def build_site_log_row(
    project_id: str, raw_transcript: str, entry: dict[str, Any]
) -> dict[str, Any]:
    """Map a StructuredSiteEntry onto site_logs columns (migration 003).

    estimated_cost_impact is not produced by the model, so it defaults
    to 0 for downstream commercial valuation; status starts at DRAFT.
    """
    return {
        "id": _new_id(),
        "project_id": project_id,
        "raw_transcript": raw_transcript,
        "cleaned_english_entry": entry.get("cleaned_english_entry"),
        "weather_delay_hours": entry.get("weather_delay_hours") or 0,
        "labour_count": entry.get("labour_count") or 0,
        "is_variation_trigger": bool(entry.get("is_variation_trigger")),
        "contract_clause_ref": entry.get("contract_clause_ref"),
        "estimated_cost_impact": entry.get("estimated_cost_impact") or 0,
        "commercial_notice_draft": entry.get("commercial_notice_draft"),
        "status": "DRAFT",
        "created_at": _now_iso(),
    }


class SQLiteStore:
    """Local SQLite persistence — the zero-config fallback."""

    requires_uuid_project_id = False

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY,
                    name TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS site_records (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    title TEXT,
                    raw_text TEXT NOT NULL,
                    source TEXT,
                    category TEXT NOT NULL,
                    confidence REAL NOT NULL DEFAULT 0,
                    matched_keywords TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'new',
                    language TEXT,
                    transcript TEXT,
                    translation TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_records_project ON site_records(project_id);
                CREATE INDEX IF NOT EXISTS idx_records_category ON site_records(category);
                CREATE INDEX IF NOT EXISTS idx_records_created ON site_records(created_at);
                CREATE TABLE IF NOT EXISTS attachments (
                    id TEXT PRIMARY KEY,
                    record_id TEXT NOT NULL REFERENCES site_records(id) ON DELETE CASCADE,
                    filename TEXT NOT NULL,
                    content_type TEXT,
                    size_bytes INTEGER,
                    storage_path TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_attachments_record ON attachments(record_id);
                CREATE TABLE IF NOT EXISTS daily_logs (
                    id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    user_id TEXT,
                    log_date TEXT NOT NULL,
                    weather_summary TEXT,
                    headcount INTEGER,
                    raw_transcript TEXT,
                    original_language TEXT,
                    formatted_english_summary TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE(project_id, log_date)
                );
                CREATE TABLE IF NOT EXISTS snags (
                    id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    plot_or_location TEXT,
                    trade_assigned TEXT,
                    description TEXT,
                    severity TEXT,
                    media_url TEXT,
                    status TEXT NOT NULL DEFAULT 'open',
                    created_at TEXT NOT NULL,
                    updated_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_snags_project ON snags(project_id);
                CREATE TABLE IF NOT EXISTS variations (
                    id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT,
                    delay_hours REAL,
                    cost_impact_flag INTEGER NOT NULL DEFAULT 0,
                    estimated_cost REAL,
                    status TEXT NOT NULL DEFAULT 'draft',
                    created_at TEXT NOT NULL,
                    updated_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_variations_project ON variations(project_id);
                CREATE TABLE IF NOT EXISTS site_logs (
                    id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    raw_transcript TEXT NOT NULL,
                    cleaned_english_entry TEXT NOT NULL,
                    weather_delay_hours REAL NOT NULL DEFAULT 0,
                    labour_count INTEGER NOT NULL DEFAULT 0,
                    is_variation_trigger INTEGER NOT NULL DEFAULT 0,
                    contract_clause_ref TEXT,
                    estimated_cost_impact REAL NOT NULL DEFAULT 0,
                    commercial_notice_draft TEXT,
                    status TEXT NOT NULL DEFAULT 'DRAFT',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_site_logs_project ON site_logs(project_id);
                """
            )
            # Migrations for databases created before v1.1.
            snag_cols = {row[1] for row in conn.execute("PRAGMA table_info(snags)")}
            if "updated_at" not in snag_cols:
                conn.execute("ALTER TABLE snags ADD COLUMN updated_at TEXT")
            # Align the projects table with Mario's Supabase schema.
            cols = {row[1] for row in conn.execute("PRAGMA table_info(projects)")}
            for col in ("user_id", "project_name", "project_code", "address",
                        "client_name", "contract_type"):
                if col not in cols:
                    conn.execute(f"ALTER TABLE projects ADD COLUMN {col} TEXT")

    # -- records ----------------------------------------------------------
    def create_record(self, record: dict[str, Any]) -> dict[str, Any]:
        import json

        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO projects (id, name, created_at) VALUES (?, ?, ?)",
                (record["project_id"], record["project_id"], record["created_at"]),
            )
            conn.execute(
                """INSERT INTO site_records
                   (id, user_id, project_id, title, raw_text, source, category,
                    confidence, matched_keywords, status, language, transcript,
                    translation, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    record["id"], record["user_id"], record["project_id"],
                    record.get("title"), record["raw_text"], record.get("source"),
                    record["category"], record["confidence"],
                    json.dumps(record.get("matched_keywords", [])),
                    record["status"], record.get("language"),
                    record.get("transcript"), record.get("translation"),
                    record["created_at"], record["updated_at"],
                ),
            )
        return self.get_record(record["id"])  # type: ignore[return-value]

    def get_record(self, record_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM site_records WHERE id = ?", (record_id,)
            ).fetchone()
            if row is None:
                return None
            record = self._row_to_record(row)
            record["attachments"] = self._attachments_for(conn, record_id)
            return record

    def list_records(
        self,
        project_id: Optional[str] = None,
        category: Optional[str] = None,
        status: Optional[str] = None,
        user_id: Optional[str] = None,
        date: Optional[str] = None,
        q: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        clauses: list[str] = []
        params: list[Any] = []
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        if category:
            clauses.append("category = ?")
            params.append(category)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if user_id:
            clauses.append("user_id = ?")
            params.append(user_id)
        if date:
            clauses.append("substr(created_at, 1, 10) = ?")
            params.append(date)
        if date_from:
            clauses.append("substr(created_at, 1, 10) >= ?")
            params.append(date_from)
        if date_to:
            clauses.append("substr(created_at, 1, 10) <= ?")
            params.append(date_to)
        if q:
            clauses.append(
                "(lower(raw_text) LIKE ? OR lower(coalesce(title, '')) LIKE ?)"
            )
            needle = f"%{q.lower()}%"
            params.extend([needle, needle])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) AS n FROM site_records {where}", params
            ).fetchone()["n"]
            rows = conn.execute(
                f"SELECT * FROM site_records {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            records = []
            for row in rows:
                record = self._row_to_record(row)
                record["attachments"] = self._attachments_for(conn, record["id"])
                records.append(record)
            return records, int(total)

    def update_status(self, record_id: str, status: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE site_records SET status = ?, updated_at = ? WHERE id = ?",
                (status, _now_iso(), record_id),
            )
            if cur.rowcount == 0:
                return None
        return self.get_record(record_id)

    # -- attachments --------------------------------------------------------
    def create_attachment(self, attachment: dict[str, Any]) -> dict[str, Any]:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO attachments
                   (id, record_id, filename, content_type, size_bytes, storage_path, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    attachment["id"], attachment["record_id"], attachment["filename"],
                    attachment.get("content_type"), attachment.get("size_bytes"),
                    attachment["storage_path"], attachment["created_at"],
                ),
            )
        return attachment

    def _attachments_for(self, conn: sqlite3.Connection, record_id: str) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM attachments WHERE record_id = ? ORDER BY created_at", (record_id,)
        ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> dict[str, Any]:
        import json

        record = dict(row)
        try:
            record["matched_keywords"] = json.loads(record.get("matched_keywords") or "[]")
        except (ValueError, TypeError):
            record["matched_keywords"] = []
        return record

    # -- projects / daily logs / snags --------------------------------------
    def list_projects(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM projects ORDER BY created_at DESC"
            ).fetchall()
            return [self._row_to_project(row) for row in rows]

    def create_project(self, project: dict[str, Any]) -> dict[str, Any]:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO projects
                   (id, name, user_id, project_name, project_code, address, client_name, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    project["id"], project.get("project_name"), project.get("user_id"),
                    project.get("project_name"), project.get("project_code"),
                    project.get("address"), project.get("client_name"),
                    project["created_at"],
                ),
            )
            row = conn.execute(
                "SELECT * FROM projects WHERE id = ?", (project["id"],)
            ).fetchone()
            return self._row_to_project(row)

    @staticmethod
    def _row_to_project(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        return {
            "id": data["id"],
            "user_id": data.get("user_id"),
            "project_name": data.get("project_name") or data.get("name"),
            "project_code": data.get("project_code"),
            "address": data.get("address"),
            "client_name": data.get("client_name"),
            "created_at": data.get("created_at"),
        }

    def upsert_daily_log(self, record: dict[str, Any]) -> None:
        """Keep daily_logs as the diary of record: one row per project+date,
        transcripts appended as notes arrive through the day."""
        log_date = (record.get("created_at") or _now_iso())[:10]
        summary = record.get("title") or (record.get("raw_text") or "")[:200]
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM daily_logs WHERE project_id = ? AND log_date = ?",
                (record["project_id"], log_date),
            ).fetchone()
            if existing:
                transcript = "\n".join(
                    part for part in (existing["raw_transcript"], record.get("raw_text")) if part
                )
                conn.execute(
                    "UPDATE daily_logs SET raw_transcript = ? WHERE id = ?",
                    (transcript, existing["id"]),
                )
            else:
                conn.execute(
                    """INSERT INTO daily_logs
                       (id, project_id, user_id, log_date, raw_transcript,
                        original_language, formatted_english_summary, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        _new_id(), record["project_id"], record.get("user_id"),
                        log_date, record.get("raw_text"),
                        record.get("language") or "en", summary, _now_iso(),
                    ),
                )

    def create_snag(self, snag: dict[str, Any]) -> dict[str, Any]:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO snags
                   (id, project_id, plot_or_location, trade_assigned, description,
                    severity, media_url, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    snag["id"], snag["project_id"], snag.get("plot_or_location"),
                    snag.get("trade_assigned"), snag.get("description"),
                    snag.get("severity"), snag.get("media_url"),
                    snag.get("status", "open"), snag["created_at"],
                    snag.get("updated_at") or snag["created_at"],
                ),
            )
            row = conn.execute(
                "SELECT * FROM snags WHERE id = ?", (snag["id"],)
            ).fetchone()
            return dict(row)

    def get_snag(self, snag_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM snags WHERE id = ?", (snag_id,)
            ).fetchone()
            return dict(row) if row else None

    def update_snag(self, snag_id: str, fields: dict[str, Any]) -> Optional[dict[str, Any]]:
        allowed = {"plot_or_location", "trade_assigned", "description",
                   "severity", "media_url", "status"}
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return self.get_snag(snag_id)
        assignments = ", ".join(f"{k} = ?" for k in updates)
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE snags SET {assignments}, updated_at = ? WHERE id = ?",
                [*updates.values(), _now_iso(), snag_id],
            )
            if cur.rowcount == 0:
                return None
        return self.get_snag(snag_id)

    def list_snags(
        self,
        project_id: str,
        status: Optional[str] = None,
        trade_assigned: Optional[str] = None,
        severity: Optional[str] = None,
        limit: int = 200,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        clauses = ["project_id = ?"]
        params: list[Any] = [project_id]
        if status:
            clauses.append("status = ?")
            params.append(status)
        if trade_assigned:
            clauses.append("trade_assigned = ?")
            params.append(trade_assigned)
        if severity:
            clauses.append("severity = ?")
            params.append(severity)
        where = f"WHERE {' AND '.join(clauses)}"
        with self._connect() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) AS n FROM snags {where}", params
            ).fetchone()["n"]
            rows = conn.execute(
                f"SELECT * FROM snags {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            return [dict(row) for row in rows], int(total)

    # -- variations ---------------------------------------------------------
    def create_variation(self, variation: dict[str, Any]) -> dict[str, Any]:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO variations
                   (id, project_id, title, description, delay_hours,
                    cost_impact_flag, estimated_cost, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    variation["id"], variation["project_id"], variation["title"],
                    variation.get("description"), variation.get("delay_hours"),
                    1 if variation.get("cost_impact_flag") else 0,
                    variation.get("estimated_cost"),
                    variation.get("status", "draft"), variation["created_at"],
                    variation.get("updated_at") or variation["created_at"],
                ),
            )
            row = conn.execute(
                "SELECT * FROM variations WHERE id = ?", (variation["id"],)
            ).fetchone()
            return self._row_to_variation(row)

    def get_variation(self, variation_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM variations WHERE id = ?", (variation_id,)
            ).fetchone()
            return self._row_to_variation(row) if row else None

    def update_variation(
        self, variation_id: str, fields: dict[str, Any]
    ) -> Optional[dict[str, Any]]:
        allowed = {"title", "description", "delay_hours", "cost_impact_flag",
                   "estimated_cost", "status"}
        updates = {k: v for k, v in fields.items() if k in allowed}
        if "cost_impact_flag" in updates:
            updates["cost_impact_flag"] = 1 if updates["cost_impact_flag"] else 0
        if not updates:
            return self.get_variation(variation_id)
        assignments = ", ".join(f"{k} = ?" for k in updates)
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE variations SET {assignments}, updated_at = ? WHERE id = ?",
                [*updates.values(), _now_iso(), variation_id],
            )
            if cur.rowcount == 0:
                return None
        return self.get_variation(variation_id)

    def list_variations(
        self,
        project_id: str,
        status: Optional[str] = None,
        limit: int = 200,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        clauses = ["project_id = ?"]
        params: list[Any] = [project_id]
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}"
        with self._connect() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) AS n FROM variations {where}", params
            ).fetchone()["n"]
            rows = conn.execute(
                f"SELECT * FROM variations {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            return [self._row_to_variation(row) for row in rows], int(total)

    @staticmethod
    def _row_to_variation(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["cost_impact_flag"] = bool(data.get("cost_impact_flag"))
        return data

    # -- site_logs (process-log persistence, Sprint 1) ----------------------
    def save_site_log(
        self,
        *,
        project_name: str,
        contract_type: str,
        raw_transcript: str,
        entry: dict[str, Any],
    ) -> dict[str, Any]:
        """Find/create the project by name+contract_type, insert the log."""
        contract = (contract_type or "JCT_DB").strip().upper() or "JCT_DB"
        with self._connect() as conn:
            row = conn.execute(
                """SELECT * FROM projects
                   WHERE (project_name = ? OR name = ?) AND contract_type = ?
                   ORDER BY created_at LIMIT 1""",
                (project_name, project_name, contract),
            ).fetchone()
            if row is None:
                # Adopt a same-name project created before contract_type
                # existed (POST /projects) instead of duplicating it.
                row = conn.execute(
                    """SELECT * FROM projects
                       WHERE (project_name = ? OR name = ?)
                         AND contract_type IS NULL
                       ORDER BY created_at LIMIT 1""",
                    (project_name, project_name),
                ).fetchone()
                if row is not None:
                    conn.execute(
                        "UPDATE projects SET contract_type = ? WHERE id = ?",
                        (contract, row["id"]),
                    )
            if row is None:
                project_id = _new_id()
                conn.execute(
                    """INSERT INTO projects
                       (id, name, project_name, contract_type, created_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    (project_id, project_name, project_name, contract, _now_iso()),
                )
            else:
                project_id = row["id"]
            log = build_site_log_row(project_id, raw_transcript, entry)
            conn.execute(
                """INSERT INTO site_logs
                   (id, project_id, raw_transcript, cleaned_english_entry,
                    weather_delay_hours, labour_count, is_variation_trigger,
                    contract_clause_ref, estimated_cost_impact,
                    commercial_notice_draft, status, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    log["id"], log["project_id"], log["raw_transcript"],
                    log["cleaned_english_entry"], log["weather_delay_hours"],
                    log["labour_count"], 1 if log["is_variation_trigger"] else 0,
                    log["contract_clause_ref"], log["estimated_cost_impact"],
                    log["commercial_notice_draft"], log["status"],
                    log["created_at"],
                ),
            )
            saved = conn.execute(
                "SELECT * FROM site_logs WHERE id = ?", (log["id"],)
            ).fetchone()
            data = dict(saved)
            data["is_variation_trigger"] = bool(data["is_variation_trigger"])
            return data


class ProjectNotFoundError(ValueError):
    """Raised when a Supabase project_id does not exist in public.projects."""


class SupabaseStore:
    """Supabase (Postgres) persistence via supabase-py.

    Matches Mario's live SiteShield schema (project lnbndxawnxcvgootbgbm):
    projects(id uuid, user_id uuid, project_name, project_code, address,
    client_name), daily_logs, snags, variations, profiles, plus the
    site_records/attachments tables added 2026-12-07. site_records.project_id
    is a uuid FK, so project ids must be UUIDs and the project row must
    exist before ingest.
    """

    requires_uuid_project_id = True

    def __init__(self, url: str, key: str) -> None:
        from supabase import create_client  # imported lazily

        self.client = create_client(url, key)

    def create_record(self, record: dict[str, Any]) -> dict[str, Any]:
        existing = (
            self.client.table("projects")
            .select("id")
            .eq("id", record["project_id"])
            .limit(1)
            .execute()
        )
        if not existing.data:
            raise ProjectNotFoundError(
                f"project_id {record['project_id']} not found — create the project first (POST /projects)"
            )
        self.client.table("site_records").insert(record).execute()
        return self.get_record(record["id"])  # type: ignore[return-value]

    def get_record(self, record_id: str) -> Optional[dict[str, Any]]:
        res = (
            self.client.table("site_records")
            .select("*, attachments(*)")
            .eq("id", record_id)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None

    def list_records(
        self,
        project_id: Optional[str] = None,
        category: Optional[str] = None,
        status: Optional[str] = None,
        user_id: Optional[str] = None,
        date: Optional[str] = None,
        q: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        query = self.client.table("site_records").select(
            "*, attachments(*)", count="exact"
        )
        if project_id:
            query = query.eq("project_id", project_id)
        if category:
            query = query.eq("category", category)
        if status:
            query = query.eq("status", status)
        if user_id:
            query = query.eq("user_id", user_id)
        if date:
            query = query.gte("created_at", f"{date}T00:00:00Z").lt(
                "created_at", f"{date}T23:59:59.999Z"
            )
        if date_from:
            query = query.gte("created_at", f"{date_from}T00:00:00Z")
        if date_to:
            query = query.lt("created_at", f"{date_to}T23:59:59.999Z")
        if q:
            safe = q.replace("%", "").replace(",", " ")
            query = query.or_(f"raw_text.ilike.%{safe}%,title.ilike.%{safe}%")
        res = (
            query.order("created_at", desc=True)
            .range(offset, offset + limit - 1)
            .execute()
        )
        return list(res.data or []), int(res.count or 0)

    def update_status(self, record_id: str, status: str) -> Optional[dict[str, Any]]:
        res = (
            self.client.table("site_records")
            .update({"status": status, "updated_at": _now_iso()})
            .eq("id", record_id)
            .execute()
        )
        if not res.data:
            return None
        return self.get_record(record_id)

    def create_attachment(self, attachment: dict[str, Any]) -> dict[str, Any]:
        self.client.table("attachments").insert(attachment).execute()
        return attachment

    # -- projects / daily logs / snags --------------------------------------
    def list_projects(self) -> list[dict[str, Any]]:
        res = (
            self.client.table("projects")
            .select("*")
            .order("created_at", desc=True)
            .execute()
        )
        return list(res.data or [])

    def create_project(self, project: dict[str, Any]) -> dict[str, Any]:
        row = {
            "id": project["id"],
            "user_id": project.get("user_id"),
            "project_name": project.get("project_name"),
            "project_code": project.get("project_code"),
            "address": project.get("address"),
            "client_name": project.get("client_name"),
        }
        res = self.client.table("projects").insert(row).execute()
        return res.data[0] if res.data else row

    def upsert_daily_log(self, record: dict[str, Any]) -> None:
        """daily_logs stays the diary of record: one row per project+date,
        transcripts appended as notes arrive through the day."""
        log_date = (record.get("created_at") or _now_iso())[:10]
        existing = (
            self.client.table("daily_logs")
            .select("*")
            .eq("project_id", record["project_id"])
            .eq("log_date", log_date)
            .limit(1)
            .execute()
        )
        if existing.data:
            row = existing.data[0]
            transcript = "\n".join(
                part for part in (row.get("raw_transcript"), record.get("raw_text")) if part
            )
            self.client.table("daily_logs").update(
                {"raw_transcript": transcript}
            ).eq("id", row["id"]).execute()
            return
        user_id = record.get("user_id")
        try:
            uuid.UUID(str(user_id))
        except (ValueError, TypeError, AttributeError):
            user_id = None  # daily_logs.user_id is uuid; free-text ids can't go in
        self.client.table("daily_logs").insert(
            {
                "project_id": record["project_id"],
                "user_id": user_id,
                "log_date": log_date,
                "raw_transcript": record.get("raw_text"),
                "original_language": record.get("language") or "en",
                "formatted_english_summary": record.get("title")
                or (record.get("raw_text") or "")[:200],
            }
        ).execute()

    def create_snag(self, snag: dict[str, Any]) -> dict[str, Any]:
        row = _snag_to_db({
            "id": snag["id"],
            "project_id": snag["project_id"],
            "plot_or_location": snag.get("plot_or_location"),
            "trade_assigned": snag.get("trade_assigned"),
            "description": snag.get("description"),
            "severity": snag.get("severity"),
            "media_url": snag.get("media_url"),
            "status": snag.get("status", "open"),
        })
        res = self.client.table("snags").insert(row).execute()
        return _snag_from_db(res.data[0]) if res.data else snag

    def list_snags(
        self,
        project_id: str,
        status: Optional[str] = None,
        trade_assigned: Optional[str] = None,
        severity: Optional[str] = None,
        limit: int = 200,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        query = (
            self.client.table("snags").select("*", count="exact")
            .eq("project_id", project_id)
        )
        if status:
            query = query.eq("status", SNAG_STATUS_TO_DB.get(status, status))
        if trade_assigned:
            query = query.eq("trade_assigned", trade_assigned)
        if severity:
            query = query.eq("severity", SNAG_SEVERITY_TO_DB.get(severity, severity))
        res = (
            query.order("created_at", desc=True)
            .range(offset, offset + limit - 1)
            .execute()
        )
        return [_snag_from_db(r) for r in (res.data or [])], int(res.count or 0)

    def get_snag(self, snag_id: str) -> Optional[dict[str, Any]]:
        res = (
            self.client.table("snags").select("*").eq("id", snag_id).limit(1).execute()
        )
        return _snag_from_db(res.data[0]) if res.data else None

    def update_snag(self, snag_id: str, fields: dict[str, Any]) -> Optional[dict[str, Any]]:
        allowed = {"plot_or_location", "trade_assigned", "description",
                   "severity", "media_url", "status"}
        updates = _snag_to_db({k: v for k, v in fields.items() if k in allowed})
        if not updates:
            return self.get_snag(snag_id)
        res = (
            self.client.table("snags").update(updates).eq("id", snag_id).execute()
        )
        if not res.data:
            return None
        return self.get_snag(snag_id)

    # -- variations (table pre-exists in Mario's schema) ---------------------
    def create_variation(self, variation: dict[str, Any]) -> dict[str, Any]:
        row = _variation_to_db({
            "id": variation["id"],
            "project_id": variation["project_id"],
            "title": variation["title"],
            "description": variation.get("description"),
            "delay_hours": variation.get("delay_hours"),
            "cost_impact_flag": bool(variation.get("cost_impact_flag")),
            "estimated_cost": variation.get("estimated_cost"),
            "status": variation.get("status", "draft"),
        })
        res = self.client.table("variations").insert(row).execute()
        return _variation_from_db(res.data[0]) if res.data else variation

    def get_variation(self, variation_id: str) -> Optional[dict[str, Any]]:
        res = (
            self.client.table("variations").select("*")
            .eq("id", variation_id).limit(1).execute()
        )
        return _variation_from_db(res.data[0]) if res.data else None

    def update_variation(
        self, variation_id: str, fields: dict[str, Any]
    ) -> Optional[dict[str, Any]]:
        allowed = {"title", "description", "delay_hours", "cost_impact_flag",
                   "estimated_cost", "status"}
        updates = _variation_to_db({k: v for k, v in fields.items() if k in allowed})
        if not updates:
            return self.get_variation(variation_id)
        res = (
            self.client.table("variations").update(updates)
            .eq("id", variation_id).execute()
        )
        if not res.data:
            return None
        return self.get_variation(variation_id)

    def list_variations(
        self,
        project_id: str,
        status: Optional[str] = None,
        limit: int = 200,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        query = (
            self.client.table("variations").select("*", count="exact")
            .eq("project_id", project_id)
        )
        if status:
            query = query.eq("status", VARIATION_STATUS_TO_DB.get(status, status))
        res = (
            query.order("created_at", desc=True)
            .range(offset, offset + limit - 1)
            .execute()
        )
        return [_variation_from_db(r) for r in (res.data or [])], int(res.count or 0)

    # -- site_logs (process-log persistence, Sprint 1) ----------------------
    def _find_or_create_project(self, project_name: str, contract: str) -> str:
        """Project id for name+contract_type, creating the project if absent.

        Migration 003 (projects.contract_type + site_logs) may not be
        applied yet: if PostgREST reports the column missing, fall back
        to name-only lookup/create. Any other error propagates so the
        endpoint can degrade to saved=false with the real reason.
        """
        try:
            res = (
                self.client.table("projects")
                .select("id, contract_type")
                .eq("project_name", project_name)
                .eq("contract_type", contract)
                .limit(1)
                .execute()
            )
        except Exception as exc:
            if "contract_type" not in str(exc):
                raise
            res = (
                self.client.table("projects")
                .select("id")
                .eq("project_name", project_name)
                .limit(1)
                .execute()
            )
            if res.data:
                return res.data[0]["id"]
            row = {"id": _new_id(), "project_name": project_name}
            created = self.client.table("projects").insert(row).execute()
            return created.data[0]["id"] if created.data else row["id"]
        if res.data:
            return res.data[0]["id"]
        # Same-name project with no contract_type yet (created via
        # POST /projects): adopt it rather than duplicating the project.
        res = (
            self.client.table("projects")
            .select("id, contract_type")
            .eq("project_name", project_name)
            .limit(1)
            .execute()
        )
        if res.data and not res.data[0].get("contract_type"):
            project_id = res.data[0]["id"]
            self.client.table("projects").update(
                {"contract_type": contract}
            ).eq("id", project_id).execute()
            return project_id
        row = {
            "id": _new_id(),
            "project_name": project_name,
            "contract_type": contract,
        }
        created = self.client.table("projects").insert(row).execute()
        return created.data[0]["id"] if created.data else row["id"]

    def save_site_log(
        self,
        *,
        project_name: str,
        contract_type: str,
        raw_transcript: str,
        entry: dict[str, Any],
    ) -> dict[str, Any]:
        """Insert the processed entry into site_logs (migration 003).

        Raises on any failure (missing table pre-migration, bad keys,
        projects.user_id NOT NULL, ...) — the endpoint catches and
        reports saved=false/save_error without failing the AI reply.
        """
        contract = (contract_type or "JCT_DB").strip().upper() or "JCT_DB"
        project_id = self._find_or_create_project(project_name, contract)
        log = build_site_log_row(project_id, raw_transcript, entry)
        res = self.client.table("site_logs").insert(log).execute()
        return res.data[0] if res.data else log

    # -- rams_leads / partner_api_keys (Sprint 3, migration 004) ----------
    def save_rams_lead(self, lead: dict[str, Any]) -> dict[str, Any]:
        """Insert one public-audit lead. Raises if migration 004 is not
        applied yet — the endpoint catches and reports lead_saved=false."""
        res = self.client.table("rams_leads").insert(lead).execute()
        return res.data[0] if res.data else lead

    def get_partner_api_key(self, key_hash: str) -> Optional[dict[str, Any]]:
        """Partner-key row for a SHA-256 hash, or None. Raises if
        migration 004 is not applied yet (caller rejects with 401)."""
        res = (
            self.client.table("partner_api_keys")
            .select("*")
            .eq("key_hash", key_hash)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None

    def update_partner_api_key_usage(
        self, key_id: Any, requests_today: int, last_reset: str
    ) -> None:
        """Persist the daily counter after a partner-key request.
        Read-modify-write (not atomic): a burst of parallel requests
        can under-count slightly — acceptable at partner volumes."""
        self.client.table("partner_api_keys").update(
            {"requests_today": requests_today, "last_reset": last_reset}
        ).eq("id", key_id).execute()


def build_store(db_path: Optional[str] = None) -> Any:
    """Supabase when configured, SQLite otherwise."""
    supabase_url = os.environ.get("SUPABASE_URL")
    supabase_key = os.environ.get("SUPABASE_KEY") or os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if supabase_url and supabase_key:
        logger.info("Using Supabase persistence (%s)", supabase_url)
        return SupabaseStore(supabase_url, supabase_key)
    path = db_path or os.environ.get("SITESHIELD_DB_PATH") or DEFAULT_DB_PATH
    logger.info("Using SQLite persistence at %s", path)
    return SQLiteStore(path)


# --------------------------------------------------------------------------
# File storage abstraction (local disk now, Supabase Storage when configured)
# --------------------------------------------------------------------------

class LocalFileStorage:
    def __init__(self, upload_dir: str) -> None:
        self.upload_dir = Path(upload_dir)
        self.upload_dir.mkdir(parents=True, exist_ok=True)

    async def save(self, upload: UploadFile, record_id: str) -> dict[str, Any]:
        safe_name = Path(upload.filename or "upload.bin").name
        stored_name = f"{record_id}_{_new_id()[:8]}_{safe_name}"
        destination = self.upload_dir / stored_name
        content = await upload.read()
        check_upload(content, upload.content_type)
        destination.write_bytes(content)
        return {
            "id": _new_id(),
            "record_id": record_id,
            "filename": safe_name,
            "content_type": upload.content_type,
            "size_bytes": len(content),
            "storage_path": str(destination),
            "created_at": _now_iso(),
        }


class SupabaseFileStorage:
    """Uploads to a Supabase Storage bucket (default: site-attachments)."""

    def __init__(self, url: str, key: str, bucket: str) -> None:
        from supabase import create_client

        self.client = create_client(url, key)
        self.bucket = bucket

    async def save(self, upload: UploadFile, record_id: str) -> dict[str, Any]:
        safe_name = Path(upload.filename or "upload.bin").name
        stored_name = f"{record_id}/{_new_id()[:8]}_{safe_name}"
        content = await upload.read()
        check_upload(content, upload.content_type)
        self.client.storage.from_(self.bucket).upload(
            stored_name, content, {"content-type": upload.content_type or "application/octet-stream"}
        )
        return {
            "id": _new_id(),
            "record_id": record_id,
            "filename": safe_name,
            "content_type": upload.content_type,
            "size_bytes": len(content),
            "storage_path": f"supabase://{self.bucket}/{stored_name}",
            "created_at": _now_iso(),
        }


def build_file_storage(upload_dir: Optional[str] = None) -> Any:
    supabase_url = os.environ.get("SUPABASE_URL")
    supabase_key = os.environ.get("SUPABASE_KEY") or os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if supabase_url and supabase_key:
        bucket = os.environ.get("SUPABASE_STORAGE_BUCKET", "site-attachments")
        return SupabaseFileStorage(supabase_url, supabase_key, bucket)
    return LocalFileStorage(upload_dir or os.environ.get("UPLOAD_DIR") or DEFAULT_UPLOAD_DIR)


# --------------------------------------------------------------------------
# Voice-note pipeline (stub, wired for Whisper / Deepgram)
# --------------------------------------------------------------------------

async def transcribe_audio(
    content: bytes, filename: str, language: Optional[str]
) -> dict[str, Any]:
    """Transcribe audio. Real providers activate when their env key is set.

    Returns dict with transcript, translation, language, provider, stub flag.
    Translation to English is performed by the same provider call where
    supported (Whisper translate endpoint); otherwise the transcript is
    returned as the translation with translation_stub=True.
    """
    openai_key = os.environ.get("OPENAI_API_KEY")
    deepgram_key = os.environ.get("DEEPGRAM_API_KEY")

    if openai_key:
        import httpx

        headers = {"Authorization": f"Bearer {openai_key}"}
        async with httpx.AsyncClient(timeout=120) as client:
            transcribe_res = await client.post(
                "https://api.openai.com/v1/audio/transcriptions",
                headers=headers,
                files={"file": (filename, content)},
                data={"model": "whisper-1", **({"language": language} if language else {})},
            )
            transcribe_res.raise_for_status()
            transcript = transcribe_res.json().get("text", "")
            translation = transcript
            if language and language.lower() not in ("en", "english"):
                translate_res = await client.post(
                    "https://api.openai.com/v1/audio/translations",
                    headers=headers,
                    files={"file": (filename, content)},
                    data={"model": "whisper-1"},
                )
                translate_res.raise_for_status()
                translation = translate_res.json().get("text", transcript)
        return {
            "transcript": transcript,
            "translation": translation,
            "language": language or "auto",
            "provider": "openai-whisper",
            "stub": False,
        }

    if deepgram_key:
        import httpx

        params = {"model": "nova-2", "smart_format": "true"}
        if language:
            params["language"] = language
        async with httpx.AsyncClient(timeout=120) as client:
            res = await client.post(
                "https://api.deepgram.com/v1/listen",
                params=params,
                headers={
                    "Authorization": f"Token {deepgram_key}",
                    "Content-Type": "application/octet-stream",
                },
                content=content,
            )
            res.raise_for_status()
            alt = (
                res.json()
                .get("results", {})
                .get("channels", [{}])[0]
                .get("alternatives", [{}])[0]
            )
            transcript = alt.get("transcript", "")
        return {
            "transcript": transcript,
            "translation": transcript,
            "language": language or "auto",
            "provider": "deepgram",
            "stub": False,
            "translation_stub": bool(language and language.lower() not in ("en", "english")),
        }

    # No provider configured: clearly-marked stub so the pipeline shape is
    # testable end-to-end before Mario supplies a speech-to-text key.
    return {
        "transcript": "[STUB TRANSCRIPT — set OPENAI_API_KEY or DEEPGRAM_API_KEY for real transcription]",
        "translation": "[STUB TRANSLATION — set OPENAI_API_KEY or DEEPGRAM_API_KEY for real translation]",
        "language": language or "auto",
        "provider": "stub",
        "stub": True,
    }


# --------------------------------------------------------------------------
# API models
# --------------------------------------------------------------------------

class StatusUpdate(BaseModel):
    status: str = Field(..., description="One of: new, reviewed, actioned, closed")


class ProjectCreate(BaseModel):
    project_name: str = Field(..., min_length=1, max_length=200)
    project_code: Optional[str] = Field(default=None, max_length=50)
    address: Optional[str] = Field(default=None, max_length=300)
    client_name: Optional[str] = Field(default=None, max_length=200)
    user_id: Optional[str] = Field(
        default=None, description="Owner user id (UUID when using Supabase)"
    )


class SnagCreate(BaseModel):
    project_id: str
    description: str = Field(..., min_length=1, max_length=MAX_RAW_TEXT_CHARS)
    plot_or_location: Optional[str] = Field(default=None, max_length=200)
    trade_assigned: Optional[str] = Field(default=None, max_length=100)
    severity: Optional[str] = Field(
        default=None, description="One of: critical, high, medium, low, cosmetic"
    )
    media_url: Optional[str] = None
    status: str = Field(
        default="open",
        description="One of: open, in_progress, ready_for_inspection, closed, rejected",
    )


class SnagUpdate(BaseModel):
    """Partial snag update — workflow moves, reassignment, photo attach."""

    status: Optional[str] = Field(
        default=None,
        description="One of: open, in_progress, ready_for_inspection, closed, rejected",
    )
    plot_or_location: Optional[str] = Field(default=None, max_length=200)
    trade_assigned: Optional[str] = Field(default=None, max_length=100)
    description: Optional[str] = Field(default=None, min_length=1, max_length=MAX_RAW_TEXT_CHARS)
    severity: Optional[str] = Field(
        default=None, description="One of: critical, high, medium, low, cosmetic"
    )
    media_url: Optional[str] = None


class VariationCreate(BaseModel):
    """A variation / daywork record — the commercial evidence trail."""

    project_id: str
    title: str = Field(..., min_length=1, max_length=200)
    description: Optional[str] = Field(default=None, max_length=MAX_RAW_TEXT_CHARS)
    delay_hours: Optional[float] = Field(default=None, ge=0, le=100_000)
    cost_impact_flag: bool = False
    estimated_cost: Optional[float] = Field(default=None, ge=0, le=100_000_000)
    status: str = Field(
        default="draft", description="One of: draft, submitted, agreed, rejected"
    )


class VariationUpdate(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=200)
    description: Optional[str] = Field(default=None, max_length=MAX_RAW_TEXT_CHARS)
    delay_hours: Optional[float] = Field(default=None, ge=0, le=100_000)
    cost_impact_flag: Optional[bool] = None
    estimated_cost: Optional[float] = Field(default=None, ge=0, le=100_000_000)
    status: Optional[str] = Field(
        default=None, description="One of: draft, submitted, agreed, rejected"
    )


def severity_from_confidence(confidence: float) -> str:
    """Map classifier confidence to a snag severity."""
    if confidence >= 0.8:
        return "high"
    if confidence >= 0.5:
        return "medium"
    return "low"




class StructureDiaryRequest(BaseModel):
    """POST /ai/structure-diary body: raw transcript + optional language."""

    transcript: str = Field(min_length=1, max_length=20000)
    language: Optional[str] = Field(default=None, max_length=16)


class VoiceLogRequest(BaseModel):
    """POST /api/v1/process-log body (Mario reference, 2026-12-13)."""

    project_name: str = Field(min_length=1, max_length=200)
    contract_type: str = Field(default="JCT_DB", max_length=32)
    raw_transcript: str = Field(min_length=1, max_length=20000)


class RamsAuditRequest(BaseModel):
    """POST /api/v1/audit-rams body (Mario reference, 2026-12-13)."""

    project_name: str = Field(min_length=1, max_length=200)
    contractor_name: str = Field(min_length=1, max_length=200)
    activity_title: str = Field(min_length=1, max_length=200)
    rams_text: str = Field(min_length=1, max_length=50000)


class PublicRamsAuditRequest(RamsAuditRequest):
    """POST /api/v1/public/audit-rams body: RamsAuditRequest + lead
    capture. No API key; email is format-validated (422 when bad) so
    the lead is follow-up-able, company is optional."""

    email: str = Field(min_length=3, max_length=320)
    company: Optional[str] = Field(default=None, max_length=200)

    @field_validator("email")
    @classmethod
    def _validate_email(cls, value: str) -> str:
        value = value.strip()
        if not EMAIL_RE.match(value):
            raise ValueError("email must be a valid email address")
        return value



class PhotoImage(BaseModel):
    mime_type: str = Field(pattern=r"^image/(jpeg|png|webp)$")
    data_base64: str = Field(min_length=100, max_length=6_000_000)

class PhotoDiaryRequest(BaseModel):
    """POST /api/v1/photo-diary body (Mario, 2026-12-15)."""
    project_name: str = Field(min_length=1, max_length=200)
    contract_type: str = Field(default="JCT_DB", max_length=32)
    date: str = Field(min_length=8, max_length=32)
    notes: Optional[str] = Field(default=None, max_length=2000)
    today_photos: list[PhotoImage] = Field(min_length=1, max_length=8)
    previous_photos: list[PhotoImage] = Field(default_factory=list, max_length=8)

class PhotoScheduleRequest(BaseModel):
    """POST /api/v1/photo-schedule body (Mario, 2026-12-19): a batch of
    photos as base64 data-URL strings; the AI splits them by room and
    states the works required per photo."""
    project_name: Optional[str] = Field(default=None, max_length=200)
    photos: list[str] = Field(min_length=1, max_length=20,
                              description="Base64 data URLs: "
                                          "data:image/(jpeg|png|webp);base64,...")

# --------------------------------------------------------------------------
# App factory
# --------------------------------------------------------------------------

def create_app(
    db_path: Optional[str] = None,
    upload_dir: Optional[str] = None,
    api_key: Optional[str] = None,
    store: Any = None,
    ai_router: Any = None,
) -> FastAPI:
    app = FastAPI(
        title="SiteShield API",
        description="Automated construction site diary: ingest, classify, diary rollups.",
        version="1.1.0",
    )
    cors_origins = [
        o.strip()
        for o in os.environ.get("SITESHIELD_CORS_ORIGINS", "*").split(",")
        if o.strip()
    ] or ["*"]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next: Any) -> Any:
        """Echo/generate an X-Request-ID so support can trace a failed sync."""
        request_id = request.headers.get("x-request-id") or _new_id()
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response

    if store is None:
        store = build_store(db_path)
    file_storage = build_file_storage(upload_dir)
    expected_key = api_key if api_key is not None else os.environ.get("SITESHIELD_API_KEY")
    if not expected_key:
        logger.warning(
            "SITESHIELD_API_KEY not set — API running in DEV MODE with no auth. "
            "Set the env var before deploying publicly."
        )

    def require_api_key(x_api_key: Optional[str] = Header(default=None)) -> None:
        if expected_key and x_api_key != expected_key:
            raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key header")

    def require_api_or_partner_key(
        x_api_key: Optional[str] = Header(default=None),
        x_siteshield_key: Optional[str] = Header(
            default=None, alias="X-SiteShield-Key"
        ),
    ) -> None:
        """Auth for /api/v1/process-log + /api/v1/audit-rams (Sprint 3).

        Either the existing X-API-Key (unchanged; also open in dev mode
        when SITESHIELD_API_KEY is unset and no partner key is sent) or
        a partner key in X-SiteShield-Key, validated by SHA-256 hash
        against partner_api_keys (migration 004): must exist, be
        active, and be under its daily rate limit (counter resets on a
        new UTC date, increments per accepted request). When Supabase
        is not configured or the table is missing the partner key is
        rejected 401 and the X-API-Key path is unaffected. A partner
        key over its daily limit gets 429, not 401.
        """
        if expected_key and x_api_key == expected_key:
            return  # first-party key: never consumes partner quota
        if not x_siteshield_key:
            require_api_key(x_api_key)  # raises 401, or passes in dev mode
            return
        get_partner_key = getattr(store, "get_partner_api_key", None)
        update_usage = getattr(store, "update_partner_api_key_usage", None)
        if get_partner_key is None or update_usage is None:
            raise HTTPException(
                status_code=401, detail="Invalid or missing X-SiteShield-Key header"
            )
        try:
            row = get_partner_key(hash_partner_key(x_siteshield_key))
        except Exception as exc:  # table missing / Supabase unreachable
            logger.warning("partner key lookup failed: %s", exc)
            raise HTTPException(
                status_code=401, detail="Invalid or missing X-SiteShield-Key header"
            )
        if not row or not row.get("active", True):
            raise HTTPException(
                status_code=401, detail="Invalid or missing X-SiteShield-Key header"
            )
        today = datetime.now(timezone.utc).date().isoformat()
        last_reset = str(row.get("last_reset") or "")[:10]
        requests_today = (
            int(row.get("requests_today") or 0) if last_reset == today else 0
        )
        rate_limit = row.get("rate_limit_per_day")
        rate_limit = 100 if rate_limit is None else int(rate_limit)
        if requests_today >= rate_limit:
            raise HTTPException(
                status_code=429,
                detail="Partner API key daily rate limit exceeded",
            )
        try:
            update_usage(row.get("id"), requests_today + 1, today)
        except Exception as exc:  # fail closed: uncounted use is not allowed
            logger.warning("partner key usage update failed: %s", exc)
            raise HTTPException(
                status_code=401, detail="Invalid or missing X-SiteShield-Key header"
            )

    # -- helpers -----------------------------------------------------------
    def validate_project_id(project_id: str) -> None:
        """Supabase projects.id is a uuid; reject anything else with a clear 422."""
        if getattr(store, "requires_uuid_project_id", False):
            try:
                uuid.UUID(str(project_id))
            except (ValueError, TypeError, AttributeError):
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "project_id must be a UUID when using Supabase persistence "
                        "(create the project first via POST /projects)"
                    ),
                )

    def validate_user_uuid(user_id: Optional[str]) -> None:
        if user_id is None:
            return
        try:
            uuid.UUID(str(user_id))
        except (ValueError, TypeError, AttributeError):
            raise HTTPException(
                status_code=422, detail="user_id must be a UUID when using Supabase persistence"
            )

    def make_record(
        user_id: str,
        project_id: str,
        raw_text: str,
        title: Optional[str],
        source: Optional[str],
        language: Optional[str] = None,
        transcript: Optional[str] = None,
        translation: Optional[str] = None,
    ) -> dict[str, Any]:
        result = classify(raw_text)
        now = _now_iso()
        record = {
            "id": _new_id(),
            "user_id": user_id,
            "project_id": project_id,
            "title": title,
            "raw_text": raw_text,
            "source": source,
            "category": result["category"],
            "confidence": result["confidence"],
            "matched_keywords": result["matched_keywords"],
            "status": "new",
            "language": language,
            "transcript": transcript,
            "translation": translation,
            "created_at": now,
            "updated_at": now,
        }
        try:
            stored = store.create_record(record)
        except ProjectNotFoundError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        # daily_logs is the diary of record — keep it in step, best-effort.
        try:
            store.upsert_daily_log(record)
        except Exception:  # never fail an ingest over the diary mirror
            logger.exception("daily_logs upsert failed for record %s", record["id"])
        stored["scores"] = result["scores"]
        return stored

    def maybe_create_snag(record: dict[str, Any], create_snag: bool) -> dict[str, Any]:
        if create_snag and record.get("category") == "defect":
            snag = store.create_snag(
                {
                    "id": _new_id(),
                    "project_id": record["project_id"],
                    "plot_or_location": record.get("title"),
                    "trade_assigned": None,
                    "description": record["raw_text"],
                    "severity": severity_from_confidence(record.get("confidence", 0.0)),
                    "media_url": None,
                    "status": "open",
                    "created_at": _now_iso(),
                }
            )
            record["snag"] = snag
        return record

    async def attach_file(record: dict[str, Any], file: Optional[UploadFile]) -> dict[str, Any]:
        if file is not None and file.filename:
            try:
                attachment = await file_storage.save(file, record["id"])
            except UploadTooLargeError as exc:
                raise HTTPException(status_code=413, detail=str(exc))
            except UnsupportedUploadTypeError as exc:
                raise HTTPException(status_code=415, detail=str(exc))
            store.create_attachment(attachment)
            refreshed = store.get_record(record["id"])
            if refreshed is not None:
                refreshed["scores"] = record.get("scores", {})
                return refreshed
        return record

    def validate_note_text(raw_text: str, title: Optional[str], source: Optional[str]) -> None:
        if not raw_text.strip():
            raise HTTPException(status_code=422, detail="raw_text must not be empty")
        if len(raw_text) > MAX_RAW_TEXT_CHARS:
            raise HTTPException(
                status_code=422,
                detail=f"raw_text exceeds {MAX_RAW_TEXT_CHARS} characters",
            )
        if title is not None and len(title) > MAX_TITLE_CHARS:
            raise HTTPException(
                status_code=422, detail=f"title exceeds {MAX_TITLE_CHARS} characters"
            )
        if source is not None and len(source) > MAX_SOURCE_CHARS:
            raise HTTPException(
                status_code=422, detail=f"source exceeds {MAX_SOURCE_CHARS} characters"
            )

    def validate_snag_fields(status: Optional[str], severity: Optional[str]) -> None:
        if status is not None and status not in SNAG_STATUSES:
            raise HTTPException(status_code=422, detail=f"status must be one of {SNAG_STATUSES}")
        if severity is not None and severity not in SNAG_SEVERITIES:
            raise HTTPException(
                status_code=422, detail=f"severity must be one of {SNAG_SEVERITIES}"
            )

    # -- endpoints ---------------------------------------------------------
    @app.get("/", tags=["health"])
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "siteshield",
            "version": "1.1.0",
            "auth": "enabled" if expected_key else "dev-mode (no API key set)",
            "persistence": "supabase" if isinstance(store, SupabaseStore) else "sqlite",
            "features": [
                "ingest", "voice", "snags", "snag-photos", "variations",
                "diary-export", "project-summary", "search",
            ],
        }

    @app.get("/health", tags=["health"])
    def health_ping() -> dict[str, str]:
        # Lightweight keep-alive target: no auth, no DB, no schema parsing.
        return {"status": "ok"}

    @app.post("/ingest", tags=["ingest"], dependencies=[Depends(require_api_key)])
    async def ingest(
        user_id: str = Form(...),
        project_id: str = Form(...),
        raw_text: str = Form(...),
        title: Optional[str] = Form(default=None),
        source: Optional[str] = Form(default=None),
        file: Optional[UploadFile] = File(default=None),
        create_snag: bool = Query(
            default=False,
            description="When true and the note classifies as a defect, also open a snag",
        ),
    ) -> dict[str, Any]:
        """Ingest a site note as multipart/form-data and auto-classify it."""
        validate_project_id(project_id)
        validate_note_text(raw_text, title, source)
        record = make_record(user_id, project_id, raw_text.strip(), title, source)
        record = await attach_file(record, file)
        return maybe_create_snag(record, create_snag)

    @app.post("/ingest/voice", tags=["ingest"], dependencies=[Depends(require_api_key)])
    async def ingest_voice(
        user_id: str = Form(...),
        project_id: str = Form(...),
        language: Optional[str] = Form(default=None),
        title: Optional[str] = Form(default=None),
        source: Optional[str] = Form(default="voice-note"),
        file: UploadFile = File(...),
        create_snag: bool = Query(
            default=False,
            description="When true and the note classifies as a defect, also open a snag",
        ),
    ) -> dict[str, Any]:
        """Ingest a voice note: transcribe, translate, classify, store.

        With OPENAI_API_KEY or DEEPGRAM_API_KEY set this performs real
        transcription (and English translation via Whisper). Without a key
        it returns a clearly-marked stub transcript so the client flow can
        be tested end-to-end.
        """
        validate_project_id(project_id)
        content = await file.read()
        if not content:
            raise HTTPException(status_code=422, detail="audio file is empty")
        if len(content) > max_upload_bytes():
            raise HTTPException(
                status_code=413,
                detail=f"audio exceeds the {max_upload_bytes() // (1024 * 1024)} MB upload limit",
            )
        result = await transcribe_audio(content, file.filename or "voice-note.m4a", language)
        text_for_record = result["translation"] or result["transcript"]
        record = make_record(
            user_id,
            project_id,
            text_for_record,
            title,
            source,
            language=result.get("language"),
            transcript=result.get("transcript"),
            translation=result.get("translation"),
        )
        # Persist the audio itself as an attachment.
        from io import BytesIO

        class _ReplayUpload(UploadFile):  # minimal shim reusing save()
            pass

        replay = UploadFile(filename=file.filename, file=BytesIO(content))
        record = await attach_file(record, replay)
        record["voice"] = {
            "provider": result.get("provider"),
            "stub": result.get("stub", False),
            "language": result.get("language"),
        }
        return maybe_create_snag(record, create_snag)

    @app.get("/ingest", tags=["ingest"], dependencies=[Depends(require_api_key)])
    def list_ingest(
        project_id: Optional[str] = Query(default=None),
        category: Optional[str] = Query(default=None),
        status: Optional[str] = Query(default=None),
        user_id: Optional[str] = Query(default=None),
        q: Optional[str] = Query(
            default=None, max_length=200,
            description="Free-text search over note text and titles",
        ),
        limit: int = Query(default=50, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        if category and category not in CATEGORIES:
            raise HTTPException(status_code=422, detail=f"category must be one of {CATEGORIES}")
        if status and status not in STATUSES:
            raise HTTPException(status_code=422, detail=f"status must be one of {STATUSES}")
        records, total = store.list_records(
            project_id=project_id, category=category, status=status,
            user_id=user_id, q=q, limit=limit, offset=offset,
        )
        next_offset = offset + len(records)
        return {
            "items": records,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": next_offset < total,
            "next_offset": next_offset if next_offset < total else None,
        }

    @app.get("/ingest/{record_id}", tags=["ingest"], dependencies=[Depends(require_api_key)])
    def get_ingest(record_id: str) -> dict[str, Any]:
        record = store.get_record(record_id)
        if record is None:
            raise HTTPException(status_code=404, detail="record not found")
        return record

    @app.patch("/ingest/{record_id}", tags=["ingest"], dependencies=[Depends(require_api_key)])
    def update_ingest(record_id: str, body: StatusUpdate) -> dict[str, Any]:
        if body.status not in STATUSES:
            raise HTTPException(status_code=422, detail=f"status must be one of {STATUSES}")
        record = store.update_status(record_id, body.status)
        if record is None:
            raise HTTPException(status_code=404, detail="record not found")
        return record

    @app.get(
        "/projects/{project_id}/diary",
        tags=["diary"],
        dependencies=[Depends(require_api_key)],
    )
    def diary_rollup(
        project_id: str,
        date: Optional[str] = Query(
            default=None, description="YYYY-MM-DD; defaults to today (UTC)"
        ),
    ) -> dict[str, Any]:
        """Daily site-diary rollup: the day's entries grouped by category."""
        validate_project_id(project_id)
        day = date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        try:
            datetime.strptime(day, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(status_code=422, detail="date must be YYYY-MM-DD")
        records, total = store.list_records(
            project_id=project_id, date=day, limit=500, offset=0
        )
        by_category: dict[str, list[dict[str, Any]]] = {c: [] for c in CATEGORIES}
        for record in records:
            by_category.setdefault(record["category"], []).append(record)
        counts = Counter(r["category"] for r in records)
        status_counts = Counter(r["status"] for r in records)
        return {
            "project_id": project_id,
            "date": day,
            "total_entries": total,
            "counts_by_category": {c: counts.get(c, 0) for c in CATEGORIES},
            "counts_by_status": {s: status_counts.get(s, 0) for s in STATUSES},
            "entries_by_category": by_category,
        }

    # -- projects & snags ----------------------------------------------------
    @app.get("/projects", tags=["projects"], dependencies=[Depends(require_api_key)])
    def list_projects() -> dict[str, Any]:
        projects = store.list_projects()
        return {"items": projects, "total": len(projects)}

    @app.post(
        "/projects",
        tags=["projects"],
        status_code=201,
        dependencies=[Depends(require_api_key)],
    )
    def create_project(body: ProjectCreate) -> dict[str, Any]:
        if getattr(store, "requires_uuid_project_id", False):
            if not body.user_id:
                raise HTTPException(
                    status_code=422,
                    detail="user_id (UUID) is required when using Supabase persistence",
                )
            validate_user_uuid(body.user_id)
        project = {
            "id": _new_id(),
            "user_id": body.user_id or _new_id(),
            "project_name": body.project_name,
            "project_code": body.project_code,
            "address": body.address,
            "client_name": body.client_name,
            "created_at": _now_iso(),
        }
        return store.create_project(project)

    @app.get(
        "/projects/{project_id}/snags",
        tags=["snags"],
        dependencies=[Depends(require_api_key)],
    )
    def list_project_snags(
        project_id: str,
        status: Optional[str] = Query(default=None),
        trade_assigned: Optional[str] = Query(default=None),
        severity: Optional[str] = Query(default=None),
        limit: int = Query(default=200, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        validate_project_id(project_id)
        validate_snag_fields(status, severity)
        snags, total = store.list_snags(
            project_id, status=status, trade_assigned=trade_assigned,
            severity=severity, limit=limit, offset=offset,
        )
        next_offset = offset + len(snags)
        return {
            "items": snags, "total": total, "limit": limit, "offset": offset,
            "has_more": next_offset < total,
            "next_offset": next_offset if next_offset < total else None,
        }

    @app.post(
        "/snags", tags=["snags"], status_code=201, dependencies=[Depends(require_api_key)]
    )
    def create_snag(body: SnagCreate) -> dict[str, Any]:
        validate_project_id(body.project_id)
        validate_snag_fields(body.status, body.severity)
        now = _now_iso()
        snag = {
            "id": _new_id(),
            "project_id": body.project_id,
            "plot_or_location": body.plot_or_location,
            "trade_assigned": body.trade_assigned,
            "description": body.description,
            "severity": body.severity,
            "media_url": body.media_url,
            "status": body.status or "open",
            "created_at": now,
            "updated_at": now,
        }
        try:
            return store.create_snag(snag)
        except ProjectNotFoundError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

    @app.get("/snags/{snag_id}", tags=["snags"], dependencies=[Depends(require_api_key)])
    def get_snag(snag_id: str) -> dict[str, Any]:
        snag = store.get_snag(snag_id)
        if snag is None:
            raise HTTPException(status_code=404, detail="snag not found")
        return snag

    @app.patch("/snags/{snag_id}", tags=["snags"], dependencies=[Depends(require_api_key)])
    def update_snag(snag_id: str, body: SnagUpdate) -> dict[str, Any]:
        """Move a snag through its workflow: open → in_progress →
        ready_for_inspection → closed (or rejected). Reassignment and
        severity changes ride the same call."""
        validate_snag_fields(body.status, body.severity)
        fields = body.model_dump(exclude_unset=True)
        if not fields:
            raise HTTPException(status_code=422, detail="no fields to update")
        snag = store.update_snag(snag_id, fields)
        if snag is None:
            raise HTTPException(status_code=404, detail="snag not found")
        return snag

    @app.post(
        "/snags/{snag_id}/photos",
        tags=["snags"],
        status_code=201,
        dependencies=[Depends(require_api_key)],
    )
    async def upload_snag_photo(
        snag_id: str, file: UploadFile = File(...)
    ) -> dict[str, Any]:
        """Attach a photo to a snag (before/after evidence). The stored
        path becomes the snag's media_url; the photo metadata is returned
        alongside the updated snag."""
        snag = store.get_snag(snag_id)
        if snag is None:
            raise HTTPException(status_code=404, detail="snag not found")
        if not file.filename:
            raise HTTPException(status_code=422, detail="photo file is required")
        try:
            photo = await file_storage.save(file, snag_id)
        except UploadTooLargeError as exc:
            raise HTTPException(status_code=413, detail=str(exc))
        except UnsupportedUploadTypeError as exc:
            raise HTTPException(status_code=415, detail=str(exc))
        updated = store.update_snag(snag_id, {"media_url": photo["storage_path"]})
        return {"snag": updated, "photo": photo}

    # -- variations / dayworks ------------------------------------------------
    @app.post(
        "/variations",
        tags=["variations"],
        status_code=201,
        dependencies=[Depends(require_api_key)],
    )
    def create_variation(body: VariationCreate) -> dict[str, Any]:
        validate_project_id(body.project_id)
        if body.status not in VARIATION_STATUSES:
            raise HTTPException(
                status_code=422, detail=f"status must be one of {VARIATION_STATUSES}"
            )
        now = _now_iso()
        variation = {
            "id": _new_id(),
            "project_id": body.project_id,
            "title": body.title,
            "description": body.description,
            "delay_hours": body.delay_hours,
            "cost_impact_flag": body.cost_impact_flag,
            "estimated_cost": body.estimated_cost,
            "status": body.status,
            "created_at": now,
            "updated_at": now,
        }
        try:
            return store.create_variation(variation)
        except ProjectNotFoundError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

    @app.get(
        "/projects/{project_id}/variations",
        tags=["variations"],
        dependencies=[Depends(require_api_key)],
    )
    def list_project_variations(
        project_id: str,
        status: Optional[str] = Query(default=None),
        limit: int = Query(default=200, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        validate_project_id(project_id)
        if status is not None and status not in VARIATION_STATUSES:
            raise HTTPException(
                status_code=422, detail=f"status must be one of {VARIATION_STATUSES}"
            )
        variations, total = store.list_variations(
            project_id, status=status, limit=limit, offset=offset
        )
        return {
            "items": variations, "total": total,
            "estimated_cost_total": round(
                sum(v.get("estimated_cost") or 0 for v in variations), 2
            ),
            "delay_hours_total": round(
                sum(v.get("delay_hours") or 0 for v in variations), 2
            ),
        }

    @app.patch(
        "/variations/{variation_id}",
        tags=["variations"],
        dependencies=[Depends(require_api_key)],
    )
    def update_variation(variation_id: str, body: VariationUpdate) -> dict[str, Any]:
        if body.status is not None and body.status not in VARIATION_STATUSES:
            raise HTTPException(
                status_code=422, detail=f"status must be one of {VARIATION_STATUSES}"
            )
        fields = body.model_dump(exclude_unset=True)
        if not fields:
            raise HTTPException(status_code=422, detail="no fields to update")
        variation = store.update_variation(variation_id, fields)
        if variation is None:
            raise HTTPException(status_code=404, detail="variation not found")
        return variation

    # -- diary export & project summary ---------------------------------------
    def parse_day(value: str, field: str) -> str:
        try:
            return datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError:
            raise HTTPException(status_code=422, detail=f"{field} must be YYYY-MM-DD")

    def records_in_range(project_id: str, start: str, end: str) -> list[dict[str, Any]]:
        records, _ = store.list_records(
            project_id=project_id, date_from=start, date_to=end, limit=500, offset=0
        )
        return sorted(records, key=lambda r: r.get("created_at") or "")

    @app.get(
        "/projects/{project_id}/diary/export",
        tags=["diary"],
        dependencies=[Depends(require_api_key)],
    )
    def diary_export(
        project_id: str,
        date_from: str = Query(..., alias="from", description="YYYY-MM-DD"),
        date_to: str = Query(..., alias="to", description="YYYY-MM-DD"),
        format: str = Query(default="md", description="md or csv"),
    ) -> Any:
        """Evidence pack: the diary for a date range as Markdown (readable,
        printable, attachable to a variation/delay submission) or CSV."""
        from fastapi.responses import PlainTextResponse

        validate_project_id(project_id)
        start = parse_day(date_from, "from")
        end = parse_day(date_to, "to")
        if end < start:
            raise HTTPException(status_code=422, detail="'to' must not be before 'from'")
        if format not in ("md", "csv"):
            raise HTTPException(status_code=422, detail="format must be md or csv")
        records = records_in_range(project_id, start, end)

        if format == "csv":
            import csv as csv_module
            from io import StringIO

            buffer = StringIO()
            writer = csv_module.writer(buffer)
            writer.writerow(
                ["date", "time_utc", "category", "status", "title", "entry",
                 "raised_by", "attachments"]
            )
            for r in records:
                created = r.get("created_at") or ""
                writer.writerow([
                    created[:10], created[11:19], r.get("category"),
                    r.get("status"), r.get("title") or "",
                    (r.get("raw_text") or "").replace("\n", " "),
                    r.get("user_id") or "", len(r.get("attachments") or []),
                ])
            return PlainTextResponse(
                buffer.getvalue(),
                media_type="text/csv",
                headers={
                    "Content-Disposition":
                        f'attachment; filename="siteshield-diary-{start}-to-{end}.csv"'
                },
            )

        snags, _ = store.list_snags(project_id, limit=500, offset=0)
        snags_in_range = [
            s for s in snags if start <= (s.get("created_at") or "")[:10] <= end
        ]
        variations, _ = store.list_variations(project_id, limit=500, offset=0)
        variations_in_range = [
            v for v in variations if start <= (v.get("created_at") or "")[:10] <= end
        ]
        lines = [
            f"# Site diary evidence pack — {start} to {end}",
            "",
            f"Project: `{project_id}` · Entries: {len(records)} · "
            f"Generated: {_now_iso()} · Source: SiteShield",
            "",
        ]
        current_day = None
        for r in records:
            day = (r.get("created_at") or "")[:10]
            if day != current_day:
                current_day = day
                lines.extend([f"## {day}", ""])
            time_part = (r.get("created_at") or "")[11:16]
            title = f" — {r['title']}" if r.get("title") else ""
            lines.append(
                f"- **{time_part} [{r.get('category')}]**{title}: {r.get('raw_text')}"
            )
            meta = [f"status: {r.get('status')}", f"by: {r.get('user_id')}"]
            if r.get("attachments"):
                meta.append(f"attachments: {len(r['attachments'])}")
            lines.append(f"  ({'; '.join(meta)})")
        if snags_in_range:
            lines.extend(["", "## Snags raised in period", ""])
            for s in snags_in_range:
                lines.append(
                    f"- [{s.get('status')}] {s.get('description')} "
                    f"(location: {s.get('plot_or_location') or '—'}, "
                    f"trade: {s.get('trade_assigned') or '—'}, "
                    f"severity: {s.get('severity') or '—'})"
                )
        if variations_in_range:
            lines.extend(["", "## Variations / dayworks in period", ""])
            for v in variations_in_range:
                lines.append(
                    f"- [{v.get('status')}] {v.get('title')}: "
                    f"{v.get('description') or ''} "
                    f"(delay: {v.get('delay_hours') or 0}h, "
                    f"est. cost: £{v.get('estimated_cost') or 0:,.2f})"
                )
        lines.extend([
            "", "---",
            "Generated by SiteShield. Entries are timestamped at capture; "
            "statuses reflect the position at export time.",
        ])
        return PlainTextResponse(
            "\n".join(lines),
            media_type="text/markdown",
            headers={
                "Content-Disposition":
                    f'attachment; filename="siteshield-diary-{start}-to-{end}.md"'
            },
        )

    @app.get(
        "/projects/{project_id}/summary",
        tags=["diary"],
        dependencies=[Depends(require_api_key)],
    )
    def project_summary(
        project_id: str,
        date_from: Optional[str] = Query(default=None, alias="from"),
        date_to: Optional[str] = Query(default=None, alias="to"),
    ) -> dict[str, Any]:
        """Weekly-report numbers: diary activity, snag position by
        severity/trade, and variation exposure for a date range
        (defaults to the last 7 days)."""
        from datetime import timedelta

        validate_project_id(project_id)
        today = datetime.now(timezone.utc).date()
        end = parse_day(date_to, "to") if date_to else today.isoformat()
        start = (
            parse_day(date_from, "from")
            if date_from
            else (today - timedelta(days=6)).isoformat()
        )
        if end < start:
            raise HTTPException(status_code=422, detail="'to' must not be before 'from'")
        records = records_in_range(project_id, start, end)
        snags, snag_total = store.list_snags(project_id, limit=500, offset=0)
        variations, variation_total = store.list_variations(
            project_id, limit=500, offset=0
        )
        open_snags = [s for s in snags if s.get("status") not in ("closed", "rejected")]
        return {
            "project_id": project_id,
            "from": start,
            "to": end,
            "diary": {
                "entries": len(records),
                "by_category": {
                    c: sum(1 for r in records if r.get("category") == c)
                    for c in CATEGORIES
                },
                "by_status": {
                    s: sum(1 for r in records if r.get("status") == s)
                    for s in STATUSES
                },
                "safety_entries": sum(
                    1 for r in records if r.get("category") == "safety"
                ),
                "delay_mentions": sum(
                    1 for r in records
                    if "delay" in (r.get("raw_text") or "").lower()
                ),
            },
            "snags": {
                "total": snag_total,
                "open": len(open_snags),
                "closed": sum(1 for s in snags if s.get("status") == "closed"),
                "raised_in_period": sum(
                    1 for s in snags if start <= (s.get("created_at") or "")[:10] <= end
                ),
                "open_by_severity": {
                    sev: sum(1 for s in open_snags if s.get("severity") == sev)
                    for sev in SNAG_SEVERITIES
                },
                "open_by_trade": dict(
                    Counter(
                        (s.get("trade_assigned") or "unassigned") for s in open_snags
                    )
                ),
            },
            "variations": {
                "total": variation_total,
                "by_status": {
                    st: sum(1 for v in variations if v.get("status") == st)
                    for st in VARIATION_STATUSES
                },
                "estimated_cost_total": round(
                    sum(v.get("estimated_cost") or 0 for v in variations), 2
                ),
                "delay_hours_total": round(
                    sum(v.get("delay_hours") or 0 for v in variations), 2
                ),
            },
        }


    # -- AI routing chain (directive 2026-12-13) ---------------------------
    def run_ai(call: Any) -> Any:
        """Run one ai_router call, mapping chain errors to HTTP.

        503 when no provider key is configured; 502 when every configured
        provider fails or returns schema-invalid JSON; 502 typed
        ai_unavailable for anything unexpected (including ai_router
        itself failing to import — live 2026-12-15, when the Docker
        image shipped main.py without ai_router.py and every AI route
        returned a bare 500 while /health stayed green). AI failures
        must never surface as an untyped internal server error.
        """
        try:
            from ai_router import AllAIProvidersFailed, NoAIProviderConfigured
        except Exception as exc:
            logger.exception("ai_router import failed")
            raise HTTPException(
                status_code=502,
                detail={
                    "error": "ai_unavailable",
                    "exception": type(exc).__name__,
                    "hint": "AI module failed to load on the server.",
                },
            )

        try:
            return call()
        except NoAIProviderConfigured as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "ai_not_configured",
                    "missing_env_vars": exc.missing_env_vars,
                    "hint": "Set at least one provider key (free tiers available).",
                },
            )
        except AllAIProvidersFailed as exc:
            raise HTTPException(
                status_code=502,
                detail={"error": "ai_providers_failed", "failures": exc.failures},
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Unexpected AI failure")
            raise HTTPException(
                status_code=502,
                detail={
                    "error": "ai_unavailable",
                    "exception": type(exc).__name__,
                },
            )

    def get_ai_router() -> Any:
        # Construction sits outside run_ai at every call site, so guard
        # the import here too: a missing/broken ai_router module is a
        # typed 502, not a bare 500 (2026-12-15 incident).
        try:
            from ai_router import AIRouter
        except Exception as exc:
            logger.exception("ai_router import failed")
            raise HTTPException(
                status_code=502,
                detail={
                    "error": "ai_unavailable",
                    "exception": type(exc).__name__,
                    "hint": "AI module failed to load on the server.",
                },
            )

        return ai_router if ai_router is not None else AIRouter()

    @app.post(
        "/ai/structure-diary",
        tags=["ai"],
        dependencies=[Depends(require_api_key)],
    )
    def ai_structure_diary(body: StructureDiaryRequest) -> dict[str, Any]:
        """Structure a raw voice-note transcript into a diary entry via the
        AI fallback chain (Gemini Flash -> Groq Llama-3.3-70B -> OpenRouter
        free)."""
        router = get_ai_router()
        result = run_ai(lambda: router.structure_diary(body.transcript, body.language))
        return {
            "diary_entry": result.data.model_dump(mode="json"),
            "provider": result.provider,
            "model": result.model,
            "latency_ms": result.latency_ms,
        }

    @app.post(
        "/api/v1/process-log",
        tags=["ai"],
        dependencies=[Depends(require_api_or_partner_key)],
    )
    def process_site_log(body: VoiceLogRequest) -> dict[str, Any]:
        """Voice transcript -> StructuredSiteEntry (site_logs shape) via the
        AI fallback chain (Gemini 2.5 Flash -> Groq Llama-3.3-70B ->
        OpenRouter free), Mario's commercial-manager system prompt verbatim.
        Behind X-API-Key, or a partner X-SiteShield-Key (Sprint 3;
        reference was open).

        The entry auto-saves into site_logs (project found/created by
        name+contract_type). Persistence is best-effort: if migration 003
        is not applied yet or Supabase keys are missing/invalid, the AI
        response still returns 200 with saved=false and save_error set.
        """
        router = get_ai_router()
        result = run_ai(
            lambda: router.process_voice_log(
                body.project_name, body.raw_transcript, body.contract_type
            )
        )
        entry = result.data.model_dump(mode="json")
        saved = False
        save_error: Optional[str] = None
        try:
            store.save_site_log(
                project_name=body.project_name,
                contract_type=body.contract_type,
                raw_transcript=body.raw_transcript,
                entry=entry,
            )
            saved = True
        except Exception as exc:  # never fail the AI reply over persistence
            save_error = f"{type(exc).__name__}: {exc}"[:500]
            logger.warning(
                "site_logs save failed for project %r: %s",
                body.project_name, save_error,
            )
        return {
            "entry": entry,
            "provider": result.provider,
            "model": result.model,
            "latency_ms": result.latency_ms,
            "saved": saved,
            "save_error": save_error,
        }

    def run_rams_audit(body: RamsAuditRequest) -> dict[str, Any]:
        """Shared RAMS audit for the authed + public endpoints."""
        router = get_ai_router()
        result = run_ai(
            lambda: router.audit_rams(
                body.project_name, body.contractor_name,
                body.activity_title, body.rams_text,
            )
        )
        return {
            "audit": result.data.model_dump(mode="json"),
            "provider": result.provider,
            "model": result.model,
            "latency_ms": result.latency_ms,
        }

    @app.post(
        "/api/v1/audit-rams",
        tags=["ai"],
        dependencies=[Depends(require_api_or_partner_key)],
    )
    def audit_rams(body: RamsAuditRequest) -> dict[str, Any]:
        """RAMS text -> RamsAuditResult via the AI fallback chain
        (Tier-1 Principal Contractor auditor prompt): approval status,
        0-100 score, CDM 2015 compliance, categorised compliance gaps
        and a rejection/conditional-approval email draft. Any CRITICAL
        gap forces REJECTED. Behind X-API-Key, or a partner
        X-SiteShield-Key (Sprint 3)."""
        return run_rams_audit(body)


    @app.post("/api/v1/photo-diary", tags=["ai"],
              dependencies=[Depends(require_api_or_partner_key)])
    def photo_diary(body: PhotoDiaryRequest) -> dict[str, Any]:
        """Today vs previous site photos -> honest photo diary (Gemini
        vision): achievements, problems, quality praise, safety,
        formal diary entry, confidence/uncertainties. Visible evidence
        only. Caps: 8+8 photos, ~4MB each decoded, 12MB total."""
        import base64 as _b64
        def decode(photos):
            out=[]; total=0
            for ph in photos:
                raw=ph.data_base64.split(",",1)[-1] if ph.data_base64.startswith("data:") else ph.data_base64
                try: decoded=_b64.b64decode(raw, validate=True)
                except Exception: raise HTTPException(422, "photo is not valid base64")
                if len(decoded)>4_000_000: raise HTTPException(413, "photo exceeds 4MB; compress before sending")
                total+=len(decoded); out.append((ph.mime_type, raw))
            return out,total
        today,t1=decode(body.today_photos); prev,t2=decode(body.previous_photos)
        if t1+t2>12_000_000: raise HTTPException(413, "photos exceed 12MB total")
        router=get_ai_router()
        result=run_ai(lambda: router.photo_diary(body.project_name, body.contract_type, body.date, body.notes, today, prev))
        return {"photo_diary": result.data.model_dump(mode="json"),
                "provider": result.provider, "model": result.model,
                "latency_ms": result.latency_ms,
                "today_count": len(today), "previous_count": len(prev)}

    @app.post("/api/v1/photo-schedule", tags=["ai"],
              dependencies=[Depends(require_api_or_partner_key)])
    def photo_schedule(body: PhotoScheduleRequest) -> dict[str, Any]:
        """Batch of photos (base64 data URLs, 1-20) -> photo schedule of
        works (Gemini vision): one item per photo with the room/area
        visible, the works required and a visible-condition note.
        Visible evidence only — the model must never invent hidden
        defects. Indexes the model failed to return are reported in
        missing_photo_indexes, never fabricated. Caps: ~4MB per photo
        decoded, 20MB total."""
        import base64 as _b64, re as _re
        data_url_re = _re.compile(
            r"^data:(image/(?:jpeg|png|webp));base64,(.+)$", _re.DOTALL)
        images: list[tuple[str, str]] = []
        total = 0
        for entry in body.photos:
            m = data_url_re.match(entry.strip())
            if not m:
                raise HTTPException(
                    422, "each photo must be a base64 data URL "
                         "(data:image/jpeg|png|webp;base64,...)")
            mime, raw = m.group(1), m.group(2)
            try:
                decoded = _b64.b64decode(raw, validate=True)
            except Exception:
                raise HTTPException(422, "photo is not valid base64")
            if len(decoded) > 4_000_000:
                raise HTTPException(413, "photo exceeds 4MB; compress before sending")
            total += len(decoded)
            images.append((mime, raw))
        if total > 20_000_000:
            raise HTTPException(413, "photos exceed 20MB total")
        router = get_ai_router()
        result = run_ai(lambda: router.photo_schedule(body.project_name, images))
        items = result.data.model_dump(mode="json")["items"]
        returned = {it["photo_index"] for it in items}
        missing = [i for i in range(len(images)) if i not in returned]
        return {"items": items,
                "photo_count": len(images),
                "missing_photo_indexes": missing,
                "provider": result.provider, "model": result.model,
                "latency_ms": result.latency_ms}

    # Public-audit IP rate limit (Sprint 3): in-memory (UTC date, IP)
    # -> attempts. Per-process only (resets on restart, not shared
    # across instances) — enough to cap free-tier AI abuse for now.
    public_audit_hits: dict[tuple[str, str], int] = {}

    @app.post("/api/v1/public/audit-rams", tags=["ai"])
    def public_audit_rams(
        body: PublicRamsAuditRequest, request: Request
    ) -> dict[str, Any]:
        """Public RAMS audit lead magnet (Sprint 3): same audit as
        /api/v1/audit-rams, no API key. Body adds a format-validated
        email (422 when bad) and optional company. IP rate limit
        5/day (429 beyond; attempts count, so failed AI calls still
        consume quota). The lead is logged to rams_leads when Supabase
        is configured and migration 004 is applied — otherwise the
        audit still returns 200 with lead_saved=false. When
        ALERT_WEBHOOK_URL is set, a best-effort founder alert POSTs
        {email, company, activity_title, score, gaps_count} there."""
        today = datetime.now(timezone.utc).date().isoformat()
        forwarded = request.headers.get("x-forwarded-for", "")
        client_ip = (
            forwarded.split(",")[0].strip()
            or (request.client.host if request.client else "unknown")
        )
        for key in [k for k in public_audit_hits if k[0] != today]:
            del public_audit_hits[key]  # bound memory to today's IPs
        hits = public_audit_hits.get((today, client_ip), 0)
        if hits >= PUBLIC_AUDIT_DAILY_IP_LIMIT:
            raise HTTPException(
                status_code=429,
                detail=(
                    "Daily public RAMS audit limit reached "
                    f"({PUBLIC_AUDIT_DAILY_IP_LIMIT}/day per IP)"
                ),
            )
        public_audit_hits[(today, client_ip)] = hits + 1

        result = run_rams_audit(body)
        audit = result["audit"]
        lead = {
            "email": body.email,
            "company": body.company,
            "activity_title": body.activity_title,
            "score": audit.get("overall_score"),
            "gaps_count": len(audit.get("gaps") or []),
        }
        lead_saved = False
        save_lead = getattr(store, "save_rams_lead", None)
        if save_lead is not None:
            try:
                save_lead(lead)
                lead_saved = True
            except Exception as exc:  # never fail the audit over the lead
                logger.warning("rams_leads save failed: %s", exc)
        alert_url = os.environ.get("ALERT_WEBHOOK_URL")
        if alert_url:
            try:
                httpx.post(alert_url, json=lead, timeout=5.0)
            except Exception as exc:  # best-effort founder alert
                logger.warning("ALERT_WEBHOOK_URL post failed: %s", exc)
        return {**result, "lead_saved": lead_saved}

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> Any:
        logger.exception("Unhandled error on %s %s", request.method, request.url.path)
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=500,
            content={"detail": "internal server error", "path": request.url.path},
        )

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", "8080"))
    uvicorn.run(app, host="0.0.0.0", port=port)
