"""Provider-agnostic AI routing layer over Gemini and local OpenAI-compatible LLMs."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from src import gemini_ai, local_llm
from src.gemini_ai import HiringNote, ParsedResume, ScreeningDecision
from src.store import (
    DEFAULT_LOCAL_LLM_MODEL,
    DEFAULT_LOCAL_LLM_URL,
    EnvSettings,
    normalize_ai_provider,
)

TASK_LABELS: dict[str, str] = {
    "resume": "Resume parsing",
    "qa": "Screening Q&A",
    "note": "Hiring notes",
}


def check_providers_ready(
    env: EnvSettings,
    tasks: Iterable[str],
    *,
    use_cache: bool = False,
) -> tuple[bool, str]:
    """Verify every requested task's assigned AI provider is ready."""
    task_list = list(tasks)
    gemini_tasks = [TASK_LABELS.get(t, t) for t in task_list if env.provider_for(t) == "gemini"]
    local_tasks = [TASK_LABELS.get(t, t) for t in task_list if env.provider_for(t) == "local"]

    if gemini_tasks and not env.gemini_api_key:
        joined = ", ".join(gemini_tasks)
        return (
            False,
            f"Gemini API key is missing (needed for {joined}). "
            "Add GEMINI_API_KEY in AI Settings or switch those tasks to Local.",
        )

    if local_tasks:
        online, err = local_llm.check_local_health(env.local_llm_url, use_cache=use_cache)
        if not online:
            return False, err or f"Local LLM server at {env.local_llm_url} is unreachable."

    return True, ""


def _extract_resume_text_locally(
    *,
    text: str | None = None,
    file_bytes: bytes | None = None,
    filename: str | None = None,
    mime_type: str | None = None,
) -> str:
    source_text = (text or "").strip()
    if file_bytes:
        ext = Path(filename or "").suffix.lower()
        normalized_mime = (mime_type or "").lower()
        if ext == ".pdf" or normalized_mime == "application/pdf":
            return local_llm.extract_pdf_text(file_bytes)
        if ext in {".txt", ".md", ".markdown"} or normalized_mime.startswith("text/"):
            return file_bytes.decode("utf-8", errors="replace").strip()
        if ext == ".docx":
            try:
                return gemini_ai._extract_docx_text(file_bytes)  # noqa: SLF001
            except Exception:  # noqa: BLE001
                return gemini_ai._extract_via_textutil(file_bytes, ".docx")  # noqa: SLF001
        if ext in {".doc", ".rtf", ".odt"}:
            return gemini_ai._extract_via_textutil(file_bytes, ext)  # noqa: SLF001
        raise ValueError(
            f"Unsupported resume file type {ext or normalized_mime!r}. "
            "Please upload PDF, DOCX, DOC, RTF, TXT, or MD, or paste resume text."
        )
    if source_text:
        return source_text
    raise ValueError("Provide either resume text or a resume file.")


def parse_resume_input(
    *,
    provider: str = "gemini",
    text: str | None = None,
    file_bytes: bytes | None = None,
    filename: str | None = None,
    mime_type: str | None = None,
    api_key: str | None = None,
    gemini_model: str | None = None,
    local_url: str = DEFAULT_LOCAL_LLM_URL,
    local_model: str = DEFAULT_LOCAL_LLM_MODEL,
    transport: local_llm.TransportFn | None = None,
) -> ParsedResume:
    """Route resume parsing to Gemini or the local OpenAI-compatible LLM."""
    chosen = normalize_ai_provider(provider)
    if chosen == "gemini":
        return gemini_ai.parse_resume_input(
            text=text,
            file_bytes=file_bytes,
            filename=filename,
            mime_type=mime_type,
            api_key=api_key,
            model=gemini_model,
        )

    source_text = _extract_resume_text_locally(
        text=text,
        file_bytes=file_bytes,
        filename=filename,
        mime_type=mime_type,
    )
    prompt = f"{gemini_ai.RESUME_PROMPT}\n\nRESUME TEXT:\n{source_text[:gemini_ai.MAX_TEXT_CHARS]}"
    parsed = local_llm.generate_structured(
        prompt,
        ParsedResume,
        base_url=local_url,
        model=local_model,
        temperature=0.0,
        transport=transport,
    )
    if source_text and len(parsed.raw_text.strip()) < min(len(source_text), 200):
        parsed.raw_text = source_text[: gemini_ai.MAX_TEXT_CHARS]
    return parsed


def answer_screening_question(
    *,
    provider: str = "local",
    question: str,
    options: list[str] | None,
    resume: ParsedResume | Mapping[str, Any],
    field_type: str = "text",
    platform: str = "naukri",
    job_meta: Mapping[str, Any] | None = None,
    qa_history: list[dict[str, str]] | None = None,
    saved_answers: list[dict[str, str]] | None = None,
    api_key: str | None = None,
    gemini_model: str | None = None,
    local_url: str = DEFAULT_LOCAL_LLM_URL,
    local_model: str = DEFAULT_LOCAL_LLM_MODEL,
    transport: local_llm.TransportFn | None = None,
) -> ScreeningDecision:
    """Route screening Q&A to Gemini or the local LLM with identical normalization."""
    chosen = normalize_ai_provider(provider)
    if chosen == "gemini":
        return gemini_ai.answer_screening_question(
            question=question,
            options=options,
            resume=resume,
            field_type=field_type,
            platform=platform,
            job_meta=job_meta,
            qa_history=qa_history,
            saved_answers=saved_answers,
            api_key=api_key,
            model=gemini_model,
        )

    prompt, cleaned_options = gemini_ai.build_screening_prompt(
        question=question,
        options=options,
        resume=resume,
        field_type=field_type,
        platform=platform,
        job_meta=job_meta,
        qa_history=qa_history,
        saved_answers=saved_answers,
    )
    raw_decision = local_llm.generate_structured(
        prompt,
        ScreeningDecision,
        base_url=local_url,
        model=local_model,
        temperature=0.1,
        transport=transport,
    )
    return gemini_ai._normalize_decision(  # noqa: SLF001
        raw_decision,
        question=question,
        field_type=field_type,
        options=cleaned_options,
    )


def generate_hiring_note(
    *,
    provider: str = "local",
    resume: ParsedResume | Mapping[str, Any],
    job_meta: Mapping[str, Any] | None = None,
    prompt_label: str = "",
    platform: str = "wellfound",
    max_chars: int = 500,
    api_key: str | None = None,
    gemini_model: str | None = None,
    local_url: str = DEFAULT_LOCAL_LLM_URL,
    local_model: str = DEFAULT_LOCAL_LLM_MODEL,
    transport: local_llm.TransportFn | None = None,
) -> str:
    """Route hiring-manager note generation to Gemini or the local LLM."""
    chosen = normalize_ai_provider(provider)
    if chosen == "gemini":
        return gemini_ai.generate_hiring_note(
            resume=resume,
            job_meta=job_meta,
            prompt_label=prompt_label,
            platform=platform,
            max_chars=max_chars,
            api_key=api_key,
            model=gemini_model,
        )

    prompt = gemini_ai.build_hiring_note_prompt(
        resume=resume,
        job_meta=job_meta,
        prompt_label=prompt_label,
        platform=platform,
        max_chars=max_chars,
    )
    parsed = local_llm.generate_structured(
        prompt,
        HiringNote,
        base_url=local_url,
        model=local_model,
        temperature=0.3,
        transport=transport,
    )
    return gemini_ai.clamp_hiring_note(parsed.note, max_chars)
