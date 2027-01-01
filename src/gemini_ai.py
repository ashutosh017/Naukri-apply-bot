"""Gemini API integration for resume parsing, screening Q&A, and hiring-manager notes."""

from __future__ import annotations

import io
import json
import logging
import os
import re
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, TypeVar

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from src.platforms import get_platform

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gemini-3.5-flash-lite"
FALLBACK_MODELS = ("gemini-3.5-flash-lite", "gemini-2.5-flash", "gemini-2.0-flash")
MAX_TEXT_CHARS = 28_000
_T = TypeVar("_T")
_cached_working_model: str | None = None
_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")
_UNIT = r"(day|week|month|year|hour)s?\b"
_ASKED_UNIT_RE = re.compile(rf"\b(?:in|how many|number of|no\.? of)\s+(?:\w+\s+)?{_UNIT}", re.IGNORECASE)
_NUMBER_WITH_UNIT_RE = re.compile(rf"(\d+(?:\.\d+)?)\s*{_UNIT}\.?", re.IGNORECASE)


class ParsedResume(BaseModel):
    """Structured candidate resume extracted by Gemini."""

    full_name: str = Field(default="", description="Candidate full name")
    email: str = Field(default="", description="Candidate email if present")
    phone: str = Field(default="", description="Candidate phone number if present")
    location: str = Field(default="", description="Current city/country")
    current_role: str = Field(default="", description="Current or most recent job title")
    total_experience_years: float = Field(
        default=0.0,
        ge=0.0,
        description="Total professional work experience in years (0 for freshers/students)",
    )
    skills: list[str] = Field(default_factory=list, description="Technical and domain skills")
    experience_highlights: list[str] = Field(
        default_factory=list,
        description="Concise bullets summarizing past roles, durations, and impact",
    )
    education: list[str] = Field(default_factory=list, description="Degrees and institutions")
    projects: list[str] = Field(default_factory=list, description="Notable projects")
    certifications: list[str] = Field(default_factory=list, description="Certifications if any")
    summary: str = Field(
        default="",
        description="2-3 sentence summary of candidate seniority, stack, and background",
    )
    raw_text: str = Field(
        default="",
        description="Clean plain-text transcription of the full resume",
    )


class ScreeningDecision(BaseModel):
    """Structured answer for an application form question."""

    answer: str = Field(
        description=(
            "Exact form-ready value. Must never be empty, N/A, or 'Not in resume'. "
            "For radio/select options, must match one allowed option verbatim. "
            "For number fields, digits/decimal only."
        )
    )
    selected_options: list[str] = Field(
        default_factory=list,
        description=(
            "When options are provided, exact verbatim option label(s) to select. "
            "Single item for radio/select; one or more items for checkboxes."
        ),
    )
    source: Literal["saved", "resume", "guess"] = Field(
        description=(
            "'saved' if taken from the candidate's saved answers, "
            "'resume' if directly supported by facts in the candidate resume, "
            "or 'guess' if inferred/estimated because the question is outside the resume."
        )
    )
    reasoning: str = Field(
        default="",
        description="Brief 1-sentence note explaining how the answer was derived or guessed.",
    )


def _get_client(
    client: genai.Client | None = None,
    api_key: str | None = None,
) -> genai.Client:
    if client is not None:
        return client
    key = (api_key or os.getenv("GEMINI_API_KEY", "")).strip()
    if not key:
        raise ValueError("GEMINI_API_KEY is not configured.")
    return genai.Client(api_key=key)


def _is_transient_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(
        marker in msg
        for marker in (
            "429",
            "500",
            "502",
            "503",
            "504",
            "rate limit",
            "resource_exhausted",
            "unavailable",
            "timeout",
            "timed out",
            "connection",
        )
    )


def _is_model_unavailable(exc: Exception) -> bool:
    msg = str(exc).lower()
    return ("404" in msg or "not_found" in msg) and (
        "no longer available" in msg or "not found" in msg or "is not supported" in msg
    )


def _call_with_retry(func: Callable[[], _T], retries: int = 2) -> _T:
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            return func()
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt >= retries or not _is_transient_error(exc):
                raise
            delay = 1.5 * (2**attempt)
            logger.warning("Transient Gemini API error (attempt %d): %s", attempt + 1, exc)
            time.sleep(delay)
    assert last_exc is not None
    raise last_exc


def _resolve_candidate_models(explicit_model: str | None) -> list[str]:
    if explicit_model and explicit_model.strip():
        return [explicit_model.strip()]
    env_model = os.getenv("GEMINI_MODEL", "").strip()
    if env_model:
        return [env_model]
    if _cached_working_model:
        ordered = [_cached_working_model]
        for m in FALLBACK_MODELS:
            if m not in ordered:
                ordered.append(m)
        return ordered
    return list(FALLBACK_MODELS)


def _invoke_with_fallback(
    invoke_fn: Callable[[str], _T],
    explicit_model: str | None = None,
) -> _T:
    global _cached_working_model
    models = _resolve_candidate_models(explicit_model)
    last_exc: Exception | None = None
    for idx, model_name in enumerate(models):
        try:
            result = _call_with_retry(lambda m=model_name: invoke_fn(m))
            _cached_working_model = model_name
            return result
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if idx < len(models) - 1 and _is_model_unavailable(exc):
                logger.warning("Gemini model %r unavailable; trying next fallback.", model_name)
                continue
            raise
    assert last_exc is not None
    raise last_exc


def _parse_structured(response: Any, model_cls: type[BaseModel]) -> Any:
    parsed = getattr(response, "parsed", None)
    if isinstance(parsed, model_cls):
        return parsed
    if isinstance(parsed, dict):
        return model_cls.model_validate(parsed)
    raw = getattr(response, "text", None)
    if not raw:
        raise ValueError(f"Empty response from Gemini for {model_cls.__name__}")
    return model_cls.model_validate_json(raw)


def _extract_docx_text(file_bytes: bytes) -> str:
    """Extract readable text from a .docx archive using stdlib zipfile + XML."""
    chunks: list[str] = []
    with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
        xml_names = [
            name
            for name in zf.namelist()
            if name == "word/document.xml"
            or name.startswith("word/header")
            or name.startswith("word/footer")
        ]
        for name in sorted(xml_names):
            root = ET.fromstring(zf.read(name))
            paragraphs: list[str] = []
            for para in root.iter():
                if para.tag.endswith("}p"):
                    texts = [
                        node.text
                        for node in para.iter()
                        if node.tag.endswith("}t") and node.text
                    ]
                    line = "".join(texts).strip()
                    if line:
                        paragraphs.append(line)
            if paragraphs:
                chunks.append("\n".join(paragraphs))
    return "\n\n".join(chunks).strip()


def _extract_via_textutil(file_bytes: bytes, suffix: str) -> str:
    """Use macOS textutil to convert .doc/.rtf/.docx files to plain text."""
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=True) as tmp:
        tmp.write(file_bytes)
        tmp.flush()
        res = subprocess.run(
            ["/usr/bin/textutil", "-convert", "txt", "-stdout", tmp.name],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    raise ValueError(f"Could not extract text from {suffix} file.")


RESUME_PROMPT = (
    "Extract and structure every factual detail from the candidate's resume below.\n"
    "Preserve all technical skills, frameworks, experience years, job titles, companies, "
    "education, projects, contact info, and location accurately.\n"
    "Also populate `raw_text` with a clean plain-text transcription of the full resume."
)


def parse_resume_input(
    *,
    text: str | None = None,
    file_bytes: bytes | None = None,
    filename: str | None = None,
    mime_type: str | None = None,
    client: genai.Client | None = None,
    api_key: str | None = None,
    model: str | None = None,
) -> ParsedResume:
    """Parse resume text or uploaded file (.pdf, .docx, .doc, .txt, .md, .rtf) with Gemini."""
    genai_client = _get_client(client=client, api_key=api_key)
    prompt = RESUME_PROMPT

    contents: Any
    source_text = (text or "").strip()

    if file_bytes:
        ext = Path(filename or "").suffix.lower()
        normalized_mime = (mime_type or "").lower()
        if ext == ".pdf" or normalized_mime == "application/pdf":
            contents = [
                types.Part.from_bytes(data=file_bytes, mime_type="application/pdf"),
                prompt,
            ]
        elif ext in {".txt", ".md", ".markdown"} or normalized_mime.startswith("text/"):
            source_text = file_bytes.decode("utf-8", errors="replace").strip()
            contents = f"{prompt}\n\nRESUME TEXT:\n{source_text[:MAX_TEXT_CHARS]}"
        elif ext == ".docx":
            try:
                extracted = _extract_docx_text(file_bytes)
            except Exception:  # noqa: BLE001
                extracted = _extract_via_textutil(file_bytes, ".docx")
            source_text = extracted
            contents = f"{prompt}\n\nRESUME TEXT:\n{source_text[:MAX_TEXT_CHARS]}"
        elif ext in {".doc", ".rtf", ".odt"}:
            source_text = _extract_via_textutil(file_bytes, ext)
            contents = f"{prompt}\n\nRESUME TEXT:\n{source_text[:MAX_TEXT_CHARS]}"
        else:
            raise ValueError(
                f"Unsupported resume file type {ext or normalized_mime!r}. "
                "Please upload PDF, DOCX, DOC, RTF, TXT, or MD, or paste resume text."
            )
    elif source_text:
        contents = f"{prompt}\n\nRESUME TEXT:\n{source_text[:MAX_TEXT_CHARS]}"
    else:
        raise ValueError("Provide either resume text or a resume file.")

    def _invoke(target_model: str) -> ParsedResume:
        response = genai_client.models.generate_content(
            model=target_model,
            contents=contents,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=ParsedResume,
                temperature=0.0,
            ),
        )
        return _parse_structured(response, ParsedResume)

    parsed: ParsedResume = _invoke_with_fallback(_invoke, explicit_model=model)
    if source_text and len(parsed.raw_text.strip()) < min(len(source_text), 200):
        parsed.raw_text = source_text[:MAX_TEXT_CHARS]
    return parsed


def _match_verbatim_option(raw_answer: str, options: list[str]) -> str:
    cleaned = raw_answer.strip().strip("\"'`")
    for opt in options:
        if cleaned == opt:
            return opt

    lowered = cleaned.lower()
    for opt in options:
        if lowered == opt.strip().lower():
            return opt

    for opt in options:
        opt_lower = opt.strip().lower()
        if opt_lower in lowered or lowered in opt_lower:
            return opt

    # Token overlap fallback
    answer_tokens = set(re.findall(r"[a-z0-9]+", lowered))
    best_opt = options[0]
    best_score = 0
    for opt in options:
        opt_tokens = set(re.findall(r"[a-z0-9]+", opt.lower()))
        overlap = len(answer_tokens & opt_tokens)
        if overlap > best_score:
            best_score = overlap
            best_opt = opt
    return best_opt


def _drop_asked_unit(question: str, answer: str) -> str:
    """"15 Days" becomes "15" when the question already says "in days". Other units are kept."""
    asked = _ASKED_UNIT_RE.search(question)
    given = _NUMBER_WITH_UNIT_RE.fullmatch(answer)
    if asked and given and asked.group(1).lower() == given.group(2).lower():
        return given.group(1)
    return answer


def _normalize_decision(
    decision: ScreeningDecision,
    *,
    question: str = "",
    field_type: str,
    options: list[str],
) -> ScreeningDecision:
    if options:
        raw_selected = [s for s in decision.selected_options if s and s.strip()]
        if not raw_selected and decision.answer.strip():
            raw_selected = [decision.answer.strip()]
        if field_type == "checkbox":
            matched: list[str] = []
            for item in raw_selected:
                cand = _match_verbatim_option(item, options)
                if cand not in matched:
                    matched.append(cand)
            if not matched:
                matched = [options[0]]
            return ScreeningDecision(
                answer=", ".join(matched),
                selected_options=matched,
                source=decision.source,
                reasoning=decision.reasoning,
            )

        chosen = _match_verbatim_option(raw_selected[0] if raw_selected else "", options)
        return ScreeningDecision(
            answer=chosen,
            selected_options=[chosen],
            source=decision.source,
            reasoning=decision.reasoning,
        )

    ans = decision.answer.strip()
    if field_type == "number":
        num_match = _NUMBER_RE.search(ans)
        ans = num_match.group(0) if num_match else "0"
    elif not ans:
        ans = "Yes"
    elif field_type == "text":
        ans = _drop_asked_unit(question, ans)

    return ScreeningDecision(
        answer=ans,
        selected_options=[],
        source=decision.source,
        reasoning=decision.reasoning,
    )


class HiringNote(BaseModel):
    """Short tailored hiring-manager note for required note fields."""

    note: str = Field(
        description=(
            "Concise 2-3 sentence note tailored to the role and company, grounded strictly "
            "in the candidate's resume without placeholders or fabricated claims."
        )
    )


def build_screening_prompt(
    *,
    question: str,
    options: list[str] | None,
    resume: ParsedResume | Mapping[str, Any],
    field_type: str = "text",
    platform: str = "naukri",
    job_meta: Mapping[str, Any] | None = None,
    qa_history: list[dict[str, str]] | None = None,
    saved_answers: list[dict[str, str]] | None = None,
) -> tuple[str, list[str]]:
    """Build the shared screening Q&A prompt and cleaned option list."""
    resume_dict = resume.model_dump() if isinstance(resume, BaseModel) else dict(resume)
    cleaned_options = [opt.strip() for opt in (options or []) if opt and opt.strip()]
    platform_label = get_platform(platform or "naukri").label

    if cleaned_options:
        opts_block = "\n".join(f"- {opt}" for opt in cleaned_options)
        if field_type == "checkbox":
            format_rules = (
                "FIELD TYPE: Multi-select checkboxes.\n"
                "Choose 1 or more matching options verbatim from ALLOWED OPTIONS in `selected_options`, "
                "and put them comma-separated in `answer`.\n"
                f"ALLOWED OPTIONS:\n{opts_block}"
            )
        else:
            format_rules = (
                f"FIELD TYPE: Single-select ({field_type}).\n"
                "Choose the SINGLE best option verbatim from ALLOWED OPTIONS in both `answer` "
                "and `selected_options` (length 1).\n"
                f"ALLOWED OPTIONS:\n{opts_block}"
            )
    elif field_type == "number":
        format_rules = (
            "FIELD TYPE: Numeric input (`<input type='number'>`).\n"
            "Return ONLY a number (digits or decimal like '2', '6.5', '15') in `answer`. "
            "No units, words, or symbols."
        )
    elif field_type == "textarea":
        format_rules = (
            "FIELD TYPE: Multi-line text response (`<textarea>`).\n"
            "Return a concise, natural 1-3 sentence response grounded in the resume. "
            "No preamble, placeholders, or commentary."
        )
    else:
        format_rules = (
            "FIELD TYPE: Short text/chat input.\n"
            "Return ONLY the concise form-ready answer (e.g., '2', '15 Days', '8 LPA' or '$90,000' matching the job currency, 'Yes', "
            "or a brief 1-sentence response if open-ended). No preamble or commentary.\n"
            "If the question names the unit or asks for a count or full amount (e.g., 'notice period in days', "
            "'how many years', 'salary in INR'), return ONLY the number in that unit, such as '15', not '15 Days'."
        )

    history_block = (
        json.dumps(qa_history, indent=2, ensure_ascii=False)
        if qa_history
        else "None yet"
    )
    job_block = json.dumps(dict(job_meta or {}), indent=2, ensure_ascii=False)
    saved_block = (
        json.dumps(saved_answers, indent=2, ensure_ascii=False) if saved_answers else "None"
    )

    prompt = (
        f"You are filling out an employer's screening questionnaire on {platform_label} "
        "on behalf of the candidate.\n\n"
        "ANSWERING POLICY:\n"
        "1. SAVED ANSWERS FIRST: The candidate wrote the SAVED ANSWERS below themselves. When one covers the "
        "question, even if worded differently, use it over the resume and over any guess, and set source='saved'. "
        "Convert only its format or unit to fit the field (for example '12 LPA' to '1200000' for a yearly INR "
        "number field), and never change its meaning.\n"
        "2. FROM RESUME: Whenever the question asks about information present in the resume "
        "(skills, years of experience, role, projects, education, location, contact details), "
        "answer accurately using the full resume (including raw_text) and set source='resume'.\n"
        "3. OUT OF RESUME (INTELLIGENT GUESS): Many screening questions ask details NOT written in a resume "
        "(e.g., Current/Expected compensation, Notice Period, willingness to relocate, shift/hybrid flexibility, "
        "work authorization, availability to join, or experience with an adjacent tool). "
        "For ANY question not directly in the resume, make a realistic, smart, candidate-favorable guess "
        "grounded in the candidate's experience level and MATCH THE CURRENCY, LOCATION, AND MARKET NORMS "
        "shown in JOB CONTEXT (for example, USD for $-denominated or US/global remote roles, EUR/GBP for "
        "European/UK roles, and INR/LPA only when the listing specifies India or provides no currency/region signal). "
        "Set source='guess'.\n"
        "4. DEMOGRAPHICS (gender, ethnicity, disability, veteran status, etc.): never guess these. If no saved "
        "answer covers it, choose the 'prefer not to say' style option when there is one.\n"
        "5. NEVER refuse or say 'Not mentioned in resume', 'N/A', or 'Unknown'. Always provide a valid, concrete answer.\n"
        "6. Stay consistent with PREVIOUS Q&A IN THIS APPLICATION.\n\n"
        f"{format_rules}\n\n"
        f"SAVED ANSWERS:\n{saved_block}\n\n"
        f"CANDIDATE PARSED RESUME:\n{json.dumps(resume_dict, indent=2, ensure_ascii=False)}\n\n"
        f"JOB CONTEXT:\n{job_block}\n\n"
        f"PREVIOUS Q&A IN THIS APPLICATION:\n{history_block}\n\n"
        f"CURRENT SCREENING QUESTION:\n{question.strip()}\n"
    )
    return prompt, cleaned_options


def answer_screening_question(
    *,
    question: str,
    options: list[str] | None,
    resume: ParsedResume | Mapping[str, Any],
    field_type: str = "text",
    platform: str = "naukri",
    job_meta: Mapping[str, Any] | None = None,
    qa_history: list[dict[str, str]] | None = None,
    saved_answers: list[dict[str, str]] | None = None,
    client: genai.Client | None = None,
    api_key: str | None = None,
    model: str | None = None,
) -> ScreeningDecision:
    """Answer a screening question from the full parsed resume, matching job currency/market norms."""
    genai_client = _get_client(client=client, api_key=api_key)
    prompt, cleaned_options = build_screening_prompt(
        question=question,
        options=options,
        resume=resume,
        field_type=field_type,
        platform=platform,
        job_meta=job_meta,
        qa_history=qa_history,
        saved_answers=saved_answers,
    )

    def _invoke(target_model: str) -> ScreeningDecision:
        response = genai_client.models.generate_content(
            model=target_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=ScreeningDecision,
                temperature=0.1,
            ),
        )
        return _parse_structured(response, ScreeningDecision)

    raw_decision = _invoke_with_fallback(_invoke, explicit_model=model)
    return _normalize_decision(
        raw_decision, question=question, field_type=field_type, options=cleaned_options
    )


def build_hiring_note_prompt(
    *,
    resume: ParsedResume | Mapping[str, Any],
    job_meta: Mapping[str, Any] | None = None,
    prompt_label: str = "",
    platform: str = "wellfound",
    max_chars: int = 500,
) -> str:
    """Build the shared hiring-manager note prompt."""
    resume_dict = resume.model_dump() if isinstance(resume, BaseModel) else dict(resume)
    job_block = json.dumps(dict(job_meta or {}), indent=2, ensure_ascii=False)
    label_hint = prompt_label.strip() or "Write a short note to the hiring manager."
    return (
        "Write a concise, genuine 2-3 sentence note to the hiring manager for a job application "
        f"on {get_platform(platform).label}.\n\n"
        "RULES:\n"
        "1. Ground every skill, project, and experience claim strictly in the candidate's resume (including raw_text).\n"
        "2. Tie the candidate's background directly to the role/company details in JOB CONTEXT.\n"
        "3. Keep it crisp, human, and direct (no buzzwords, no salutations fluff, no brackets or placeholders like [Company]).\n"
        f"4. Stay within {max(120, int(max_chars))} characters.\n\n"
        f"FORM PROMPT:\n{label_hint}\n\n"
        f"CANDIDATE PARSED RESUME:\n{json.dumps(resume_dict, indent=2, ensure_ascii=False)}\n\n"
        f"JOB CONTEXT:\n{job_block}\n"
    )


def clamp_hiring_note(note: str, max_chars: int) -> str:
    cleaned = note.strip()
    if max_chars > 0 and len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rsplit(" ", 1)[0].rstrip(" ,;:-") + "."
    return cleaned


def generate_hiring_note(
    *,
    resume: ParsedResume | Mapping[str, Any],
    job_meta: Mapping[str, Any] | None = None,
    prompt_label: str = "",
    platform: str = "wellfound",
    max_chars: int = 500,
    client: genai.Client | None = None,
    api_key: str | None = None,
    model: str | None = None,
) -> str:
    """Generate a concise 2-3 sentence tailored hiring-manager note for required note fields."""
    genai_client = _get_client(client=client, api_key=api_key)
    prompt = build_hiring_note_prompt(
        resume=resume,
        job_meta=job_meta,
        prompt_label=prompt_label,
        platform=platform,
        max_chars=max_chars,
    )

    def _invoke(target_model: str) -> str:
        response = genai_client.models.generate_content(
            model=target_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=HiringNote,
                temperature=0.3,
            ),
        )
        try:
            parsed = _parse_structured(response, HiringNote)
            return parsed.note.strip()
        except Exception:  # noqa: BLE001
            raw = (getattr(response, "text", None) or "").strip()
            if not raw:
                raise
            return raw

    note = _invoke_with_fallback(_invoke, explicit_model=model)
    return clamp_hiring_note(note, max_chars)
