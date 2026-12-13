"""SiteShield backend tests.

Run:  pytest -q
Covers the five classification cases from Mario's Perplexity session,
ingest CRUD, diary rollup, voice stub, and API-key auth behaviour.
"""

import uuid

import pytest
from fastapi.testclient import TestClient

from main import SQLiteStore, classify, create_app, severity_from_confidence

API_KEY = "test-key-123"


@pytest.fixture()
def client(tmp_path):
    app = create_app(
        db_path=str(tmp_path / "test.db"),
        upload_dir=str(tmp_path / "uploads"),
        api_key="",  # dev mode: no auth
    )
    return TestClient(app)


@pytest.fixture()
def authed_client(tmp_path):
    app = create_app(
        db_path=str(tmp_path / "test.db"),
        upload_dir=str(tmp_path / "uploads"),
        api_key=API_KEY,
    )
    return TestClient(app)


def ingest(client, raw_text, project_id="proj_heathfield", user_id="usr_mario", **extra):
    data = {"user_id": user_id, "project_id": project_id, "raw_text": raw_text}
    data.update(extra)
    return client.post("/ingest", data=data)


# ---------------------------------------------------------------------------
# Classification — the five cases from the Perplexity session
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "text,expected",
    [
        ("Brickwork completed on plot 4, minor mortar smudges noted on front elevation", "progress"),
        ("Crack in east wall near window 3. Recommend sealing.", "defect"),
        ("Scaffold not secured on north elevation, fall hazard", "safety"),
        ("Heavy rain overnight, drainage blocked at rear", "environmental"),
        ("Team arrived at 8am", "general"),
    ],
)
def test_classification_session_cases(text, expected):
    result = classify(text)
    assert result["category"] == expected
    if expected != "general":
        assert result["matched_keywords"], "expected matched keywords"
        assert 0 < result["confidence"] <= 1.0


def test_classification_safety_wins_ties():
    # Both safety and defect signals present; safety must not lose.
    result = classify("Crack found next to unsecured scaffold")
    assert result["category"] == "safety"


def test_classification_empty_text_is_general():
    result = classify("")
    assert result["category"] == "general"
    assert result["confidence"] == 0.0


# ---------------------------------------------------------------------------
# Health + ingest CRUD
# ---------------------------------------------------------------------------

def test_health(client):
    res = client.get("/")
    assert res.status_code == 200
    assert res.json()["status"] == "ok"


def test_health_ping_lightweight_no_auth(authed_client):
    # Keep-alive target: exact minimal body, works without X-API-Key
    # even when auth is enabled.
    res = authed_client.get("/health")
    assert res.status_code == 200
    assert res.json() == {"status": "ok"}


def test_ingest_creates_classified_record(client):
    res = ingest(client, "Crack in east wall near window 3", title="East Wall Inspection", source="site-walk")
    assert res.status_code == 200
    body = res.json()
    assert body["category"] == "defect"
    assert body["status"] == "new"
    assert body["title"] == "East Wall Inspection"
    assert body["source"] == "site-walk"
    assert "crack" in body["matched_keywords"]
    assert body["id"]


def test_ingest_accepts_multipart_with_file(client):
    files = {"file": ("crack.jpg", b"\xff\xd8\xff fake jpeg bytes", "image/jpeg")}
    res = client.post(
        "/ingest",
        data={"user_id": "usr_mario", "project_id": "proj_heathfield",
              "raw_text": "Crack in east wall"},
        files=files,
    )
    assert res.status_code == 200
    body = res.json()
    assert body["category"] == "defect"
    assert len(body["attachments"]) == 1
    assert body["attachments"][0]["filename"] == "crack.jpg"
    assert body["attachments"][0]["size_bytes"] == len(b"\xff\xd8\xff fake jpeg bytes")


def test_ingest_rejects_empty_raw_text(client):
    res = ingest(client, "   ")
    assert res.status_code == 422


def test_ingest_requires_fields(client):
    res = client.post("/ingest", data={"user_id": "usr_mario"})
    assert res.status_code == 422


def test_get_record_and_404(client):
    created = ingest(client, "Brickwork completed on plot 4").json()
    res = client.get(f"/ingest/{created['id']}")
    assert res.status_code == 200
    assert res.json()["id"] == created["id"]
    assert client.get("/ingest/does-not-exist").status_code == 404


def test_list_filters_and_pagination(client):
    ingest(client, "Crack in east wall")
    ingest(client, "Scaffold not secured, fall hazard")
    ingest(client, "Brickwork completed", project_id="proj_other")

    all_res = client.get("/ingest").json()
    assert all_res["total"] == 3

    defects = client.get("/ingest", params={"category": "defect"}).json()
    assert defects["total"] == 1
    assert defects["items"][0]["category"] == "defect"

    other = client.get("/ingest", params={"project_id": "proj_other"}).json()
    assert other["total"] == 1

    page = client.get("/ingest", params={"limit": 2, "offset": 0}).json()
    assert len(page["items"]) == 2
    page2 = client.get("/ingest", params={"limit": 2, "offset": 2}).json()
    assert len(page2["items"]) == 1

    bad = client.get("/ingest", params={"category": "nonsense"})
    assert bad.status_code == 422


def test_patch_status(client):
    created = ingest(client, "Heavy rain, drainage blocked").json()
    res = client.patch(f"/ingest/{created['id']}", json={"status": "actioned"})
    assert res.status_code == 200
    assert res.json()["status"] == "actioned"

    bad = client.patch(f"/ingest/{created['id']}", json={"status": "bogus"})
    assert bad.status_code == 422
    missing = client.patch("/ingest/nope", json={"status": "closed"})
    assert missing.status_code == 404


# ---------------------------------------------------------------------------
# Diary rollup
# ---------------------------------------------------------------------------

def test_diary_rollup(client):
    ingest(client, "Crack in east wall")
    ingest(client, "Scaffold not secured, fall hazard")
    ingest(client, "Brickwork completed on plot 4")
    ingest(client, "Crack in west wall", project_id="proj_other")

    res = client.get("/projects/proj_heathfield/diary")
    assert res.status_code == 200
    body = res.json()
    assert body["total_entries"] == 3
    assert body["counts_by_category"]["defect"] == 1
    assert body["counts_by_category"]["safety"] == 1
    assert body["counts_by_category"]["progress"] == 1
    assert len(body["entries_by_category"]["defect"]) == 1

    empty = client.get("/projects/proj_heathfield/diary", params={"date": "2020-01-01"})
    assert empty.json()["total_entries"] == 0

    bad_date = client.get("/projects/proj_heathfield/diary", params={"date": "07-12-2026"})
    assert bad_date.status_code == 422


# ---------------------------------------------------------------------------
# Voice stub
# ---------------------------------------------------------------------------

def test_voice_ingest_stub(client):
    files = {"file": ("note.m4a", b"fake audio bytes", "audio/m4a")}
    res = client.post(
        "/ingest/voice",
        data={"user_id": "usr_mario", "project_id": "proj_heathfield", "language": "ro"},
        files=files,
    )
    assert res.status_code == 200
    body = res.json()
    assert body["voice"]["stub"] is True
    assert body["voice"]["provider"] == "stub"
    assert body["transcript"]
    assert body["translation"]
    assert body["language"] == "ro"
    assert len(body["attachments"]) == 1


# ---------------------------------------------------------------------------
# Auth behaviour
# ---------------------------------------------------------------------------

def test_auth_required_when_key_set(authed_client):
    # No header -> 401
    res = ingest(authed_client, "Crack in east wall")
    assert res.status_code == 401
    # Wrong key -> 401
    res = authed_client.post(
        "/ingest",
        data={"user_id": "u", "project_id": "p", "raw_text": "Crack"},
        headers={"X-API-Key": "wrong"},
    )
    assert res.status_code == 401
    # Correct key -> 200
    res = authed_client.post(
        "/ingest",
        data={"user_id": "u", "project_id": "p", "raw_text": "Crack in east wall"},
        headers={"X-API-Key": API_KEY},
    )
    assert res.status_code == 200
    # Health stays public
    assert authed_client.get("/").status_code == 200
    assert authed_client.get("/").json()["auth"] == "enabled"


def test_dev_mode_open_when_no_key(client):
    assert client.get("/").json()["auth"].startswith("dev-mode")
    assert ingest(client, "Crack in east wall").status_code == 200


# ---------------------------------------------------------------------------
# Projects, snags, daily-log mirror
# ---------------------------------------------------------------------------

def test_create_and_list_projects(client):
    res = client.post(
        "/projects",
        json={
            "project_name": "Heathfield House",
            "project_code": "HH-01",
            "address": "Sunninghill",
            "client_name": "Private client",
        },
    )
    assert res.status_code == 201
    project = res.json()
    assert project["project_name"] == "Heathfield House"
    assert project["project_code"] == "HH-01"
    uuid.UUID(project["id"])  # generated ids are UUIDs in both modes

    listed = client.get("/projects").json()
    assert listed["total"] == 1
    assert listed["items"][0]["id"] == project["id"]


def test_snag_create_and_list(client):
    project = client.post("/projects", json={"project_name": "Tippacott"}).json()
    res = client.post(
        "/snags",
        json={
            "project_id": project["id"],
            "description": "Cracked tile in bathroom 2",
            "plot_or_location": "Plot 2 bathroom",
            "trade_assigned": "Tiler",
            "severity": "medium",
        },
    )
    assert res.status_code == 201
    assert res.json()["status"] == "open"

    snags = client.get(f"/projects/{project['id']}/snags").json()
    assert snags["total"] == 1
    assert snags["items"][0]["description"] == "Cracked tile in bathroom 2"


def test_ingest_create_snag_for_defect_only(client):
    project = client.post("/projects", json={"project_name": "Snag Test"}).json()
    pid = project["id"]

    defect = client.post(
        "/ingest?create_snag=true",
        data={"user_id": "usr_mario", "project_id": pid,
              "raw_text": "Crack in east wall near window 3"},
    )
    assert defect.status_code == 200
    body = defect.json()
    assert body["category"] == "defect"
    assert body["snag"]["description"] == "Crack in east wall near window 3"
    assert body["snag"]["status"] == "open"
    assert body["snag"]["severity"] in ("low", "medium", "high")

    progress = client.post(
        "/ingest?create_snag=true",
        data={"user_id": "usr_mario", "project_id": pid,
              "raw_text": "Brickwork completed on plot 4"},
    )
    assert progress.status_code == 200
    assert "snag" not in progress.json()

    snags = client.get(f"/projects/{pid}/snags").json()
    assert snags["total"] == 1


def test_severity_mapping():
    assert severity_from_confidence(1.0) == "high"
    assert severity_from_confidence(0.8) == "high"
    assert severity_from_confidence(0.5) == "medium"
    assert severity_from_confidence(0.2) == "low"


def test_daily_log_mirror(tmp_path):
    store = SQLiteStore(str(tmp_path / "mirror.db"))
    app = create_app(store=store, upload_dir=str(tmp_path / "uploads"), api_key="")
    mirror_client = TestClient(app)
    ingest(mirror_client, "Crack in east wall", title="East wall")
    ingest(mirror_client, "Brickwork completed on plot 4")

    with store._connect() as conn:
        rows = conn.execute("SELECT * FROM daily_logs").fetchall()
    assert len(rows) == 1  # one row per project+date
    log = dict(rows[0])
    assert "Crack in east wall" in log["raw_transcript"]
    assert "Brickwork completed" in log["raw_transcript"]  # appended
    assert log["formatted_english_summary"] == "East wall"
    assert log["original_language"] == "en"


# ---------------------------------------------------------------------------
# Supabase-mode UUID validation (SQLite store with the Supabase flag on)
# ---------------------------------------------------------------------------

class FakeSupabaseStore(SQLiteStore):
    requires_uuid_project_id = True


@pytest.fixture()
def supabase_mode_client(tmp_path):
    store = FakeSupabaseStore(str(tmp_path / "sb.db"))
    app = create_app(store=store, upload_dir=str(tmp_path / "uploads"), api_key="")
    return TestClient(app)


def test_supabase_mode_rejects_non_uuid_project_id(supabase_mode_client):
    res = ingest(supabase_mode_client, "Crack in east wall", project_id="proj_heathfield")
    assert res.status_code == 422
    assert "UUID" in res.json()["detail"]

    diary = supabase_mode_client.get("/projects/proj_heathfield/diary")
    assert diary.status_code == 422

    snag = supabase_mode_client.post(
        "/snags", json={"project_id": "not-a-uuid", "description": "Cracked tile"}
    )
    assert snag.status_code == 422


def test_supabase_mode_accepts_uuid_project(supabase_mode_client):
    user_id = str(uuid.uuid4())
    created = supabase_mode_client.post(
        "/projects", json={"project_name": "UUID Project", "user_id": user_id}
    )
    assert created.status_code == 201
    pid = created.json()["id"]

    res = ingest(supabase_mode_client, "Crack in east wall", project_id=pid, user_id=user_id)
    assert res.status_code == 200
    assert res.json()["category"] == "defect"


def test_supabase_mode_project_requires_uuid_user(supabase_mode_client):
    missing = supabase_mode_client.post("/projects", json={"project_name": "No User"})
    assert missing.status_code == 422

    bad = supabase_mode_client.post(
        "/projects", json={"project_name": "Bad User", "user_id": "usr_mario"}
    )
    assert bad.status_code == 422
    assert "UUID" in bad.json()["detail"]


# ---------------------------------------------------------------------------
# v1.1 — snag workflow, photos, variations, export, summary, search, guards
# ---------------------------------------------------------------------------

def _make_snag(client, **overrides):
    body = {
        "project_id": "proj_heathfield",
        "description": "Crack in east wall near window 3",
        "plot_or_location": "Plot 4, east elevation",
        "trade_assigned": "brickwork",
        "severity": "high",
    }
    body.update(overrides)
    res = client.post("/snags", json=body)
    assert res.status_code == 201
    return res.json()


def test_snag_workflow_transitions(client):
    snag = _make_snag(client)
    assert snag["status"] == "open"
    for status in ("in_progress", "ready_for_inspection", "closed"):
        res = client.patch(f"/snags/{snag['id']}", json={"status": status})
        assert res.status_code == 200
        assert res.json()["status"] == status
    got = client.get(f"/snags/{snag['id']}")
    assert got.status_code == 200
    assert got.json()["status"] == "closed"


def test_snag_update_validation_and_404(client):
    snag = _make_snag(client)
    bad = client.patch(f"/snags/{snag['id']}", json={"status": "banana"})
    assert bad.status_code == 422
    bad_sev = client.patch(f"/snags/{snag['id']}", json={"severity": "spicy"})
    assert bad_sev.status_code == 422
    empty = client.patch(f"/snags/{snag['id']}", json={})
    assert empty.status_code == 422
    missing = client.patch("/snags/does-not-exist", json={"status": "closed"})
    assert missing.status_code == 404
    bad_create = client.post(
        "/snags",
        json={"project_id": "p", "description": "x", "severity": "spicy"},
    )
    assert bad_create.status_code == 422


def test_snag_photo_upload(client):
    snag = _make_snag(client)
    files = {"file": ("after.jpg", b"\xff\xd8\xff fixed", "image/jpeg")}
    res = client.post(f"/snags/{snag['id']}/photos", files=files)
    assert res.status_code == 201
    body = res.json()
    assert body["photo"]["filename"] == "after.jpg"
    assert body["snag"]["media_url"] == body["photo"]["storage_path"]
    missing = client.post("/snags/nope/photos", files=files)
    assert missing.status_code == 404


def test_snag_list_filters(client):
    _make_snag(client)
    _make_snag(client, trade_assigned="joinery", severity="low",
               description="Door scratched")
    by_trade = client.get("/projects/proj_heathfield/snags?trade_assigned=joinery")
    assert by_trade.json()["total"] == 1
    by_sev = client.get("/projects/proj_heathfield/snags?severity=high")
    assert by_sev.json()["total"] == 1
    bad = client.get("/projects/proj_heathfield/snags?status=banana")
    assert bad.status_code == 422


def test_variation_lifecycle_and_totals(client):
    res = client.post(
        "/variations",
        json={
            "project_id": "proj_heathfield",
            "title": "Extra drainage run, rear garden",
            "description": "Instructed by architect on site walk",
            "delay_hours": 6.5,
            "cost_impact_flag": True,
            "estimated_cost": 1450.00,
        },
    )
    assert res.status_code == 201
    variation = res.json()
    assert variation["status"] == "draft"
    assert variation["cost_impact_flag"] is True

    moved = client.patch(
        f"/variations/{variation['id']}", json={"status": "submitted"}
    )
    assert moved.status_code == 200
    assert moved.json()["status"] == "submitted"

    listing = client.get("/projects/proj_heathfield/variations")
    assert listing.json()["total"] == 1
    assert listing.json()["estimated_cost_total"] == 1450.00
    assert listing.json()["delay_hours_total"] == 6.5

    negative = client.post(
        "/variations",
        json={"project_id": "p", "title": "x", "estimated_cost": -5},
    )
    assert negative.status_code == 422
    bad_status = client.patch(
        f"/variations/{variation['id']}", json={"status": "banana"}
    )
    assert bad_status.status_code == 422


def test_search_and_pagination_fields(client):
    ingest(client, "Crack in east wall near window 3", title="East wall")
    ingest(client, "Brickwork completed on plot 4")
    found = client.get("/ingest?q=crack")
    assert found.json()["total"] == 1
    assert found.json()["items"][0]["title"] == "East wall"
    assert found.json()["has_more"] is False
    page = client.get("/ingest?limit=1")
    assert page.json()["has_more"] is True
    assert page.json()["next_offset"] == 1


def test_diary_export_markdown_and_csv(client):
    ingest(client, "Crack in east wall near window 3", title="East wall")
    ingest(client, "Heavy rain, drainage blocked, work delayed")
    _make_snag(client)
    today = client.get("/projects/proj_heathfield/diary").json()["date"]

    md = client.get(
        f"/projects/proj_heathfield/diary/export?from={today}&to={today}&format=md"
    )
    assert md.status_code == 200
    assert "Site diary evidence pack" in md.text
    assert "Crack in east wall" in md.text
    assert "Snags raised in period" in md.text
    assert "attachment" in md.headers["content-disposition"]

    csv_res = client.get(
        f"/projects/proj_heathfield/diary/export?from={today}&to={today}&format=csv"
    )
    assert csv_res.status_code == 200
    lines = csv_res.text.strip().splitlines()
    assert lines[0].startswith("date,time_utc,category")
    assert len(lines) == 3  # header + 2 entries

    bad_range = client.get(
        "/projects/proj_heathfield/diary/export?from=2026-12-10&to=2026-12-01"
    )
    assert bad_range.status_code == 422
    bad_format = client.get(
        f"/projects/proj_heathfield/diary/export?from={today}&to={today}&format=pdf"
    )
    assert bad_format.status_code == 422


def test_project_summary(client):
    ingest(client, "Scaffold not secured, fall hazard")
    ingest(client, "Work delayed by late delivery")
    snag = _make_snag(client)
    client.patch(f"/snags/{snag['id']}", json={"status": "closed"})
    _make_snag(client, severity="low", trade_assigned="joinery")
    client.post(
        "/variations",
        json={"project_id": "proj_heathfield", "title": "Extra run",
              "delay_hours": 4, "estimated_cost": 900, "cost_impact_flag": True},
    )
    res = client.get("/projects/proj_heathfield/summary")
    assert res.status_code == 200
    body = res.json()
    assert body["diary"]["entries"] == 2
    assert body["diary"]["safety_entries"] == 1
    assert body["diary"]["delay_mentions"] == 1
    assert body["snags"]["total"] == 2
    assert body["snags"]["open"] == 1
    assert body["snags"]["closed"] == 1
    assert body["snags"]["open_by_severity"]["low"] == 1
    assert body["snags"]["open_by_trade"]["joinery"] == 1
    assert body["variations"]["estimated_cost_total"] == 900
    assert body["variations"]["delay_hours_total"] == 4


def test_upload_guards(client):
    # Wrong content type -> 415
    files = {"file": ("evil.exe", b"MZ fake", "application/x-msdownload")}
    res = client.post(
        "/ingest",
        data={"user_id": "u", "project_id": "p", "raw_text": "Crack in wall"},
        files=files,
    )
    assert res.status_code == 415
    # Oversized note text -> 422
    long_text = ingest(client, "x" * 10_001)
    assert long_text.status_code == 422


def test_upload_too_large(client, monkeypatch):
    monkeypatch.setenv("SITESHIELD_MAX_UPLOAD_MB", "0.000001")
    files = {"file": ("big.jpg", b"x" * 5000, "image/jpeg")}
    res = client.post(
        "/ingest",
        data={"user_id": "u", "project_id": "p", "raw_text": "Crack in wall"},
        files=files,
    )
    assert res.status_code == 413


def test_request_id_header(client):
    res = client.get("/")
    assert res.headers.get("x-request-id")
    echoed = client.get("/", headers={"X-Request-ID": "trace-me-123"})
    assert echoed.headers["x-request-id"] == "trace-me-123"
