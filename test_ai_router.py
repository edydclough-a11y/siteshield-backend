"""AI routing chain tests — mocked providers, no network.

Run:  pytest -q test_ai_router.py
Covers fallback order, retry-then-fallthrough, invalid-JSON and
schema-failure fallthrough, no-keys error, and the
POST /ai/structure-diary endpoint (auth + happy path + 503).
"""

import json

import pytest
from fastapi.testclient import TestClient

from ai_router import (
    AIRouter,
    AllAIProvidersFailed,
    DiaryEntry,
    NoAIProviderConfigured,
    Provider,
    ProviderError,
    RamsAudit,
    VariationRecord,
)
from main import create_app

VALID_DIARY = {
    "title": "MVHR duct clash, ceiling void",
    "summary_en": "Duct run clashes with downlight positions; re-route agreed.",
    "category": "defect",
    "location_on_site": "First floor ceiling void",
    "trade_or_contractor": "Flame Mechanical",
    "action_required": "Re-route duct before ceiling close-up",
    "action_owner": "Flame Mechanical",
    "due_hint": "before Friday",
    "safety_flag": False,
    "confidence": 0.9,
}


def make_provider(name, behaviour, monkeypatch, key="test-key"):
    """behaviour: str to return, Exception to raise, or list of those per call."""
    calls = {"count": 0}

    def call(api_key, model, system, user, timeout):
        calls["count"] += 1
        outcome = behaviour
        if isinstance(behaviour, list):
            outcome = behaviour[min(calls["count"] - 1, len(behaviour) - 1)]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    env_var = f"{name.upper()}_API_KEY"
    if key is None:
        monkeypatch.delenv(env_var, raising=False)
    else:
        monkeypatch.setenv(env_var, key)
    provider = Provider(
        name=name,
        env_var=env_var,
        model_env_var=f"{name.upper()}_MODEL",
        default_model=f"{name}-model",
        call=call,
    )
    provider.calls = calls  # type: ignore[attr-defined]
    return provider


def router_with(providers):
    return AIRouter(providers=providers, retry_backoff_seconds=0)


# --------------------------------------------------------------------------
# Chain behaviour
# --------------------------------------------------------------------------

def test_first_provider_wins(monkeypatch):
    gemini = make_provider("gemini", json.dumps(VALID_DIARY), monkeypatch)
    groq = make_provider("groq", json.dumps(VALID_DIARY), monkeypatch)
    result = router_with([gemini, groq]).structure_diary("duct clash upstairs")
    assert result.provider == "gemini"
    assert result.data.category.value == "defect"
    assert groq.calls["count"] == 0
    assert result.latency_ms >= 0


def test_fallback_order_on_provider_error(monkeypatch):
    gemini = make_provider("gemini", ProviderError("rate limited (HTTP 429)"), monkeypatch)
    groq = make_provider("groq", ProviderError("HTTP 503"), monkeypatch)
    openrouter = make_provider("openrouter", json.dumps(VALID_DIARY), monkeypatch)
    result = router_with([gemini, groq, openrouter]).structure_diary("note")
    assert result.provider == "openrouter"
    # each failing provider: initial try + one retry, then fall through
    assert gemini.calls["count"] == 2
    assert groq.calls["count"] == 2
    assert result.attempts == [
        "gemini#1", "gemini#2", "groq#1", "groq#2", "openrouter#1",
    ]


def test_retry_recovers_same_provider(monkeypatch):
    gemini = make_provider(
        "gemini",
        [ProviderError("timeout after 30s"), json.dumps(VALID_DIARY)],
        monkeypatch,
    )
    result = router_with([gemini]).structure_diary("note")
    assert result.provider == "gemini"
    assert gemini.calls["count"] == 2


def test_invalid_json_falls_through(monkeypatch):
    gemini = make_provider("gemini", "Sorry, here is your diary entry!", monkeypatch)
    groq = make_provider("groq", json.dumps(VALID_DIARY), monkeypatch)
    result = router_with([gemini, groq]).structure_diary("note")
    assert result.provider == "groq"


def test_schema_failure_falls_through(monkeypatch):
    bad = dict(VALID_DIARY, category="not-a-category", extra_field="nope")
    gemini = make_provider("gemini", json.dumps(bad), monkeypatch)
    groq = make_provider("groq", json.dumps(VALID_DIARY), monkeypatch)
    result = router_with([gemini, groq]).structure_diary("note")
    assert result.provider == "groq"
    assert gemini.calls["count"] == 2


def test_fenced_json_tolerated(monkeypatch):
    gemini = make_provider(
        "gemini", "```json\n" + json.dumps(VALID_DIARY) + "\n```", monkeypatch
    )
    result = router_with([gemini]).structure_diary("note")
    assert result.data.title.startswith("MVHR")


def test_unconfigured_providers_skipped(monkeypatch):
    gemini = make_provider("gemini", json.dumps(VALID_DIARY), monkeypatch, key=None)
    groq = make_provider("groq", json.dumps(VALID_DIARY), monkeypatch)
    result = router_with([gemini, groq]).structure_diary("note")
    assert result.provider == "groq"
    assert gemini.calls["count"] == 0


def test_no_keys_raises_typed_error(monkeypatch):
    providers = [
        make_provider(name, "{}", monkeypatch, key=None)
        for name in ("gemini", "groq", "openrouter")
    ]
    with pytest.raises(NoAIProviderConfigured) as excinfo:
        router_with(providers).structure_diary("note")
    assert excinfo.value.missing_env_vars == [
        "GEMINI_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY",
    ]


def test_all_providers_fail_raises_with_reasons(monkeypatch):
    gemini = make_provider("gemini", ProviderError("HTTP 500"), monkeypatch)
    groq = make_provider("groq", "not json", monkeypatch)
    with pytest.raises(AllAIProvidersFailed) as excinfo:
        router_with([gemini, groq]).structure_diary("note")
    assert set(excinfo.value.failures) == {"gemini", "groq"}
    assert "invalid JSON" in excinfo.value.failures["groq"]


def test_variation_and_rams_schemas(monkeypatch):
    variation = {
        "title": "Additional duct re-route",
        "description": "Re-route MVHR duct around downlights per instruction.",
        "instructed_by": "Mesh Consultants",
        "instruction_reference": "V01",
        "contract_form": "JCT",
        "contractual_reference": "Relevant Matter — JCT SBC/Q 2016 cl. 4.21",
        "delay_hours": 4.0,
        "estimated_cost_gbp": 640.0,
        "evidence_notes": ["Photos 12 Dec"],
        "confidence": 0.85,
    }
    rams = {
        "approval_status": "APPROVED_WITH_COMMENTS",
        "overall_score": 72,
        "cdm_2015_compliant": True,
        "summary": "Workable RAMS; PPE standards and rescue plan need detail.",
        "gaps": [{
            "category": "PPE",
            "severity": "MAJOR",
            "issue": "Gloves specified without EN388 rating",
            "required_amendment": "Specify EN388 4543 gloves for steel handling",
        }],
        "rejection_email_draft": "Conditional approval subject to closing the PPE gap.",
    }
    gemini = make_provider(
        "gemini", [json.dumps(variation), json.dumps(rams)], monkeypatch
    )
    router = router_with([gemini])
    v = router.structure_variation("note")
    assert isinstance(v.data, VariationRecord)
    assert "4.21" in (v.data.contractual_reference or "")
    r = router.audit_rams("Heathfield House", "Flame Mechanical",
                          "Ceiling void duct installation", "rams text")
    assert isinstance(r.data, RamsAudit)
    assert r.data.approval_status.value == "APPROVED_WITH_COMMENTS"
    assert r.data.gaps[0].category.value == "PPE"
    assert r.data.gaps[0].severity.value == "MAJOR"


def test_diary_schema_rejects_extra_fields():
    with pytest.raises(Exception):
        DiaryEntry.model_validate(dict(VALID_DIARY, invented="field"))


# --------------------------------------------------------------------------
# Endpoint
# --------------------------------------------------------------------------

def make_client(tmp_path, monkeypatch, providers):
    app = create_app(
        db_path=str(tmp_path / "test.db"),
        upload_dir=str(tmp_path / "uploads"),
        api_key="test-api-key",
        ai_router=router_with(providers),
    )
    return TestClient(app)


def test_endpoint_happy_path(tmp_path, monkeypatch):
    gemini = make_provider("gemini", json.dumps(VALID_DIARY), monkeypatch)
    client = make_client(tmp_path, monkeypatch, [gemini])
    resp = client.post(
        "/ai/structure-diary",
        json={"transcript": "duct clash in ceiling void", "language": "ro"},
        headers={"X-API-Key": "test-api-key"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["provider"] == "gemini"
    assert body["diary_entry"]["category"] == "defect"
    assert "latency_ms" in body


def test_endpoint_requires_api_key(tmp_path, monkeypatch):
    gemini = make_provider("gemini", json.dumps(VALID_DIARY), monkeypatch)
    client = make_client(tmp_path, monkeypatch, [gemini])
    resp = client.post("/ai/structure-diary", json={"transcript": "note"})
    assert resp.status_code == 401
    assert gemini.calls["count"] == 0


def test_endpoint_no_keys_503(tmp_path, monkeypatch):
    providers = [
        make_provider(name, "{}", monkeypatch, key=None)
        for name in ("gemini", "groq", "openrouter")
    ]
    client = make_client(tmp_path, monkeypatch, providers)
    resp = client.post(
        "/ai/structure-diary",
        json={"transcript": "note"},
        headers={"X-API-Key": "test-api-key"},
    )
    assert resp.status_code == 503
    detail = resp.json()["detail"]
    assert detail["error"] == "ai_not_configured"
    assert "GEMINI_API_KEY" in detail["missing_env_vars"]


def test_endpoint_all_fail_502(tmp_path, monkeypatch):
    gemini = make_provider("gemini", ProviderError("HTTP 500"), monkeypatch)
    client = make_client(tmp_path, monkeypatch, [gemini])
    resp = client.post(
        "/ai/structure-diary",
        json={"transcript": "note"},
        headers={"X-API-Key": "test-api-key"},
    )
    assert resp.status_code == 502
    assert resp.json()["detail"]["error"] == "ai_providers_failed"


# --------------------------------------------------------------------------
# POST /api/v1/process-log (Mario reference integration, 2026-12-13)
# --------------------------------------------------------------------------

VALID_ENTRY = {
    "cleaned_english_entry": (
        "Eight operatives on site. Architect's revised drawing issued late; "
        "ceiling works stood down for two hours pending instruction."
    ),
    "labour_count": 8,
    "weather_delay_hours": 0.0,
    "is_variation_trigger": True,
    "contract_clause_ref": "JCT DB 2016 cl. 2.29.2 — late instruction",
    "commercial_notice_draft": (
        "We give notice that late issue of drawings has delayed the works "
        "and reserve our position on time and loss and/or expense."
    ),
}

VOICE_BODY = {
    "project_name": "Heathfield House",
    "contract_type": "JCT_DB",
    "raw_transcript": "eight lads on site, drawings came late, ceiling gang stood down two hours",
}


def test_process_log_happy_path_variation_fields(tmp_path, monkeypatch):
    seen = {}

    def call(api_key, model, system, user, timeout):
        seen["system"] = system
        seen["user"] = user
        return json.dumps(VALID_ENTRY)

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    gemini = Provider(
        name="gemini", env_var="GEMINI_API_KEY",
        model_env_var="GEMINI_MODEL", default_model="gemini-2.5-flash",
        call=call,
    )
    client = make_client(tmp_path, monkeypatch, [gemini])
    resp = client.post(
        "/api/v1/process-log", json=VOICE_BODY,
        headers={"X-API-Key": "test-api-key"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["provider"] == "gemini"
    entry = body["entry"]
    assert entry["is_variation_trigger"] is True
    assert entry["labour_count"] == 8
    assert "2.29" in entry["contract_clause_ref"]
    assert entry["commercial_notice_draft"]
    # Mario's system prompt verbatim + schema appended for enforcement
    assert seen["system"].startswith(
        "You are a UK Senior Commercial Manager & Quantity Surveyor."
    )
    assert "is_variation_trigger = true" in seen["system"]
    assert "cleaned_english_entry" in seen["system"]  # JSON Schema appended
    assert seen["user"].startswith("Project: Heathfield House | Contract: JCT_DB")


def test_process_log_defaults_and_no_variation(tmp_path, monkeypatch):
    minimal = {
        "cleaned_english_entry": "General progress, no issues.",
        "is_variation_trigger": False,
    }
    gemini = make_provider("gemini", json.dumps(minimal), monkeypatch)
    client = make_client(tmp_path, monkeypatch, [gemini])
    resp = client.post(
        "/api/v1/process-log",
        json={"project_name": "Tippacott", "raw_transcript": "all good today"},
        headers={"X-API-Key": "test-api-key"},
    )
    assert resp.status_code == 200
    entry = resp.json()["entry"]
    assert entry["labour_count"] == 0
    assert entry["weather_delay_hours"] == 0.0
    assert entry["contract_clause_ref"] is None
    assert entry["commercial_notice_draft"] is None


def test_process_log_fallback_to_groq(tmp_path, monkeypatch):
    gemini = make_provider("gemini", ProviderError("HTTP 503"), monkeypatch)
    groq = make_provider("groq", json.dumps(VALID_ENTRY), monkeypatch)
    client = make_client(tmp_path, monkeypatch, [gemini, groq])
    resp = client.post(
        "/api/v1/process-log", json=VOICE_BODY,
        headers={"X-API-Key": "test-api-key"},
    )
    assert resp.status_code == 200
    assert resp.json()["provider"] == "groq"
    assert gemini.calls["count"] == 2  # try + retry, then fall through


def test_process_log_schema_failure_falls_through(tmp_path, monkeypatch):
    bad = dict(VALID_ENTRY, invented_field="nope")
    gemini = make_provider("gemini", json.dumps(bad), monkeypatch)
    groq = make_provider("groq", json.dumps(VALID_ENTRY), monkeypatch)
    client = make_client(tmp_path, monkeypatch, [gemini, groq])
    resp = client.post(
        "/api/v1/process-log", json=VOICE_BODY,
        headers={"X-API-Key": "test-api-key"},
    )
    assert resp.status_code == 200
    assert resp.json()["provider"] == "groq"


def test_process_log_requires_api_key(tmp_path, monkeypatch):
    gemini = make_provider("gemini", json.dumps(VALID_ENTRY), monkeypatch)
    client = make_client(tmp_path, monkeypatch, [gemini])
    resp = client.post("/api/v1/process-log", json=VOICE_BODY)
    assert resp.status_code == 401
    assert gemini.calls["count"] == 0


def test_process_log_no_providers_503(tmp_path, monkeypatch):
    providers = [
        make_provider(name, "{}", monkeypatch, key=None)
        for name in ("gemini", "groq", "openrouter")
    ]
    client = make_client(tmp_path, monkeypatch, providers)
    resp = client.post(
        "/api/v1/process-log", json=VOICE_BODY,
        headers={"X-API-Key": "test-api-key"},
    )
    assert resp.status_code == 503
    detail = resp.json()["detail"]
    assert detail["error"] == "ai_not_configured"
    assert detail["missing_env_vars"] == [
        "GEMINI_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY",
    ]


# --------------------------------------------------------------------------
# Regression: live public RAMS audit 500 (2026-12-15)
# Root cause: Dockerfile copied only main.py, so ai_router.py was absent
# from the deployed image; lazy import -> ModuleNotFoundError -> bare 500
# on every AI route while /health stayed green. These tests pin both the
# packaging fix and the graceful-degradation hardening around it.
# --------------------------------------------------------------------------

def test_dockerfile_ships_ai_router():
    from pathlib import Path

    dockerfile = (Path(__file__).parent / "Dockerfile").read_text()
    copy_lines = [
        line for line in dockerfile.splitlines()
        if line.strip().upper().startswith("COPY")
    ]
    shipped = " ".join(copy_lines)
    assert "main.py" in shipped
    assert "ai_router.py" in shipped, (
        "Dockerfile must COPY ai_router.py or every AI endpoint 500s "
        "with ModuleNotFoundError in the deployed image"
    )


def test_unexpected_provider_exception_falls_through(monkeypatch):
    # Non-ProviderError failures (bad key encoding, odd SDK/httpx error)
    # must fall through the chain, not crash the request.
    gemini = make_provider(
        "gemini", UnicodeEncodeError("ascii", "x", 0, 1, "bad key"),
        monkeypatch,
    )
    groq = make_provider("groq", json.dumps(VALID_DIARY), monkeypatch)
    result = router_with([gemini, groq]).structure_diary("note")
    assert result.provider == "groq"
    assert gemini.calls["count"] == 2


def test_non_text_provider_response_falls_through(monkeypatch):
    # Null/list content (refusal, tool call, thought-only part).
    gemini = make_provider("gemini", None, monkeypatch)
    groq = make_provider("groq", json.dumps(VALID_DIARY), monkeypatch)
    result = router_with([gemini, groq]).structure_diary("note")
    assert result.provider == "groq"


def test_all_providers_unexpected_error_is_typed_and_redacted(monkeypatch):
    secret = "supersecretkey123"
    gemini = make_provider(
        "gemini", RuntimeError(f"boom with {secret} inside"),
        monkeypatch, key=secret,
    )
    with pytest.raises(AllAIProvidersFailed) as excinfo:
        router_with([gemini]).structure_diary("note")
    failure = excinfo.value.failures["gemini"]
    assert "RuntimeError" in failure
    assert secret not in failure


def test_public_audit_unexpected_ai_error_is_typed_502_not_500(
    tmp_path, monkeypatch
):
    gemini = make_provider("gemini", RuntimeError("kaboom"), monkeypatch)
    client = make_client(tmp_path, monkeypatch, [gemini])
    resp = client.post(
        "/api/v1/public/audit-rams",
        json={
            "project_name": "Heathfield House",
            "contractor_name": "SteelCo Ltd",
            "activity_title": "Structural steel erection",
            "rams_text": "Erect steel with mobile crane; PPE hard hat.",
            "email": "lead@example.com",
        },
    )
    assert resp.status_code == 502
    detail = resp.json()["detail"]
    assert detail["error"] == "ai_providers_failed"
    assert "RuntimeError" in detail["failures"]["gemini"]


def test_provider_http_error_detail_is_surfaced_and_redacted(monkeypatch):
    # A 502 body should say *why* the provider rejected the call (bad key,
    # quota, model) without ever echoing the key itself.
    import ai_router

    class FakeResponse:
        status_code = 400
        text = '{"error": {"message": "API key not valid: supersecretkey123"}}'

        def json(self):
            return {}

    monkeypatch.setattr(
        ai_router.httpx, "post", lambda *a, **k: FakeResponse()
    )
    with pytest.raises(ProviderError) as excinfo:
        ai_router._post_json(
            "https://example.invalid/v1",
            {"x-goog-api-key": "supersecretkey123"},
            {},
            timeout=1.0,
        )
    message = str(excinfo.value)
    assert message.startswith("HTTP 400")
    assert "API key not valid" in message
    assert "supersecretkey123" not in message


def test_default_gemini_model_is_current(monkeypatch):
    # gemini-2.5-flash 404s for new users (live 2026-12-15); the chain
    # default must be the model Google directed us to.
    from ai_router import default_providers

    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    gemini = [p for p in default_providers() if p.name == "gemini"][0]
    assert gemini.model == "gemini-3.5-flash-lite"
