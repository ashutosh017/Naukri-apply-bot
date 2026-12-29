"""Local HTTP server and REST API for the Naukri & Wellfound Auto-Apply web app."""

from __future__ import annotations

import argparse
import base64
import json
import logging
import mimetypes
import sys
import threading
import webbrowser
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from src import gemini_ai
from src.bot_common import PlatformLoginManager, RunStats, SafetyPacing
from src.gemini_ai import ParsedResume
from src.naukri_bot import (
    NaukriApplyBot,
    NaukriLoginManager,
    normalize_naukri_url,
)
from src.store import (
    JobStore,
    _parse_bool,
    build_paths,
    clear_resume_cache,
    get_project_root,
    load_resume_cache,
    mask_secret,
    normalize_platform,
    read_env_settings,
    save_env_settings,
    save_resume_cache,
)
from src.wellfound_bot import (
    WELLFOUND_JOBS_URL,
    WellfoundApplyBot,
    WellfoundLoginManager,
)

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_BODY_BYTES = 10 * 1024 * 1024  # 10 MB (supports PDF/DOCX uploads)
VALID_RUN_MODES = frozenset({"naukri", "wellfound", "both"})

mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("image/svg+xml", ".svg")
mimetypes.add_type("application/json", ".json")


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def configure_logging(log_file: Path) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()

    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setFormatter(formatter)
    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(formatter)

    root.addHandler(stdout_handler)
    root.addHandler(file_handler)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def read_log_tail(log_path: Path, max_lines: int = 120) -> list[str]:
    if not log_path.exists():
        return []
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[-max(1, min(max_lines, 500)) :]
    except OSError as exc:
        return [f"Unable to read logs: {exc}"]


def _build_env_payload(env: Any) -> dict[str, Any]:
    return {
        "gemini_configured": bool(env.gemini_api_key),
        "gemini_masked": mask_secret(env.gemini_api_key),
        "gemini_model": env.gemini_model or gemini_ai.DEFAULT_MODEL,
        "headless": env.naukri_headless,
        "naukri_headless": env.naukri_headless,
        "wellfound_headless": env.wellfound_headless,
    }


def _parse_platform_pacing(
    cfg: dict[str, Any] | None,
    *,
    default_headless: bool,
    fallback_flat: dict[str, Any] | None = None,
) -> SafetyPacing:
    src = cfg if isinstance(cfg, dict) else (fallback_flat or {})
    min_d = float(src.get("min_delay_seconds", 0.0) or 0.0)
    max_d = float(src.get("max_delay_seconds", 0.0) or 0.0)
    daily_cap = int(src.get("max_applications_per_day") or 0)
    max_pages = int(src.get("max_pages") or 0)
    raw_headless = src.get("headless")
    headless_resolved = (
        default_headless
        if raw_headless is None
        else _parse_bool(raw_headless, default=default_headless)
    )
    return SafetyPacing(
        min_delay_seconds=min_d,
        max_delay_seconds=max_d,
        batch_pause_min_seconds=0.0,
        batch_pause_max_seconds=0.0,
        max_applications_per_day=daily_cap,
        max_pages=max_pages,
        headless=headless_resolved,
        enforce_safety_floor=False,
    ).normalized()


def _format_platform_summary(label: str, stats: RunStats) -> str:
    reason = stats.stopped_reason or "Done."
    return f"{label}: Applied {stats.applied} ({reason})"


class ApplyRunner:
    """Manages one background worker running Naukri, Wellfound, or Both sequentially."""

    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root.resolve()
        self.paths = build_paths(self.project_root)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._state: dict[str, Any] = {
            "running": False,
            "phase": "idle",
            "mode": "naukri",
            "active_platform": None,
            "message": "Ready to apply.",
            "search_url": "",
            "started_at": None,
            "finished_at": None,
            "current_job": None,
            "countdown_seconds": None,
            "stats": RunStats().to_dict(),
            "platform_stats": {},
        }

    def start_run(
        self,
        *,
        mode: str = "naukri",
        search_url: str = "",
        resume_payload: dict[str, Any] | None = None,
        naukri_config: dict[str, Any] | None = None,
        wellfound_config: dict[str, Any] | None = None,
        min_delay_seconds: float = 0.0,
        max_delay_seconds: float = 0.0,
        max_applications_per_day: int = 0,
        max_pages: int = 0,
        headless: bool | None = None,
    ) -> tuple[bool, str, list[str]]:
        norm_mode = (mode or "naukri").strip().lower()
        if norm_mode not in VALID_RUN_MODES:
            return False, f"Invalid run mode {mode!r}. Choose naukri, wellfound, or both.", []

        include_naukri = norm_mode in {"naukri", "both"}
        include_wellfound = norm_mode in {"wellfound", "both"}

        normalized_url = ""
        if include_naukri:
            try:
                normalized_url = normalize_naukri_url(search_url)
            except ValueError as exc:
                return False, str(exc), []

        env = read_env_settings(self.project_root)
        if not env.gemini_api_key:
            return False, "Gemini API key is missing. Add GEMINI_API_KEY in Settings.", []

        missing_platforms: list[str] = []
        if include_naukri and not self.paths.auth_file.exists():
            missing_platforms.append("naukri")
        if include_wellfound and not self.paths.wellfound_auth_file.exists():
            missing_platforms.append("wellfound")
        if missing_platforms:
            labels = " and ".join(
                "Naukri" if p == "naukri" else "Wellfound" for p in missing_platforms
            )
            first_label = "Naukri" if missing_platforms[0] == "naukri" else "Wellfound"
            return (
                False,
                f"{labels} session is missing. Sign in to {first_label} first.",
                missing_platforms,
            )

        resume_dict: dict[str, Any] | None = None
        if isinstance(resume_payload, dict) and resume_payload:
            try:
                parsed = ParsedResume.model_validate(resume_payload)
                resume_dict = parsed.model_dump()
                save_resume_cache(resume_dict, project_root=self.project_root)
            except Exception:  # noqa: BLE001
                resume_dict = resume_payload
        else:
            cached = load_resume_cache(self.project_root)
            if cached and isinstance(cached.get("parsed"), dict):
                resume_dict = cached["parsed"]

        if not resume_dict:
            return (
                False,
                "Upload or paste your resume first so Gemini can answer screening questions.",
                [],
            )

        flat_fallback = {
            "min_delay_seconds": min_delay_seconds,
            "max_delay_seconds": max_delay_seconds,
            "max_applications_per_day": max_applications_per_day,
            "max_pages": max_pages,
            "headless": headless,
        }
        try:
            naukri_pacing = _parse_platform_pacing(
                naukri_config,
                default_headless=env.naukri_headless,
                fallback_flat=flat_fallback if include_naukri else None,
            )
            wellfound_pacing = _parse_platform_pacing(
                wellfound_config,
                default_headless=env.wellfound_headless,
                fallback_flat=flat_fallback if norm_mode == "wellfound" else None,
            )
        except (TypeError, ValueError):
            return False, "Invalid pacing numbers.", []

        first_platform = "naukri" if include_naukri else "wellfound"
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False, "An apply run is already in progress.", []

            self._stop_event.clear()
            self._state = {
                "running": True,
                "phase": "starting",
                "mode": norm_mode,
                "active_platform": first_platform,
                "message": (
                    "Launching sequential run (Naukri → Wellfound)..."
                    if norm_mode == "both"
                    else f"Launching {'Naukri' if first_platform == 'naukri' else 'Wellfound'} browser..."
                ),
                "search_url": normalized_url,
                "started_at": _utc_now(),
                "finished_at": None,
                "current_job": None,
                "countdown_seconds": None,
                "stats": RunStats().to_dict(),
                "platform_stats": {},
            }
            worker = threading.Thread(
                target=self._run_worker,
                args=(
                    norm_mode,
                    normalized_url,
                    resume_dict,
                    env.gemini_api_key,
                    env.gemini_model,
                    naukri_pacing,
                    wellfound_pacing,
                ),
                daemon=True,
            )
            self._thread = worker
            worker.start()

        if norm_mode == "both":
            return True, "Started sequential run: Naukri first, then Wellfound.", []
        label = "Naukri" if norm_mode == "naukri" else "Wellfound"
        active_pacing = naukri_pacing if norm_mode == "naukri" else wellfound_pacing
        if active_pacing.max_delay_seconds > 0:
            return (
                True,
                f"Started {label} run with {active_pacing.min_delay_seconds:.0f}–{active_pacing.max_delay_seconds:.0f}s pacing.",
                [],
            )
        return True, f"Started {label} run immediately (0s delay).", []

    def _on_status(self, platform: str, mode: str, fields: dict[str, Any]) -> None:
        update = dict(fields)
        update["active_platform"] = platform
        if mode == "both" and "message" in update and update["message"]:
            label = "Naukri" if platform == "naukri" else "Wellfound"
            msg = str(update["message"])
            if not msg.startswith(f"[{label}]"):
                update["message"] = f"[{label}] {msg}"
        with self._lock:
            self._state.update(update)

    def _run_worker(
        self,
        mode: str,
        search_url: str,
        resume_dict: dict[str, Any],
        api_key: str,
        gemini_model: str,
        naukri_pacing: SafetyPacing,
        wellfound_pacing: SafetyPacing,
    ) -> None:
        combined_stats = RunStats()
        platform_stats: dict[str, dict[str, Any]] = {}
        final_phase = "completed"
        summaries: list[str] = []

        try:
            with JobStore(self.paths.db_file) as store:
                should_run_wellfound = mode in {"wellfound", "both"}

                if mode in {"naukri", "both"}:
                    with self._lock:
                        self._state["active_platform"] = "naukri"
                    naukri_bot = NaukriApplyBot(
                        search_url=search_url,
                        resume=resume_dict,
                        store=store,
                        auth_file=self.paths.auth_file,
                        api_key=api_key,
                        gemini_model=gemini_model,
                        pacing=naukri_pacing,
                        stop_event=self._stop_event,
                        status_callback=lambda f: self._on_status("naukri", mode, f),
                    )
                    nk_stats = naukri_bot.run()
                    platform_stats["naukri"] = nk_stats.to_dict()
                    combined_stats = combined_stats.merge(nk_stats)
                    summaries.append(_format_platform_summary("Naukri", nk_stats))

                    if nk_stats.blocked or not nk_stats.session_valid:
                        final_phase = "error"
                        if mode == "both":
                            should_run_wellfound = False
                            summaries.append("Wellfound: Skipped because Naukri stopped with an error/block.")
                    elif self._stop_event.is_set():
                        final_phase = "stopped"
                        if mode == "both":
                            should_run_wellfound = False
                            summaries.append("Wellfound: Skipped because run was stopped.")

                if should_run_wellfound and not self._stop_event.is_set():
                    with self._lock:
                        self._state.update(
                            {
                                "active_platform": "wellfound",
                                "phase": "starting",
                                "current_job": None,
                                "countdown_seconds": None,
                                "message": (
                                    "[Wellfound] Starting Wellfound jobs feed..."
                                    if mode == "both"
                                    else "Starting Wellfound jobs feed..."
                                ),
                                "platform_stats": dict(platform_stats),
                                "stats": combined_stats.to_dict(),
                            }
                        )
                    wf_bot = WellfoundApplyBot(
                        search_url=WELLFOUND_JOBS_URL,
                        resume=resume_dict,
                        store=store,
                        auth_file=self.paths.wellfound_auth_file,
                        api_key=api_key,
                        gemini_model=gemini_model,
                        pacing=wellfound_pacing,
                        stop_event=self._stop_event,
                        status_callback=lambda f: self._on_status("wellfound", mode, f),
                    )
                    wf_stats = wf_bot.run()
                    platform_stats["wellfound"] = wf_stats.to_dict()
                    combined_stats = combined_stats.merge(wf_stats)
                    summaries.append(_format_platform_summary("Wellfound", wf_stats))

                    if wf_stats.blocked or not wf_stats.session_valid:
                        final_phase = "error"
                    elif self._stop_event.is_set():
                        final_phase = "stopped"

                if mode == "both":
                    final_message = " | ".join(summaries) if summaries else "Run completed."
                else:
                    final_message = combined_stats.stopped_reason or "Run completed."
        except Exception as exc:  # noqa: BLE001
            logger.exception("Apply worker crashed: %s", exc)
            final_phase = "error"
            final_message = f"Run stopped due to unexpected error: {exc}"
        finally:
            combined_stats.stopped_reason = final_message
            with self._lock:
                self._state.update(
                    {
                        "running": False,
                        "phase": final_phase,
                        "active_platform": None,
                        "message": final_message,
                        "finished_at": _utc_now(),
                        "current_job": None,
                        "countdown_seconds": None,
                        "stats": combined_stats.to_dict(),
                        "platform_stats": platform_stats,
                    }
                )

    def stop_run(self) -> tuple[bool, str]:
        with self._lock:
            if not self._state["running"]:
                return False, "No apply run is currently active."
            self._stop_event.set()
            self._state["phase"] = "stopping"
            self._state["message"] = "Stopping cleanly after current step..."
            self._state["countdown_seconds"] = None
        return True, "Stopping run safely..."

    def shutdown(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=4.0)

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            snapshot = dict(self._state)
            snapshot["platform_stats"] = dict(self._state.get("platform_stats") or {})
            return snapshot


class WebAppContext:
    def __init__(self, project_root: Path | None = None) -> None:
        self.project_root = (project_root or get_project_root()).resolve()
        self.paths = build_paths(self.project_root)
        self.runner = ApplyRunner(self.project_root)
        self.login_managers: dict[str, PlatformLoginManager] = {
            "naukri": NaukriLoginManager(self.paths.auth_file),
            "wellfound": WellfoundLoginManager(self.paths.wellfound_auth_file),
        }

    @property
    def login_manager(self) -> PlatformLoginManager:
        return self.login_managers["naukri"]

    def shutdown(self) -> None:
        self.runner.shutdown()
        for manager in self.login_managers.values():
            manager.shutdown()


def build_state_payload(
    ctx: WebAppContext,
    *,
    status_filter: str = "ALL",
    platform_filter: str = "ALL",
    query: str = "",
    limit: int = 200,
) -> dict[str, Any]:
    env = read_env_settings(ctx.project_root)
    resume = load_resume_cache(ctx.project_root)
    norm_platform = normalize_platform(platform_filter, allow_all=True) or "ALL"

    with JobStore(ctx.paths.db_file) as store:
        jobs = store.list_jobs(
            status=status_filter,
            platform=norm_platform,
            query=query,
            limit=limit,
        )
        counts = store.get_counts(platform=norm_platform)
        applied_naukri = store.count_applied_last_24h(platform="naukri")
        applied_wellfound = store.count_applied_last_24h(platform="wellfound")

    return {
        "naukri": ctx.login_managers["naukri"].get_status(),
        "wellfound": ctx.login_managers["wellfound"].get_status(),
        "env": _build_env_payload(env),
        "resume": resume,
        "run": ctx.runner.get_status(),
        "applied_24h": applied_naukri + applied_wellfound,
        "applied_24h_by_platform": {
            "naukri": applied_naukri,
            "wellfound": applied_wellfound,
        },
        "counts": counts,
        "jobs": jobs,
        "logs": read_log_tail(ctx.paths.log_file, max_lines=120),
    }


def _resolve_static_file(static_root: Path, request_path: str) -> Path | None:
    if not static_root.exists() or not static_root.is_dir():
        return None
    root_resolved = static_root.resolve()
    rel = unquote(request_path).split("?", 1)[0].lstrip("/")
    if "\x00" in rel:
        return None
    if not rel:
        index_file = (root_resolved / "index.html").resolve()
        return index_file if index_file.is_file() else None
    candidate = (root_resolved / rel).resolve()
    if not candidate.is_relative_to(root_resolved):
        return None
    return candidate if candidate.is_file() else None


def make_handler(
    ctx: WebAppContext,
    static_dir: Path = STATIC_DIR,
) -> type[BaseHTTPRequestHandler]:
    class AppRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            logger.debug("HTTP %s - %s", self.address_string(), format % args)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, file_path: Path, status: int = HTTPStatus.OK) -> None:
            mime_type, _ = mimetypes.guess_type(str(file_path))
            content_type = mime_type or "application/octet-stream"
            if content_type.startswith("text/") or content_type in {
                "application/javascript",
                "application/json",
                "image/svg+xml",
            }:
                content_type = f"{content_type}; charset=utf-8"
            data = file_path.read_bytes()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _read_json_body(self) -> dict[str, Any]:
            length_raw = self.headers.get("Content-Length", "0")
            try:
                length = int(length_raw)
            except ValueError as exc:
                raise ValueError("Invalid Content-Length header") from exc
            if length <= 0:
                return {}
            if length > MAX_BODY_BYTES:
                raise ValueError("Request exceeds 10 MB upload limit.")
            raw = self.rfile.read(length).decode("utf-8")
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError("Request body must be a JSON object.")
            return parsed

        def _handle_login_action(self, platform: str, action: str) -> None:
            manager = ctx.login_managers[platform]
            if action == "start":
                ok, msg = manager.start_login()
                status_code = HTTPStatus.OK if ok else HTTPStatus.CONFLICT
            elif action == "save":
                ok, msg = manager.save_session()
                status_code = HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST
            elif action == "cancel":
                ok, msg = manager.cancel_login()
                status_code = HTTPStatus.OK
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown login action"})
                return

            payload: dict[str, Any] = {
                "ok": ok,
                "message": msg,
                platform: manager.get_status(),
            }
            if not ok:
                payload["error"] = msg
            self._send_json(status_code, payload)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/api/state":
                qs = parse_qs(parsed.query)
                status_filter = (qs.get("status", ["ALL"])[0] or "ALL").strip()
                platform_filter = (qs.get("platform", ["ALL"])[0] or "ALL").strip()
                query = (qs.get("q", [""])[0] or "").strip()
                try:
                    limit = int(qs.get("limit", ["200"])[0])
                except ValueError:
                    limit = 200
                try:
                    payload = build_state_payload(
                        ctx,
                        status_filter=status_filter,
                        platform_filter=platform_filter,
                        query=query,
                        limit=limit,
                    )
                    self._send_json(HTTPStatus.OK, payload)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                except Exception as exc:  # noqa: BLE001
                    logger.exception("Error on GET /api/state")
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                return

            if path.startswith("/api/"):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown API route"})
                return

            static_file = _resolve_static_file(static_dir, path)
            if static_file is not None:
                self._send_file(static_file)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_PUT(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            try:
                body = self._read_json_body()
            except (ValueError, json.JSONDecodeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/settings":
                updates: dict[str, Any] = {
                    "GEMINI_API_KEY": body.get("gemini_api_key"),
                    "GEMINI_MODEL": body.get("gemini_model"),
                }
                if "naukri_headless" in body and body.get("naukri_headless") is not None:
                    updates["NAUKRI_HEADLESS"] = body.get("naukri_headless")
                elif "headless" in body and body.get("headless") is not None:
                    updates["HEADLESS"] = body.get("headless")
                if "wellfound_headless" in body and body.get("wellfound_headless") is not None:
                    updates["WELLFOUND_HEADLESS"] = body.get("wellfound_headless")

                saved = save_env_settings(updates, project_root=ctx.project_root)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "message": "Settings saved to .env.",
                        "env": _build_env_payload(saved),
                    },
                )
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown API route"})

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            try:
                body = self._read_json_body()
            except (ValueError, json.JSONDecodeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/resume/parse":
                env = read_env_settings(ctx.project_root)
                if not env.gemini_api_key:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "Set your Gemini API key in Settings before parsing a resume."},
                    )
                    return

                text = str(body.get("text") or "").strip()
                filename = str(body.get("filename") or "").strip()
                mime_type = str(body.get("mime_type") or "").strip()
                b64 = str(body.get("content_base64") or "").strip()
                file_bytes: bytes | None = None
                if b64:
                    try:
                        file_bytes = base64.b64decode(b64, validate=True)
                    except Exception:  # noqa: BLE001
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid base64 file data."})
                        return

                try:
                    parsed = gemini_ai.parse_resume_input(
                        text=text or None,
                        file_bytes=file_bytes,
                        filename=filename or None,
                        mime_type=mime_type or None,
                        api_key=env.gemini_api_key,
                        model=env.gemini_model or None,
                    )
                    cached = save_resume_cache(
                        parsed.model_dump(),
                        filename=filename or "Pasted resume",
                        project_root=ctx.project_root,
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "message": "Resume parsed with Gemini.",
                            "resume": cached,
                        },
                    )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                except Exception as exc:  # noqa: BLE001
                    logger.exception("Resume parse error")
                    self._send_json(HTTPStatus.BAD_GATEWAY, {"error": f"Gemini parse failed: {exc}"})
                return

            if path == "/api/resume/save":
                parsed_obj = body.get("parsed")
                if not isinstance(parsed_obj, dict):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Missing parsed resume object."})
                    return
                cached = save_resume_cache(
                    parsed_obj,
                    filename=str(body.get("filename") or "Saved resume"),
                    project_root=ctx.project_root,
                )
                self._send_json(HTTPStatus.OK, {"ok": True, "resume": cached})
                return

            for platform in ("naukri", "wellfound"):
                prefix = f"/api/{platform}/login/"
                if path.startswith(prefix):
                    action = path[len(prefix) :].strip()
                    self._handle_login_action(platform, action)
                    return

            if path == "/api/run/start":
                try:
                    min_d = float(body.get("min_delay_seconds", 0.0) or 0.0)
                    max_d = float(body.get("max_delay_seconds", 0.0) or 0.0)
                    daily_cap = int(body.get("max_applications_per_day") or 0)
                    max_pages = int(body.get("max_pages") or 0)
                except (TypeError, ValueError):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid pacing numbers."})
                    return

                result = ctx.runner.start_run(
                    mode=str(body.get("mode") or "naukri"),
                    search_url=str(body.get("naukri_url") or ""),
                    resume_payload=body.get("resume") if isinstance(body.get("resume"), dict) else None,
                    naukri_config=body.get("naukri") if isinstance(body.get("naukri"), dict) else None,
                    wellfound_config=body.get("wellfound") if isinstance(body.get("wellfound"), dict) else None,
                    min_delay_seconds=min_d,
                    max_delay_seconds=max_d,
                    max_applications_per_day=daily_cap,
                    max_pages=max_pages,
                    headless=body.get("headless") if "headless" in body and body.get("headless") is not None else None,
                )
                if len(result) == 3:
                    ok, msg, missing_platforms = result
                else:
                    ok, msg = result  # type: ignore[misc]
                    missing_platforms = []

                payload: dict[str, Any] = {
                    "ok": ok,
                    "message": msg,
                    "run": ctx.runner.get_status(),
                }
                if missing_platforms:
                    payload["missing_platforms"] = missing_platforms
                if not ok:
                    payload["error"] = msg
                self._send_json(
                    HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST,
                    payload,
                )
                return

            if path == "/api/run/stop":
                ok, msg = ctx.runner.stop_run()
                payload = {"ok": ok, "message": msg, "run": ctx.runner.get_status()}
                if not ok:
                    payload["error"] = msg
                self._send_json(
                    HTTPStatus.OK if ok else HTTPStatus.CONFLICT,
                    payload,
                )
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown API route"})

        def do_DELETE(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/api/resume":
                clear_resume_cache(ctx.project_root)
                self._send_json(HTTPStatus.OK, {"ok": True, "message": "Resume cleared."})
                return

            if path == "/api/jobs":
                status_filter = (qs.get("status", ["ALL"])[0] or "ALL").strip()
                platform_filter = (qs.get("platform", ["ALL"])[0] or "ALL").strip()
                try:
                    with JobStore(ctx.paths.db_file) as store:
                        count = store.clear_jobs(
                            None if status_filter == "ALL" else status_filter,
                            platform=platform_filter,
                        )
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "count": count, "message": f"Cleared {count} job record(s)."},
                    )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path.startswith("/api/jobs/"):
                job_id = unquote(path[len("/api/jobs/") :]).strip()
                platform_param = (qs.get("platform", [""])[0] or "").strip() or None
                if not job_id:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Missing job ID"})
                    return
                try:
                    with JobStore(ctx.paths.db_file) as store:
                        deleted = store.delete_job(job_id, platform=platform_param)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                if not deleted:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Job not found"})
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Removed {job_id} from history."})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown API route"})

    return AppRequestHandler


def create_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    project_root: Path | None = None,
) -> tuple[ThreadingHTTPServer, WebAppContext]:
    ctx = WebAppContext(project_root=project_root)
    server = ThreadingHTTPServer((host, port), make_handler(ctx))
    return server, ctx


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Naukri & Wellfound Auto-Apply Web App")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="Port (default: 8000)")
    parser.add_argument("--open", action="store_true", help="Open web app in browser")
    args = parser.parse_args(argv)

    paths = build_paths()
    configure_logging(paths.log_file)

    server, ctx = create_server(host=args.host, port=args.port)
    url = f"http://{args.host}:{args.port}"
    print(f"Auto-Apply Bot (Naukri & Wellfound) running at {url}")
    print("Press Ctrl+C to stop.")

    if args.open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        ctx.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
