"""OpenAI-compatible HTTP client for local LLMs (e.g. mlx_lm.server) and local PDF text extraction."""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, TypeVar

from pydantic import BaseModel, ValidationError

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 60.0
HEALTH_TIMEOUT_SECONDS = 2.0
HEALTH_CACHE_TTL_SECONDS = 5.0

_T = TypeVar("_T", bound=BaseModel)
_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)

_health_lock = threading.Lock()
_health_cache: dict[str, tuple[float, bool, str]] = {}

TransportFn = Callable[[str, dict[str, Any], float], dict[str, Any]]

_SWIFT_PDF_SCRIPT = r"""
import Foundation
import PDFKit
let args = CommandLine.arguments
guard args.count > 1 else { exit(2) }
let url = URL(fileURLWithPath: args[1])
guard let doc = PDFDocument(url: url) else { exit(1) }
var chunks: [String] = []
for i in 0..<doc.pageCount {
    if let text = doc.page(at: i)?.string, !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
        chunks.append(text)
    }
}
print(chunks.joined(separator: "\n\n"))
"""


def _normalize_base_url(base_url: str) -> str:
    return (base_url or "").strip().rstrip("/")


def invalidate_health_cache() -> None:
    """Clear cached local LLM health check results."""
    with _health_lock:
        _health_cache.clear()


def _http_get_json(url: str, timeout: float) -> dict[str, Any]:
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        raw = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw) if raw.strip() else {}
    return parsed if isinstance(parsed, dict) else {}


def _http_post_json(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        raw = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("Local LLM server returned a non-object JSON response.")
    return parsed


def check_local_health(
    base_url: str,
    *,
    use_cache: bool = True,
    timeout: float = HEALTH_TIMEOUT_SECONDS,
) -> tuple[bool, str]:
    """Check whether the local OpenAI-compatible server responds on `/models`."""
    normalized = _normalize_base_url(base_url)
    if not normalized:
        return False, "Local LLM URL is not configured."

    now = time.monotonic()
    if use_cache:
        with _health_lock:
            cached = _health_cache.get(normalized)
            if cached and (now - cached[0]) < HEALTH_CACHE_TTL_SECONDS:
                return cached[1], cached[2]

    url = f"{normalized}/models"
    try:
        _http_get_json(url, timeout)
        ok, err = True, ""
    except urllib.error.HTTPError as exc:
        ok, err = False, f"Local LLM server at {normalized} returned HTTP {exc.code}."
    except Exception as exc:  # noqa: BLE001
        ok, err = (
            False,
            f"Cannot reach local LLM server at {normalized} ({exc}). "
            "Start mlx_lm.server or update the URL in AI Settings.",
        )

    with _health_lock:
        _health_cache[normalized] = (time.monotonic(), ok, err)
    return ok, err


def extract_json_object(text: str) -> str:
    """Strip markdown fences and extract the first balanced `{ ... }` JSON object."""
    cleaned = (text or "").strip()
    if not cleaned:
        raise ValueError("Local LLM returned an empty response.")

    fence_match = _FENCE_RE.search(cleaned)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    start = cleaned.find("{")
    if start == -1:
        raise ValueError("Local LLM response did not contain a JSON object.")

    depth = 0
    in_string = False
    escaped = False
    for idx in range(start, len(cleaned)):
        ch = cleaned[idx]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return cleaned[start : idx + 1]

    raise ValueError("Local LLM response contained an incomplete JSON object.")


def _extract_message_content(response: dict[str, Any]) -> str:
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("Local LLM response missing 'choices'.")
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        raise ValueError("Local LLM returned empty message content.")
    return content


def _timeout_error(normalized_url: str, timeout: float) -> RuntimeError:
    return RuntimeError(
        f"Local LLM request to {normalized_url} timed out after {timeout:.0f}s."
    )


def _call_chat_completion(
    *,
    base_url: str,
    model: str,
    messages: list[dict[str, str]],
    temperature: float,
    timeout: float,
    transport: TransportFn,
) -> str:
    normalized = _normalize_base_url(base_url)
    url = f"{normalized}/chat/completions"
    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
    }
    try:
        response = transport(url, payload, timeout)
    except TimeoutError as exc:
        raise _timeout_error(normalized, timeout) from exc
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace").strip()
        detail = f": {body[:240]}" if body else ""
        raise RuntimeError(
            f"Local LLM server at {normalized} returned HTTP {exc.code}{detail}"
        ) from exc
    except urllib.error.URLError as exc:
        if "timed out" in str(exc.reason).lower():
            raise _timeout_error(normalized, timeout) from exc
        raise RuntimeError(
            f"Cannot reach local LLM server at {normalized} ({exc.reason}). "
            "Start mlx_lm.server or update the URL in AI Settings."
        ) from exc
    except Exception as exc:  # noqa: BLE001
        if "timed out" in str(exc).lower():
            raise _timeout_error(normalized, timeout) from exc
        raise RuntimeError(f"Local LLM request to {normalized} failed: {exc}") from exc

    return _extract_message_content(response)


def generate_structured(
    prompt: str,
    model_cls: type[_T],
    *,
    base_url: str,
    model: str,
    temperature: float = 0.1,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    transport: TransportFn | None = None,
) -> _T:
    """Call local OpenAI-compatible endpoint and parse response into `model_cls`.

    Strips markdown code fences, extracts the first balanced JSON object, validates
    against Pydantic, and retries once on malformed JSON or validation failure.
    """
    send = transport or _http_post_json
    schema_hint = json.dumps(model_cls.model_json_schema(), ensure_ascii=False)
    system_msg = (
        "Respond with ONLY a single valid JSON object matching the required JSON Schema. "
        "Do not include markdown code fences, explanations, or extra text.\n"
        f"JSON Schema:\n{schema_hint}"
    )
    messages: list[dict[str, str]] = [
        {"role": "system", "content": system_msg},
        {"role": "user", "content": prompt},
    ]

    last_error: Exception | None = None
    for attempt in range(2):
        raw_content = _call_chat_completion(
            base_url=base_url,
            model=model,
            messages=messages,
            temperature=temperature,
            timeout=timeout,
            transport=send,
        )
        try:
            json_str = extract_json_object(raw_content)
            return model_cls.model_validate_json(json_str)
        except (ValueError, ValidationError) as exc:
            last_error = exc
            if attempt == 0:
                logger.warning(
                    "Invalid JSON from local LLM for %s (retrying once): %s",
                    model_cls.__name__,
                    exc,
                )
                messages.append({"role": "assistant", "content": raw_content})
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"Your previous response was invalid ({exc}). "
                            "Reply with ONLY a valid JSON object matching the schema."
                        ),
                    }
                )
                continue
            break

    raise ValueError(
        f"Local LLM returned invalid JSON for {model_cls.__name__} after retry: {last_error}"
    )


def extract_pdf_text(file_bytes: bytes) -> str:
    """Extract plain text from PDF bytes locally without calling Gemini.

    Tries `pypdf` if installed, then `pdftotext`, then macOS Swift PDFKit.
    """
    text = ""

    # 1. pypdf (optional Python dependency)
    try:
        import io

        from pypdf import PdfReader  # type: ignore[import-not-found]

        reader = PdfReader(io.BytesIO(file_bytes))
        pages = [page.extract_text() or "" for page in reader.pages]
        text = "\n\n".join(p.strip() for p in pages if p.strip()).strip()
    except ImportError:
        pass
    except Exception as exc:  # noqa: BLE001
        logger.debug("pypdf extraction failed: %s", exc)

    # 2. pdftotext CLI
    if not text and shutil.which("pdftotext"):
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=True) as tmp:
            tmp.write(file_bytes)
            tmp.flush()
            res = subprocess.run(
                ["pdftotext", tmp.name, "-"],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                text = res.stdout.strip()

    # 3. macOS PDFKit via swift
    if not text and shutil.which("swift"):
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=True) as tmp:
            tmp.write(file_bytes)
            tmp.flush()
            res = subprocess.run(
                ["swift", "-e", _SWIFT_PDF_SCRIPT, tmp.name],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                text = res.stdout.strip()

    if not text:
        raise ValueError(
            "Could not extract readable text from this PDF locally. "
            "Switch Resume parsing to Gemini or paste your resume text instead."
        )
    return text
