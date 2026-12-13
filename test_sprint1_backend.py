"""Sprint 1 backend tests (2026-12-13) — mocked AI providers, no network.

Covers:
  1. POST /api/v1/process-log auto-save into site_logs (mock store,
     SQLite store, fake supabase-py client) with graceful degradation
     (saved/save_error) when persistence fails, e.g. migration 003
     not yet applied.
  2. Synthetic noisy voice note: late structural steel drawing under
     NEC4_ECC -> variation trigger citing NEC4 Clause 60.1. The full
     JSON response is captured verbatim to
     ../../hidden_files/sprint1-synthetic-test.json when that
     directory exists (goal workspace layout).
  3. POST /api/v1/audit-rams with Mario's RamsAuditResult /
     ComplianceGap schemas: happy path, 401 (header auth only),
     CRITICAL gap forcing REJECTED, enum/score enforcement.
"""

import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from ai_router import Provider, RamsAuditResult
from main import SupabaseStore, build_site_log_row, create_app
from test_ai_router import make_provider, router_with

API_HEADERS = {"X-API-Key": "test-api-key"}

# --------------------------------------------------------------------------
# Synthetic voice note: late structural steel drawing, NEC4_ECC
# --------------------------------------------------------------------------

SYNTHETIC_BODY = {
    "project_name": "Heathfield House",
    "contract_type": "NEC4_ECC",
    "raw_transcript": (
        "uh yeah so, steel drawing S-201 revision C, that was due Monday "
        "morning, still nothing Wednesday, erectors are stood down, six "
        "lads idle half the day, crane's booked and just sitting there, "
        "we can't set out the holding-down bolts without it, someone "
        "needs to chase the engineer again"
    ),
}

SYNTHETIC_ENTRY = {
    "cleaned_english_entry": (
        "Structural steel drawing S-201 Rev C, due Monday, had still not "
        "been issued by Wednesday. The steel erection gang (6 operatives) "
        "was stood down for half a day and the booked crane stood idle; "
        "holding-down bolt setting-out cannot proceed without the drawing. "
        "Engineer to be chased again for issue."
    ),
    "labour_count": 6,
    "weather_delay_hours": 0.0,
    "is_variation_trigger": True,
    "contract_clause_ref": (
        "NEC4 ECC Clause 60.1 — late issue of structural steel drawing "
        "(compensation event)"
    ),
    "commercial_notice_draft": (
        "Early warning / compensation event notification: drawing S-201 "
        "Rev C was due Monday and remains unissued at Wednesday, standing "
        "down the erection gang and crane. We notify this as a "
        "compensation event under NEC4 ECC Clause 60.1 (notification "
        "within the Clause 61.3 timescale) and reserve our position on "
        "time and cost pending the Project Manager's instruction."
    ),
}


class RecordingStore:
    """Mock store: records save_site_log calls, returns the mapped row."""

    requires_uuid_project_id = False

    def __init__(self):
        self.save_calls = []

    def save_site_log(self, *, project_name, contract_type, raw_transcript, entry):
        self.save_calls.append({
            "project_name": project_name,
            "contract_type": contract_type,
            "raw_transcript": raw_transcript,
            "entry": entry,
        })
        return build_site_log_row("00000000-0000-0000-0000-000000000001",
                                  raw_transcript, entry)


class FailingStore:
    """Mock store simulating migration 003 not yet applied live."""

    requires_uuid_project_id = False

    def save_site_log(self, **kwargs):
        raise RuntimeError('relation "public.site_logs" does not exist')


def make_client(tmp_path, monkeypatch, providers, store=None):
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_KEY", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
    app = create_app(
        db_path=str(tmp_path / "test.db"),
        upload_dir=str(tmp_path / "uploads"),
        api_key="test-api-key",
        store=store,
        ai_router=router_with(providers),
    )
    return TestClient(app)


def test_synthetic_late_steel_drawing_nec4(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_MODEL", "gemini-2.5-flash")
    gemini = make_provider("gemini", json.dumps(SYNTHETIC_ENTRY), monkeypatch)
    store = RecordingStore()
    client = make_client(tmp_path, monkeypatch, [gemini], store=store)
    resp = client.post("/api/v1/process-log", json=SYNTHETIC_BODY,
                       headers=API_HEADERS)
    assert resp.status_code == 200
    body = resp.json()

    # Capture the full test JSON response verbatim for the sprint record.
    hidden = Path(__file__).resolve().parents[2] / "hidden_files"
    if hidden.is_dir():
        (hidden / "sprint1-synthetic-test.json").write_text(
            json.dumps(body, indent=2) + "\n"
        )

    entry = body["entry"]
    assert entry["is_variation_trigger"] is True
    assert entry["labour_count"] == 6
    assert "NEC4" in entry["contract_clause_ref"]
    assert "Clause 60.1" in entry["contract_clause_ref"]
    assert entry["commercial_notice_draft"]
    assert body["provider"] == "gemini"
    assert body["saved"] is True
    assert body["save_error"] is None

    # Save call: project lookup/create inputs + entry mapping to site_logs.
    assert len(store.save_calls) == 1
    call = store.save_calls[0]
    assert call["project_name"] == "Heathfield House"
    assert call["contract_type"] == "NEC4_ECC"
    assert call["raw_transcript"] == SYNTHETIC_BODY["raw_transcript"]
    row = build_site_log_row("proj-id", call["raw_transcript"], call["entry"])
    assert row["cleaned_english_entry"] == SYNTHETIC_ENTRY["cleaned_english_entry"]
    assert row["weather_delay_hours"] == 0.0
    assert row["labour_count"] == 6
    assert row["is_variation_trigger"] is True
    assert row["contract_clause_ref"] == SYNTHETIC_ENTRY["contract_clause_ref"]
    assert row["estimated_cost_impact"] == 0
    assert row["commercial_notice_draft"] == SYNTHETIC_ENTRY["commercial_notice_draft"]
    assert row["status"] == "DRAFT"


def test_process_log_save_failure_degrades_gracefully(tmp_path, monkeypatch):
    gemini = make_provider("gemini", json.dumps(SYNTHETIC_ENTRY), monkeypatch)
    client = make_client(tmp_path, monkeypatch, [gemini], store=FailingStore())
    resp = client.post("/api/v1/process-log", json=SYNTHETIC_BODY,
                       headers=API_HEADERS)
    # AI response must never fail because persistence did.
    assert resp.status_code == 200
    body = resp.json()
    assert body["entry"]["is_variation_trigger"] is True
    assert body["saved"] is False
    assert "site_logs" in body["save_error"]


def test_process_log_saves_to_sqlite_and_reuses_project(tmp_path, monkeypatch):
    gemini = make_provider("gemini", json.dumps(SYNTHETIC_ENTRY), monkeypatch)
    client = make_client(tmp_path, monkeypatch, [gemini])
    for _ in range(2):
        resp = client.post("/api/v1/process-log", json=SYNTHETIC_BODY,
                           headers=API_HEADERS)
        assert resp.status_code == 200
        assert resp.json()["saved"] is True
        assert resp.json()["save_error"] is None
    # Same name, different contract -> separate project.
    other = dict(SYNTHETIC_BODY, contract_type="JCT_DB")
    assert client.post("/api/v1/process-log", json=other,
                       headers=API_HEADERS).json()["saved"] is True

    conn = sqlite3.connect(tmp_path / "test.db")
    conn.row_factory = sqlite3.Row
    projects = conn.execute("SELECT * FROM projects").fetchall()
    assert len(projects) == 2
    assert {p["contract_type"] for p in projects} == {"NEC4_ECC", "JCT_DB"}
    logs = conn.execute("SELECT * FROM site_logs").fetchall()
    assert len(logs) == 3
    log = logs[0]
    assert log["raw_transcript"] == SYNTHETIC_BODY["raw_transcript"]
    assert log["labour_count"] == 6
    assert log["is_variation_trigger"] == 1
    assert "Clause 60.1" in log["contract_clause_ref"]
    assert log["estimated_cost_impact"] == 0
    assert log["status"] == "DRAFT"


def test_process_log_adopts_project_created_without_contract(tmp_path, monkeypatch):
    gemini = make_provider("gemini", json.dumps(SYNTHETIC_ENTRY), monkeypatch)
    client = make_client(tmp_path, monkeypatch, [gemini])
    created = client.post(
        "/projects", json={"project_name": "Heathfield House"},
        headers=API_HEADERS,
    )
    assert created.status_code in (200, 201)
    resp = client.post("/api/v1/process-log", json=SYNTHETIC_BODY,
                       headers=API_HEADERS)
    assert resp.json()["saved"] is True
    conn = sqlite3.connect(tmp_path / "test.db")
    conn.row_factory = sqlite3.Row
    projects = conn.execute("SELECT * FROM projects").fetchall()
    assert len(projects) == 1  # adopted, not duplicated
    assert projects[0]["contract_type"] == "NEC4_ECC"
    assert conn.execute("SELECT COUNT(*) FROM site_logs").fetchone()[0] == 1


# --------------------------------------------------------------------------
# Supabase store via a fake supabase-py client (no network)
# --------------------------------------------------------------------------

class _FakeResult:
    def __init__(self, data):
        self.data = data


class _FakeQuery:
    def __init__(self, client, table):
        self.client = client
        self.table = table
        self.filters = {}
        self.pending_insert = None
        self.pending_update = None

    def select(self, *args, **kwargs):
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def limit(self, n):
        return self

    def insert(self, row):
        self.pending_insert = row
        return self

    def update(self, fields):
        self.pending_update = fields
        return self

    def execute(self):
        client = self.client
        if client.missing_contract_type and (
            "contract_type" in self.filters
            or (self.pending_insert and "contract_type" in self.pending_insert)
            or (self.pending_update and "contract_type" in self.pending_update)
        ):
            raise RuntimeError("column projects.contract_type does not exist")
        if self.table == "site_logs" and client.missing_site_logs:
            raise RuntimeError('relation "public.site_logs" does not exist')
        rows = client.tables.setdefault(self.table, [])
        if self.pending_insert is not None:
            rows.append(dict(self.pending_insert))
            return _FakeResult([dict(self.pending_insert)])
        matched = [r for r in rows
                   if all(r.get(k) == v for k, v in self.filters.items())]
        if self.pending_update is not None:
            for row in matched:
                row.update(self.pending_update)
            return _FakeResult([dict(r) for r in matched])
        return _FakeResult([dict(r) for r in matched])


class FakeSupabaseClient:
    def __init__(self, missing_contract_type=False, missing_site_logs=False):
        self.tables = {"projects": [], "site_logs": []}
        self.missing_contract_type = missing_contract_type
        self.missing_site_logs = missing_site_logs

    def table(self, name):
        return _FakeQuery(self, name)


def supabase_store(client):
    store = object.__new__(SupabaseStore)
    store.client = client
    return store


def test_supabase_save_site_log_creates_then_reuses_project():
    client = FakeSupabaseClient()
    store = supabase_store(client)
    for _ in range(2):
        saved = store.save_site_log(
            project_name="Heathfield House", contract_type="NEC4_ECC",
            raw_transcript=SYNTHETIC_BODY["raw_transcript"],
            entry=SYNTHETIC_ENTRY,
        )
        assert saved["status"] == "DRAFT"
        assert saved["estimated_cost_impact"] == 0
    assert len(client.tables["projects"]) == 1
    assert client.tables["projects"][0]["contract_type"] == "NEC4_ECC"
    assert len(client.tables["site_logs"]) == 2
    log = client.tables["site_logs"][0]
    assert log["project_id"] == client.tables["projects"][0]["id"]
    assert log["is_variation_trigger"] is True
    assert "Clause 60.1" in log["contract_clause_ref"]


def test_supabase_save_site_log_without_migration_003_columns():
    # contract_type column missing -> name-only fallback still saves.
    client = FakeSupabaseClient(missing_contract_type=True)
    store = supabase_store(client)
    saved = store.save_site_log(
        project_name="Heathfield House", contract_type="NEC4_ECC",
        raw_transcript="note", entry=SYNTHETIC_ENTRY,
    )
    assert saved["status"] == "DRAFT"
    assert len(client.tables["projects"]) == 1
    assert "contract_type" not in client.tables["projects"][0]
    # site_logs table missing -> raises, endpoint degrades to saved=false.
    client2 = FakeSupabaseClient(missing_site_logs=True)
    with pytest.raises(RuntimeError, match="site_logs"):
        supabase_store(client2).save_site_log(
            project_name="Heathfield House", contract_type="NEC4_ECC",
            raw_transcript="note", entry=SYNTHETIC_ENTRY,
        )


# --------------------------------------------------------------------------
# POST /api/v1/audit-rams (Mario reference schemas)
# --------------------------------------------------------------------------

RAMS_BODY = {
    "project_name": "Heathfield House",
    "contractor_name": "SteelCo Ltd",
    "activity_title": "Structural steel erection, frame to level 2",
    "rams_text": (
        "Operatives will erect steel using mobile crane. PPE: hard hat, "
        "gloves, boots. Banksman to direct lifts. Work at height from "
        "MEWP. No exclusion zone mentioned; rescue from MEWP not covered."
    ),
}

RAMS_REJECTED = {
    "approval_status": "REJECTED",
    "overall_score": 38,
    "cdm_2015_compliant": False,
    "summary": "Generic RAMS; lifting and rescue arrangements not fit to work to.",
    "gaps": [
        {
            "category": "Plant & Lifting",
            "severity": "CRITICAL",
            "issue": "No lift plan, no CPCS/NPORS competency, no exclusion zone",
            "required_amendment": (
                "Provide LOLER lift plan by appointed person, operator "
                "CPCS cards, and barriered exclusion zone"
            ),
        },
        {
            "category": "PPE",
            "severity": "MAJOR",
            "issue": "Gloves/boots specified without EN388/S3 ratings",
            "required_amendment": "Specify EN388-rated gloves and S3 footwear",
        },
        {
            "category": "Emergency",
            "severity": "MAJOR",
            "issue": "No MEWP rescue plan",
            "required_amendment": "Add rescue plan with trained rescuer on site",
        },
    ],
    "rejection_email_draft": (
        "Your RAMS for steel erection is rejected. Close the CRITICAL "
        "lifting gap and resubmit before any work starts."
    ),
}


def test_audit_rams_happy_path_and_prompt(tmp_path, monkeypatch):
    seen = {}

    def call(api_key, model, system, user, timeout):
        seen["system"] = system
        seen["user"] = user
        return json.dumps(RAMS_REJECTED)

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    gemini = Provider(
        name="gemini", env_var="GEMINI_API_KEY",
        model_env_var="GEMINI_MODEL", default_model="gemini-2.5-flash",
        call=call,
    )
    client = make_client(tmp_path, monkeypatch, [gemini])
    resp = client.post("/api/v1/audit-rams", json=RAMS_BODY, headers=API_HEADERS)
    assert resp.status_code == 200
    body = resp.json()
    audit = body["audit"]
    assert audit["approval_status"] == "REJECTED"
    assert audit["overall_score"] == 38
    assert audit["cdm_2015_compliant"] is False
    assert audit["gaps"][0]["category"] == "Plant & Lifting"
    assert audit["gaps"][0]["severity"] == "CRITICAL"
    assert audit["rejection_email_draft"]
    assert body["provider"] == "gemini"
    # Auditor prompt carries Mario's reference checks verbatim in substance.
    for needle in ("Tier-1 Principal Contractor", "SMSTS", "NEBOSH",
                   "CDM 2015", "Health and Safety at Work", "Work at Height",
                   "LOLER 1998", "COSHH", "silica", "face-fit", "HSG47",
                   "CAT & Genny", "permit to dig", "boilerplate", "EN388",
                   "FFP3", "S3", "CPCS/NPORS", "lift plan", "exclusion zones",
                   "rescue plan", "sequencing contradictions",
                   "CRITICAL gap, approval_status MUST be REJECTED",
                   "Respond ONLY with valid JSON"):
        assert needle in seen["system"], needle
    assert "Project: Heathfield House" in seen["user"]
    assert "Contractor: SteelCo Ltd" in seen["user"]
    assert "Activity: Structural steel erection" in seen["user"]


def test_audit_rams_requires_api_key_header(tmp_path, monkeypatch):
    gemini = make_provider("gemini", json.dumps(RAMS_REJECTED), monkeypatch)
    client = make_client(tmp_path, monkeypatch, [gemini])
    assert client.post("/api/v1/audit-rams", json=RAMS_BODY).status_code == 401
    # Key in the URL does not count — header auth only.
    resp = client.post("/api/v1/audit-rams?api_key=test-api-key", json=RAMS_BODY)
    assert resp.status_code == 401
    assert gemini.calls["count"] == 0


def test_audit_rams_critical_gap_forces_rejected(tmp_path, monkeypatch):
    # Model tries to approve despite a CRITICAL gap: hard rule overrides.
    optimistic = dict(RAMS_REJECTED, approval_status="APPROVED", overall_score=95)
    gemini = make_provider("gemini", json.dumps(optimistic), monkeypatch)
    client = make_client(tmp_path, monkeypatch, [gemini])
    resp = client.post("/api/v1/audit-rams", json=RAMS_BODY, headers=API_HEADERS)
    assert resp.status_code == 200
    assert resp.json()["audit"]["approval_status"] == "REJECTED"


def test_rams_schema_enforces_enums_and_score_range():
    base = dict(RAMS_REJECTED)
    for bad in (
        dict(base, approval_status="MAYBE"),
        dict(base, overall_score=101),
        dict(base, overall_score=-1),
        dict(base, gaps=[dict(base["gaps"][0], category="Weather")]),
        dict(base, gaps=[dict(base["gaps"][0], severity="HIGH")]),
        dict(base, invented="field"),
    ):
        with pytest.raises(ValidationError):
            RamsAuditResult.model_validate(bad)
    # Boundary scores are valid.
    for score in (0, 100):
        ok = dict(base, overall_score=score, gaps=[],
                  approval_status="APPROVED", rejection_email_draft=None)
        assert RamsAuditResult.model_validate(ok).overall_score == score


def test_audit_rams_schema_failure_falls_through(tmp_path, monkeypatch):
    bad = dict(RAMS_REJECTED, overall_score=150)
    gemini = make_provider("gemini", json.dumps(bad), monkeypatch)
    groq = make_provider("groq", json.dumps(RAMS_REJECTED), monkeypatch)
    client = make_client(tmp_path, monkeypatch, [gemini, groq])
    resp = client.post("/api/v1/audit-rams", json=RAMS_BODY, headers=API_HEADERS)
    assert resp.status_code == 200
    assert resp.json()["provider"] == "groq"


def test_audit_rams_no_providers_503(tmp_path, monkeypatch):
    providers = [
        make_provider(name, "{}", monkeypatch, key=None)
        for name in ("gemini", "groq", "openrouter")
    ]
    client = make_client(tmp_path, monkeypatch, providers)
    resp = client.post("/api/v1/audit-rams", json=RAMS_BODY, headers=API_HEADERS)
    assert resp.status_code == 503
    assert resp.json()["detail"]["error"] == "ai_not_configured"


def test_audit_rams_request_validation_422(tmp_path, monkeypatch):
    gemini = make_provider("gemini", json.dumps(RAMS_REJECTED), monkeypatch)
    client = make_client(tmp_path, monkeypatch, [gemini])
    incomplete = {k: v for k, v in RAMS_BODY.items() if k != "contractor_name"}
    resp = client.post("/api/v1/audit-rams", json=incomplete, headers=API_HEADERS)
    assert resp.status_code == 422
    assert gemini.calls["count"] == 0
