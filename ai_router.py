"""
SiteShield AI routing chain — multi-provider fallback with strict schemas.

Directive (Mario, 2026-12-13): Gemini Flash -> Groq Llama-3.3-70B ->
OpenRouter free tier, strict Pydantic JSON schema enforcement, zero-cost
by default. Keys come from the environment only:

    GEMINI_API_KEY       Google AI Studio (free tier)
    GROQ_API_KEY         Groq console (free tier)
    OPENROUTER_API_KEY   OpenRouter (free models)

Optional model overrides: GEMINI_MODEL, GROQ_MODEL, OPENROUTER_MODEL.

Behaviour:
  - Providers are tried in chain order, skipping any without a key.
  - Each provider gets one retry on transient failure (timeout, 429, 5xx,
    network error), then the chain falls through to the next provider.
  - Invalid JSON or a response that fails Pydantic schema validation also
    falls through — a malformed answer is never returned to the caller.
  - If no provider key is configured, raises NoAIProviderConfigured
    listing the missing env vars. If every configured provider fails,
    raises AllAIProvidersFailed with per-provider reasons.
  - Returns the validated model plus which provider answered and latency.

Contractual precision (directive rule 2): variation outputs carry explicit
JCT (Relevant Event / Relevant Matter) or NEC4 (Compensation Event,
Clause 60.1) reference fields.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Generic, Optional, TypeVar

import httpx
from pydantic import BaseModel, Field, ValidationError, model_validator

logger = logging.getLogger("siteshield.ai_router")

DEFAULT_TIMEOUT_SECONDS = 30.0
RETRY_BACKOFF_SECONDS = 0.5


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------

class AIRouterError(Exception):
    """Base class for AI routing failures."""


class NoAIProviderConfigured(AIRouterError):
    """No provider API key is set in the environment."""

    def __init__(self, missing_env_vars: list[str]) -> None:
        self.missing_env_vars = missing_env_vars
        super().__init__(
            "No AI provider configured. Set at least one of: "
            + ", ".join(missing_env_vars)
        )


class AllAIProvidersFailed(AIRouterError):
    """Every configured provider failed (after its retry)."""

    def __init__(self, failures: dict[str, str]) -> None:
        self.failures = failures
        detail = "; ".join(f"{name}: {reason}" for name, reason in failures.items())
        super().__init__(f"All configured AI providers failed. {detail}")


class ProviderError(AIRouterError):
    """One provider attempt failed; the chain may fall through."""


# --------------------------------------------------------------------------
# Output schemas (strict — extra fields rejected)
# --------------------------------------------------------------------------

class _StrictModel(BaseModel):
    model_config = {"extra": "forbid"}


class DiaryCategory(str, Enum):
    safety = "safety"
    defect = "defect"
    quality = "quality"
    progress = "progress"
    environmental = "environmental"
    general = "general"


class DiaryEntry(_StrictModel):
    """Structured site-diary entry from a raw voice-note transcript."""

    title: str = Field(min_length=1, max_length=160)
    summary_en: str = Field(
        min_length=1,
        description="Clean English summary of the note (translated if needed).",
    )
    category: DiaryCategory
    location_on_site: Optional[str] = None
    trade_or_contractor: Optional[str] = None
    action_required: Optional[str] = None
    action_owner: Optional[str] = None
    due_hint: Optional[str] = Field(
        default=None, description="e.g. 'today', 'before Friday pour' — as stated, not invented."
    )
    safety_flag: bool = False
    confidence: float = Field(ge=0.0, le=1.0)


class ContractForm(str, Enum):
    jct = "JCT"
    nec4 = "NEC4"
    unknown = "unknown"


class VariationRecord(_StrictModel):
    """Variation / daywork record with contractual reference fields."""

    title: str = Field(min_length=1, max_length=160)
    description: str = Field(min_length=1)
    instructed_by: Optional[str] = None
    instruction_reference: Optional[str] = None
    contract_form: ContractForm = ContractForm.unknown
    # JCT: e.g. "Relevant Event — JCT SBC/Q 2016 cl. 2.29.6 (statutory
    # undertaker)" / "Relevant Matter — cl. 4.21". NEC4: e.g.
    # "Compensation Event — NEC4 ECC cl. 60.1(1) (Project Manager
    # instruction)". Null when the note gives no contractual hook.
    contractual_reference: Optional[str] = None
    delay_hours: Optional[float] = Field(default=None, ge=0)
    estimated_cost_gbp: Optional[float] = Field(default=None, ge=0)
    evidence_notes: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0)


class GapCategory(str, Enum):
    cdm_2015 = "CDM 2015"
    ppe = "PPE"
    plant_and_lifting = "Plant & Lifting"
    sequencing = "Sequencing"
    emergency = "Emergency"


class GapSeverity(str, Enum):
    critical = "CRITICAL"
    major = "MAJOR"
    advisory = "ADVISORY"


class ComplianceGap(_StrictModel):
    """One RAMS compliance gap (Mario reference schema, 2026-12-13)."""

    category: GapCategory
    severity: GapSeverity
    issue: str = Field(min_length=1)
    required_amendment: str = Field(min_length=1)


class ApprovalStatus(str, Enum):
    approved = "APPROVED"
    approved_with_comments = "APPROVED_WITH_COMMENTS"
    rejected = "REJECTED"


class RamsAuditResult(_StrictModel):
    """RAMS audit result (Mario reference schema, 2026-12-13)."""

    approval_status: ApprovalStatus
    overall_score: int = Field(ge=0, le=100)
    cdm_2015_compliant: bool
    summary: str = Field(min_length=1)
    gaps: list[ComplianceGap] = Field(default_factory=list)
    rejection_email_draft: Optional[str] = Field(
        default=None,
        description="Firm rejection / conditional-approval email draft; "
        "null only when APPROVED with no comments.",
    )

    @model_validator(mode="after")
    def _critical_gap_forces_rejection(self) -> "RamsAuditResult":
        # Hard rule from the auditor prompt, enforced deterministically:
        # a RAMS with any CRITICAL gap can never be returned as approved,
        # whatever the model said.
        if any(g.severity is GapSeverity.critical for g in self.gaps):
            self.approval_status = ApprovalStatus.rejected
        return self


# Backwards-compatible alias (pre-Sprint-1 name).
RamsAudit = RamsAuditResult


# Mario's RAMS auditor system prompt (2026-12-13 reference).
RAMS_AUDIT_SYSTEM_PROMPT = """You are a UK Tier-1 Principal Contractor Senior Site Manager & Health and Safety Auditor (SMSTS / NEBOSH qualified). Audit the submitted RAMS (Risk Assessment and Method Statement) rigorously before work starts on site.
Audit against: CDM 2015, the Health and Safety at Work etc. Act 1974, the Work at Height Regulations 2005 (WAHR), LOLER 1998, COSHH including silica dust controls with RPE face-fit testing, and HSG47 for underground services (CAT & Genny scan and permit to dig).
Check specifically for: generic boilerplate that is not specific to this activity and site; missing PPE ratings and standards (e.g. EN388 glove ratings, FFP3 with face-fit test for silica, S3 safety footwear); plant and lifting competency (CPCS/NPORS operator cards, lift plan, exclusion zones); a missing emergency rescue plan; and sequencing contradictions within the method statement or against other trades.
Categorise every gap as CDM 2015, PPE, Plant & Lifting, Sequencing or Emergency, with severity CRITICAL, MAJOR or ADVISORY, the issue, and the exact required amendment.
If there is any CRITICAL gap, approval_status MUST be REJECTED. Use APPROVED_WITH_COMMENTS only for MAJOR/ADVISORY gaps that can be closed by amendment, and APPROVED only when the RAMS is fit to work to as written.
Draft a firm rejection or conditional-approval email to the contractor listing the gaps that must be closed before work starts (rejection_email_draft; null only if APPROVED).
Respond ONLY with valid JSON matching the requested schema."""


class StructuredSiteEntry(_StrictModel):
    """Voice-log entry matching site_logs columns (migration 003).

    Mario reference implementation, 2026-12-13. Field names/types mirror
    site_logs: cleaned_english_entry, labour_count, weather_delay_hours,
    is_variation_trigger, contract_clause_ref, commercial_notice_draft.
    (estimated_cost_impact / status are set downstream, not by the model.)
    """

    cleaned_english_entry: str = Field(
        min_length=1,
        description="Professional UK construction site diary entry",
    )
    labour_count: int = Field(default=0, ge=0)
    weather_delay_hours: float = Field(default=0.0, ge=0)
    is_variation_trigger: bool = Field(
        description="True if scope change, delay, or instruction occurred"
    )
    contract_clause_ref: Optional[str] = Field(
        default=None,
        description="Relevant JCT or NEC4 clause if triggered",
    )
    commercial_notice_draft: Optional[str] = Field(
        default=None,
        description="Formal early warning or variation notice text",
    )


# Mario's system prompt, verbatim (2026-12-13 reference implementation).
VOICE_LOG_SYSTEM_PROMPT = """You are a UK Senior Commercial Manager & Quantity Surveyor.
Convert raw site voice transcripts into formal British English construction diary logs.
Analyze for commercial risk: if the transcript mentions late drawings, client instructions,
unforeseen ground conditions, or access delays, flag `is_variation_trigger = true`,
cite the exact JCT or NEC4 clause, and draft a formal contractual notice protecting the contractor's time and money.
Respond ONLY with valid JSON matching the requested schema."""



class PhotoDiaryResult(_StrictModel):
    """Photo-diary comparison (Mario, 2026-12-15). Visible evidence only."""
    achievements: list[str] = Field(default_factory=list)
    problems: list[str] = Field(default_factory=list)
    quality_praise: list[str] = Field(default_factory=list)
    safety_observations: list[str] = Field(default_factory=list)
    progress_summary: str = Field(min_length=1)
    diary_entry_text: str = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=1.0)
    uncertainties: list[str] = Field(default_factory=list)

PHOTO_DIARY_SYSTEM_PROMPT = """You are a UK Senior Site Manager writing an honest photo site diary.
You receive PREVIOUS photos first (labelled), then TODAY photos (labelled).
Compare them and transcribe ONLY realistic, accurate, visibly evidenced change:
- achievements: work visibly completed/advanced since previous photos (or visibly present today if no previous set).
- problems: visible defects, snags, incomplete/damaged work, housekeeping or sequencing issues.
- quality_praise: praise ONLY where workmanship visibly looks well executed (neat, plumb, level, clean, well protected) — say what looks good and why; never praise what you cannot see.
- safety_observations: visible hazards or good practice (edge protection, PPE, access, storage, trailing leads, openings).
- progress_summary: short factual summary. diary_entry_text: formal British English site diary entry for the date/project/contract given; reference JCT Relevant Event/Matter or NEC4 Compensation Event Clause 60.1 ONLY if a visible delay/defect genuinely supports it, otherwise no clause claim.
NEVER invent progress, quantities, trades, labour, weather or completion percentages beyond visible evidence. If photos are unclear, different viewpoints, or change cannot be confirmed, say so in uncertainties and lower confidence. Empty lists are correct when nothing is evidenced.
Respond ONLY with valid JSON matching the requested schema."""


class PhotoScheduleItem(_StrictModel):
    """One photo's schedule-of-works analysis (Mario, 2026-12-19)."""
    photo_index: int = Field(
        ge=0,
        description="Index of the photo this item describes, matching the "
                    "PHOTO index label it was sent with (0-based)",
    )
    room: str = Field(
        min_length=1,
        description="Room or area visible in the photo, e.g. 'Kitchen', "
                    "'Bedroom 2', 'External elevation'; 'Unidentified' "
                    "if it cannot be told from the photo",
    )
    works_required: str = Field(
        min_length=1,
        description="One concise schedule-of-works line describing the "
                    "work the photo shows is needed or in progress, "
                    "based ONLY on visible evidence",
    )
    condition_note: str = Field(
        min_length=1,
        description="Short note on the visible condition in the photo",
    )


class PhotoScheduleResult(_StrictModel):
    """Photo schedule of works: one item per input photo (2026-12-19)."""
    items: list[PhotoScheduleItem] = Field(default_factory=list)

PHOTO_SCHEDULE_SYSTEM_PROMPT = """You are a UK Senior Site Manager building a photo schedule of works.
You receive a batch of site photos, each labelled with its PHOTO index (0-based, e.g. "PHOTO index 0").
For EACH photo return exactly one item:
- photo_index: the index number from that photo's label, exactly as labelled.
- room: the room or area visible — e.g. "Kitchen", "Bedroom 2", "Bathroom", "Hallway", "Landing", "External elevation", "Roof", "Garden". Use "Unidentified" if the room or area cannot be told from the photo.
- works_required: ONE concise schedule-of-works line describing the work this photo shows is needed or in progress (e.g. "Strip out existing kitchen units and wall tiles", "Make good plaster to window reveals"). Base it ONLY on visible evidence — never invent hidden defects, quantities, causes or trades you cannot see.
- condition_note: a short note on visible condition only (e.g. "Walls stripped back to blockwork; debris on floor").
Return one item for every photo index sent — no more, no fewer, no duplicates.
Respond ONLY with valid JSON matching the requested schema."""

SCHEMAS: dict[str, type[BaseModel]] = {
    "diary_entry": DiaryEntry,
    "variation_record": VariationRecord,
    "rams_audit": RamsAuditResult,
    "structured_site_entry": StructuredSiteEntry,
    "photo_diary": PhotoDiaryResult,
    "photo_schedule": PhotoScheduleResult,
}


# --------------------------------------------------------------------------
# Providers
# --------------------------------------------------------------------------

@dataclass
class Provider:
    name: str
    env_var: str
    model_env_var: str
    default_model: str
    # (api_key, model, system_prompt, user_prompt, timeout) -> raw text
    call: Callable[[str, str, str, str, float], str]

    @property
    def api_key(self) -> Optional[str]:
        key = os.environ.get(self.env_var, "").strip()
        return key or None

    @property
    def model(self) -> str:
        return os.environ.get(self.model_env_var, "").strip() or self.default_model


def _safe_reason(exc: BaseException, secret: str = "") -> str:
    """Short, secret-free reason string for logs / typed error bodies."""
    text = " ".join(str(exc).split())[:200]
    if secret and len(secret) > 8:
        text = text.replace(secret, "[redacted]")
    return f"{exc.__class__.__name__}: {text}" if text else exc.__class__.__name__


def _post_json(url: str, headers: dict[str, str], payload: dict[str, Any],
               timeout: float) -> dict[str, Any]:
    try:
        response = httpx.post(url, headers=headers, json=payload, timeout=timeout)
    except httpx.TimeoutException as exc:
        raise ProviderError(f"timeout after {timeout:.0f}s") from exc
    except httpx.HTTPError as exc:
        raise ProviderError(f"network error: {exc.__class__.__name__}") from exc
    except (httpx.InvalidURL, ValueError) as exc:
        # Bad model name in URL, non-ASCII key in a header, etc. These are
        # provider-config failures, not server crashes: fall through.
        raise ProviderError(f"request build error: {_safe_reason(exc)}") from exc
    if response.status_code == 429:
        raise ProviderError("rate limited (HTTP 429)")
    if response.status_code >= 400:
        # Include the provider's own error detail (truncated, header
        # values redacted) so a 502 body is diagnosable without logs.
        detail = " ".join(response.text.split())[:300]
        for value in headers.values():
            if len(value) > 8:
                detail = detail.replace(value, "[redacted]")
                detail = detail.replace(value.removeprefix("Bearer "), "[redacted]")
        raise ProviderError(
            f"HTTP {response.status_code}" + (f": {detail}" if detail else "")
        )
    try:
        return response.json()
    except ValueError as exc:
        raise ProviderError("non-JSON HTTP response") from exc


def _call_gemini(api_key: str, model: str, system: str, user: str,
                 timeout: float) -> str:
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent"
    )
    data = _post_json(
        url,
        {"x-goog-api-key": api_key, "Content-Type": "application/json"},
        {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        },
        timeout,
    )
    try:
        return data["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ProviderError("unexpected Gemini response shape") from exc


def _openai_compatible(url: str) -> Callable[[str, str, str, str, float], str]:
    def call(api_key: str, model: str, system: str, user: str,
             timeout: float) -> str:
        data = _post_json(
            url,
            {"Authorization": f"Bearer {api_key}",
             "Content-Type": "application/json"},
            {
                "model": model,
                "temperature": 0.1,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            },
            timeout,
        )
        try:
            return data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError("unexpected chat-completions response shape") from exc

    return call


def default_providers() -> list[Provider]:
    """The directive chain: Gemini Flash -> Groq Llama-3.3-70B -> OpenRouter free."""
    return [
        Provider(
            name="gemini",
            env_var="GEMINI_API_KEY",
            model_env_var="GEMINI_MODEL",
            # gemini-2.5-flash retired for new users (live 404 on
            # 2026-12-15; Google directed to gemini-3.5-flash-lite).
            # Override any time via GEMINI_MODEL without a deploy.
            default_model="gemini-3.5-flash-lite",
            call=_call_gemini,
        ),
        Provider(
            name="groq",
            env_var="GROQ_API_KEY",
            model_env_var="GROQ_MODEL",
            default_model="llama-3.3-70b-versatile",
            call=_openai_compatible("https://api.groq.com/openai/v1/chat/completions"),
        ),
        Provider(
            name="openrouter",
            env_var="OPENROUTER_API_KEY",
            model_env_var="OPENROUTER_MODEL",
            default_model="meta-llama/llama-3.3-70b-instruct:free",
            call=_openai_compatible("https://openrouter.ai/api/v1/chat/completions"),
        ),
    ]



def _call_gemini_vision(api_key, model, system, user, images, timeout):
    """images: list[(label, mime, base64)] -> raw text. Gemini inline_data."""
    parts=[{"text": user}]
    for label, mime, b64 in images:
        parts.append({"text": label})
        parts.append({"inline_data": {"mime_type": mime, "data": b64}})
    data=_post_json(
        "https://generativelanguage.googleapis.com/v1beta/models/"+model+":generateContent",
        {"x-goog-api-key": api_key, "Content-Type": "application/json"},
        {"systemInstruction": {"parts": [{"text": system}]},
         "contents": [{"role": "user", "parts": parts}],
         "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"}},
        timeout)
    try:
        return data["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ProviderError("unexpected Gemini vision response shape") from exc

# --------------------------------------------------------------------------
# Router
# --------------------------------------------------------------------------

T = TypeVar("T", bound=BaseModel)


@dataclass
class AIRouteResult(Generic[T]):
    data: T
    provider: str
    model: str
    latency_ms: int
    attempts: list[str] = field(default_factory=list)


def _system_prompt(schema: type[BaseModel], task: str) -> str:
    return (
        "You are SiteShield, a UK construction site-diary assistant. "
        f"Task: {task}\n"
        "Reply with ONE JSON object only — no markdown fences, no commentary. "
        "It must validate against this JSON Schema exactly (no extra fields):\n"
        + json.dumps(schema.model_json_schema())
        + "\nNever invent facts not present in the input; use null for unknowns. "
        "Use UK construction terminology (JCT Relevant Events/Matters, NEC4 "
        "Compensation Events Clause 60.1) where the schema asks for it."
    )


def _parse_and_validate(raw: Any, schema: type[T]) -> T:
    if not isinstance(raw, str) or not raw.strip():
        # Providers can return null/list content (refusal, tool call,
        # thought-only part). That is a provider failure to fall
        # through from, never an AttributeError 500.
        raise ProviderError("empty or non-text model response")
    text = raw.strip()
    if text.startswith("```"):  # tolerate fenced JSON despite instructions
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise ProviderError("invalid JSON in model response") from exc
    try:
        return schema.model_validate(payload)
    except ValidationError as exc:
        first = exc.errors()[0] if exc.errors() else {}
        raise ProviderError(
            f"schema validation failed at {first.get('loc')}: {first.get('msg')}"
        ) from exc


class AIRouter:
    """Fallback chain over configured providers with schema enforcement."""

    def __init__(
        self,
        providers: Optional[list[Provider]] = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        retry_backoff_seconds: float = RETRY_BACKOFF_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.providers = providers if providers is not None else default_providers()
        self.timeout_seconds = timeout_seconds
        self.retry_backoff_seconds = retry_backoff_seconds
        self._sleep = sleep

    def configured_providers(self) -> list[Provider]:
        return [p for p in self.providers if p.api_key]

    def missing_env_vars(self) -> list[str]:
        return [p.env_var for p in self.providers if not p.api_key]

    def route(
        self,
        schema: type[T],
        task: str,
        user_prompt: str,
        system_prompt: Optional[str] = None,
    ) -> AIRouteResult[T]:
        """Run the chain until one provider returns schema-valid JSON.

        system_prompt overrides the generated prompt (used verbatim, with
        the JSON Schema appended so enforcement still holds)."""
        configured = self.configured_providers()
        if not configured:
            raise NoAIProviderConfigured(self.missing_env_vars())

        system = (
            system_prompt
            + "\nIt must validate against this JSON Schema exactly "
              "(no extra fields):\n"
            + json.dumps(schema.model_json_schema())
            if system_prompt else _system_prompt(schema, task)
        )
        failures: dict[str, str] = {}
        attempts: list[str] = []

        for provider in configured:
            last_error: Optional[ProviderError] = None
            for attempt in (1, 2):  # initial try + one retry
                attempts.append(f"{provider.name}#{attempt}")
                started = time.monotonic()
                try:
                    raw = provider.call(
                        provider.api_key or "",
                        provider.model,
                        system,
                        user_prompt,
                        self.timeout_seconds,
                    )
                    data = _parse_and_validate(raw, schema)
                except ProviderError as exc:
                    last_error = exc
                    logger.warning(
                        "AI provider %s attempt %d failed: %s",
                        provider.name, attempt, exc,
                    )
                    if attempt == 1 and self.retry_backoff_seconds > 0:
                        self._sleep(self.retry_backoff_seconds)
                    continue
                except Exception as exc:  # never leak a bare 500
                    # Unexpected provider/parse failure (bad key encoding,
                    # odd response shape, ...): treat as this provider
                    # failing so the chain falls through / returns typed
                    # AllAIProvidersFailed instead of crashing the request.
                    last_error = ProviderError(
                        f"unexpected {_safe_reason(exc, provider.api_key or '')}"
                    )
                    logger.warning(
                        "AI provider %s attempt %d failed unexpectedly: %s",
                        provider.name, attempt, last_error,
                    )
                    if attempt == 1 and self.retry_backoff_seconds > 0:
                        self._sleep(self.retry_backoff_seconds)
                    continue
                latency_ms = int((time.monotonic() - started) * 1000)
                logger.info(
                    "AI route ok via %s (%s) in %d ms",
                    provider.name, provider.model, latency_ms,
                )
                return AIRouteResult(
                    data=data,
                    provider=provider.name,
                    model=provider.model,
                    latency_ms=latency_ms,
                    attempts=attempts,
                )
            failures[provider.name] = str(last_error) if last_error else "unknown"

        raise AllAIProvidersFailed(failures)

    # -- SiteShield tasks ---------------------------------------------------

    def structure_diary(
        self, transcript: str, language: Optional[str] = None
    ) -> AIRouteResult[DiaryEntry]:
        lang_note = (
            f" The transcript language is '{language}'; translate the summary "
            "to English." if language else
            " If the transcript is not English, translate the summary to English."
        )
        return self.route(
            DiaryEntry,
            "Structure this raw site voice-note transcript into a diary entry."
            + lang_note,
            transcript,
        )

    def process_voice_log(
        self,
        project_name: str,
        raw_transcript: str,
        contract_type: str = "JCT_DB",
    ) -> AIRouteResult[StructuredSiteEntry]:
        """Mario reference flow: voice transcript -> StructuredSiteEntry
        (site_logs shape) via the fallback chain, verbatim system prompt."""
        user_prompt = (
            f"Project: {project_name} | Contract: {contract_type}\n"
            f"Transcript: {raw_transcript}"
        )
        return self.route(
            StructuredSiteEntry,
            "Process this raw site voice transcript into a structured site entry.",
            user_prompt,
            system_prompt=VOICE_LOG_SYSTEM_PROMPT,
        )

    def structure_variation(self, note: str) -> AIRouteResult[VariationRecord]:
        return self.route(
            VariationRecord,
            "Structure this site note into a variation/daywork record, citing "
            "the JCT Relevant Event/Matter or NEC4 Compensation Event "
            "(Clause 60.1) reference if the note supports one.",
            note,
        )

    def audit_rams(
        self,
        project_name: str,
        contractor_name: str,
        activity_title: str,
        rams_text: str,
    ) -> AIRouteResult[RamsAuditResult]:
        """Mario reference flow: RAMS text -> RamsAuditResult via the
        fallback chain, Tier-1 auditor system prompt verbatim."""
        user_prompt = (
            f"Project: {project_name}\n"
            f"Contractor: {contractor_name}\n"
            f"Activity: {activity_title}\n"
            f"RAMS text:\n{rams_text}"
        )
        return self.route(
            RamsAuditResult,
            "Audit this RAMS for a UK construction activity.",
            user_prompt,
            system_prompt=RAMS_AUDIT_SYSTEM_PROMPT,
        )

    def photo_diary(self, project_name, contract_type, date, notes,
                    today_images, previous_images):
        """today/previous_images: list[(mime, base64)]. Gemini vision only
        (free tier); honest error if GEMINI_API_KEY unset/fails."""
        gemini=[p for p in self.providers if p.name=="gemini" and p.api_key]
        if not gemini:
            raise NoAIProviderConfigured(["GEMINI_API_KEY"])
        provider=gemini[0]
        system=(PHOTO_DIARY_SYSTEM_PROMPT+"\nIt must validate against this JSON Schema exactly (no extra fields):\n"+json.dumps(PhotoDiaryResult.model_json_schema()))
        user=(f"Project: {project_name} | Contract: {contract_type} | Date: {date}\n"
              f"Manager notes (context only, verify against photos): {notes or 'none'}\n"
              f"{len(previous_images)} PREVIOUS photo(s) follow first, then {len(today_images)} TODAY photo(s).")
        images=([ (f"PREVIOUS photo {i+1}", m, b) for i,(m,b) in enumerate(previous_images)]
                +[(f"TODAY photo {i+1}", m, b) for i,(m,b) in enumerate(today_images)])
        last=None; attempts=[]
        for attempt in (1,2):
            attempts.append(f"gemini-vision#{attempt}"); started=time.monotonic()
            try:
                raw=_call_gemini_vision(provider.api_key or "", provider.model, system, user, images, max(self.timeout_seconds,60.0))
                data=_parse_and_validate(raw, PhotoDiaryResult)
            except ProviderError as exc:
                last=exc
                if attempt==1 and self.retry_backoff_seconds>0: self._sleep(self.retry_backoff_seconds)
                continue
            except Exception as exc:  # never leak a bare 500
                last=ProviderError(f"unexpected {_safe_reason(exc, provider.api_key or '')}")
                if attempt==1 and self.retry_backoff_seconds>0: self._sleep(self.retry_backoff_seconds)
                continue
            return AIRouteResult(data=data, provider="gemini", model=provider.model,
                                 latency_ms=int((time.monotonic()-started)*1000), attempts=attempts)
        raise AllAIProvidersFailed({"gemini": str(last) if last else "vision failed"})

    def photo_schedule(self, project_name, images):
        """images: list[(mime, base64)] -> per-photo room + works split
        (Mario, 2026-12-19). All photos go to Gemini vision in ONE call,
        each labelled with its index. Returned items are filtered to
        valid, unique photo indexes — a photo the model skipped is NOT
        invented; the caller can see which indexes are missing. Gemini
        vision only (free tier); honest error if GEMINI_API_KEY
        unset/fails."""
        gemini=[p for p in self.providers if p.name=="gemini" and p.api_key]
        if not gemini:
            raise NoAIProviderConfigured(["GEMINI_API_KEY"])
        provider=gemini[0]
        system=(PHOTO_SCHEDULE_SYSTEM_PROMPT+"\nIt must validate against this JSON Schema exactly (no extra fields):\n"+json.dumps(PhotoScheduleResult.model_json_schema()))
        user=(f"Project: {project_name or 'Site'}\n"
              f"{len(images)} photo(s) follow, labelled PHOTO index 0 to PHOTO index {len(images)-1}. "
              "Return exactly one item per photo, photo_index matching its label.")
        labelled=[(f"PHOTO index {i}", m, b) for i,(m,b) in enumerate(images)]
        last=None; attempts=[]
        for attempt in (1,2):
            attempts.append(f"gemini-vision#{attempt}"); started=time.monotonic()
            try:
                raw=_call_gemini_vision(provider.api_key or "", provider.model, system, user, labelled, max(self.timeout_seconds,60.0))
                data=_parse_and_validate(raw, PhotoScheduleResult)
            except ProviderError as exc:
                last=exc
                if attempt==1 and self.retry_backoff_seconds>0: self._sleep(self.retry_backoff_seconds)
                continue
            except Exception as exc:  # never leak a bare 500
                last=ProviderError(f"unexpected {_safe_reason(exc, provider.api_key or '')}")
                if attempt==1 and self.retry_backoff_seconds>0: self._sleep(self.retry_backoff_seconds)
                continue
            seen=set(); kept=[]
            for item in data.items:
                if 0 <= item.photo_index < len(images) and item.photo_index not in seen:
                    seen.add(item.photo_index); kept.append(item)
            data=PhotoScheduleResult(items=kept)
            return AIRouteResult(data=data, provider="gemini", model=provider.model,
                                 latency_ms=int((time.monotonic()-started)*1000), attempts=attempts)
        raise AllAIProvidersFailed({"gemini": str(last) if last else "vision failed"})

