import base64, json
from fastapi.testclient import TestClient
import ai_router, main
from main import create_app
from ai_router import AIRouter, Provider

IMG={"mime_type":"image/jpeg","data_base64":base64.b64encode(b"\xff\xd8\xff"+b"x"*200).decode()}
RESULT={"achievements":["Blockwork visibly advanced"],"problems":["Mortar droppings visible"],"quality_praise":["Neat, plumb blockwork courses visible"],"safety_observations":[],"progress_summary":"Blockwork advanced.","diary_entry_text":"15 Dec: blockwork advanced; snag noted.","confidence":0.8,"uncertainties":["Same viewpoint not confirmed"]}

def client(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY","test-key")
    monkeypatch.setattr(ai_router,"_call_gemini_vision",lambda *a,**k: json.dumps(RESULT))
    prov=Provider("gemini","GEMINI_API_KEY","GEMINI_MODEL","gemini-2.5-flash",lambda *a: "{}")
    app=create_app(db_path=str(tmp_path/"t.db"),upload_dir=str(tmp_path/"u"),api_key="secret",ai_router=AIRouter(providers=[prov],retry_backoff_seconds=0))
    return TestClient(app)

def test_photo_diary_ok(tmp_path,monkeypatch):
    c=client(tmp_path,monkeypatch)
    r=c.post("/api/v1/photo-diary",headers={"X-API-Key":"secret"},json={"project_name":"P","contract_type":"NEC4_ECC","date":"2026-12-15","today_photos":[IMG],"previous_photos":[IMG]})
    assert r.status_code==200, r.text
    d=r.json(); assert d["photo_diary"]["achievements"]; assert d["today_count"]==1 and d["previous_count"]==1

def test_photo_diary_auth_and_validation(tmp_path,monkeypatch):
    c=client(tmp_path,monkeypatch)
    assert c.post("/api/v1/photo-diary",json={"project_name":"P","date":"2026-12-15","today_photos":[IMG]}).status_code==401
    bad=dict(IMG,mime_type="image/gif")
    assert c.post("/api/v1/photo-diary",headers={"X-API-Key":"secret"},json={"project_name":"P","date":"2026-12-15","today_photos":[bad]}).status_code==422
    assert c.post("/api/v1/photo-diary",headers={"X-API-Key":"secret"},json={"project_name":"P","date":"2026-12-15","today_photos":[]}).status_code==422
