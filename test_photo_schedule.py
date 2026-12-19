import base64, json
from fastapi.testclient import TestClient
import ai_router, main
from main import create_app
from ai_router import AIRouter, Provider

def data_url(raw=b"\xff\xd8\xff"+b"x"*200, mime="image/jpeg"):
    return f"data:{mime};base64," + base64.b64encode(raw).decode()

IMG = data_url()
RESULT = {"items": [
    {"photo_index": 0, "room": "Kitchen",
     "works_required": "Strip out existing kitchen units and wall tiles",
     "condition_note": "Units dated; tiles cracked around hob"},
    {"photo_index": 1, "room": "Bedroom 2",
     "works_required": "Make good plaster to window reveals",
     "condition_note": "Walls stripped back to blockwork"},
]}

def client(tmp_path, monkeypatch, payload=None):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(ai_router, "_call_gemini_vision",
                        lambda *a, **k: json.dumps(payload if payload is not None else RESULT))
    prov = Provider("gemini", "GEMINI_API_KEY", "GEMINI_MODEL",
                    "gemini-2.5-flash", lambda *a: "{}")
    app = create_app(db_path=str(tmp_path/"t.db"), upload_dir=str(tmp_path/"u"),
                     api_key="secret",
                     ai_router=AIRouter(providers=[prov], retry_backoff_seconds=0))
    return TestClient(app)

def test_photo_schedule_ok(tmp_path, monkeypatch):
    c = client(tmp_path, monkeypatch)
    r = c.post("/api/v1/photo-schedule", headers={"X-API-Key": "secret"},
               json={"project_name": "P", "photos": [IMG, IMG]})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["photo_count"] == 2
    assert d["missing_photo_indexes"] == []
    assert len(d["items"]) == 2
    first = d["items"][0]
    # Grouping fields present per photo.
    assert first["photo_index"] == 0
    assert first["room"] == "Kitchen"
    assert first["works_required"]
    assert first["condition_note"]
    assert d["items"][1]["room"] == "Bedroom 2"

def test_photo_schedule_missing_index_flagged_not_invented(tmp_path, monkeypatch):
    partial = {"items": [RESULT["items"][0]]}  # model only answered photo 0
    c = client(tmp_path, monkeypatch, payload=partial)
    r = c.post("/api/v1/photo-schedule", headers={"X-API-Key": "secret"},
               json={"photos": [IMG, IMG]})
    assert r.status_code == 200, r.text
    d = r.json()
    assert [it["photo_index"] for it in d["items"]] == [0]
    assert d["missing_photo_indexes"] == [1]
    assert d["photo_count"] == 2

def test_photo_schedule_auth_and_validation(tmp_path, monkeypatch):
    c = client(tmp_path, monkeypatch)
    # No API key -> 401.
    assert c.post("/api/v1/photo-schedule",
                  json={"photos": [IMG]}).status_code == 401
    # Empty batch -> 422.
    assert c.post("/api/v1/photo-schedule", headers={"X-API-Key": "secret"},
                  json={"photos": []}).status_code == 422
    # 21 photos -> 422 (cap 20).
    assert c.post("/api/v1/photo-schedule", headers={"X-API-Key": "secret"},
                  json={"photos": [IMG] * 21}).status_code == 422
    # Not a data URL -> 422.
    assert c.post("/api/v1/photo-schedule", headers={"X-API-Key": "secret"},
                  json={"photos": ["aGVsbG8="]}).status_code == 422
    # Unsupported image type -> 422.
    assert c.post("/api/v1/photo-schedule", headers={"X-API-Key": "secret"},
                  json={"photos": [data_url(mime="image/gif")]}).status_code == 422
    # Data URL with corrupt base64 -> 422.
    assert c.post("/api/v1/photo-schedule", headers={"X-API-Key": "secret"},
                  json={"photos": ["data:image/jpeg;base64,!!!not-base64!!!"]}
                  ).status_code == 422
