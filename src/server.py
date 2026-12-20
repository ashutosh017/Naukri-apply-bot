"""Local HTTP server and REST API for the Naukri Auto-Apply web app."""

from __future__ import annotations

import argparse
import base64
import json
import logging
import mimetypes
import sys
import threading
import time
import webbrowser
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from src import gemini_ai
from src.gemini_ai import ParsedResume
from src.naukri_bot import (
    NaukriApplyBot,
    NaukriLoginManager,
    RunStats,
    SafetyPacing,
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
    read_env_settings,
    save_env_settings,
    save_resume_cache,
)

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_BODY_BYTES = 10 * 1024 * 1024  # 10 MB (supports PDF/DOCX uploads)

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


class ApplyRunner:
    """Manages one background NaukriApplyBot worker thread with live progress state."""

    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root.resolve()
        self.paths = build_paths(self.project_root)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._state: dict[str, Any] = {
            "running": False,
            "phase": "idle",
            "message": "Ready to apply.",
            "search_url": "",
            "started_at": None,
            "finished_at": None,
            "current_job": None,
            "countdown_seconds": None,
            "stats": RunStats().to_dict(),
        }

    def start_run(
        self,
        *,
        search_url: str,
        resume_payload: dict[str, Any] | None = None,
        min_delay_seconds: float = 0.0,
        max_delay_seconds: float = 0.0,
        max_applications_per_day: int = 0,
        max_pages: int = 0,
        headless: bool | None = None,
    ) -> tuple[bool, str]:
        try:
            normalized_url = normalize_naukri_url(search_url)
        except ValueError as exc:
            return False, str(exc)

        env = read_env_settings(self.project_root)
        if not env.gemini_api_key:
            return False, "Gemini API key is missing. Add GEMINI_API_KEY in Settings."

        if not self.paths.auth_file.exists():
            return False, "Naukri session is missing. Click 'Sign in to Naukri' first."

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
            return False, "Upload or paste your resume first so Gemini can answer sidepanel questions."

        headless_resolved = env.headless if headless is None else _parse_bool(headless, default=env.headless)
        pacing = SafetyPacing(
            min_delay_seconds=float(min_delay_seconds),
            max_delay_seconds=float(max_delay_seconds),
            batch_pause_min_seconds=0.0,
            batch_pause_max_seconds=0.0,
            max_applications_per_day=int(max_applications_per_day),
            max_pages=int(max_pages),
            headless=headless_resolved,
            enforce_safety_floor=False,
        ).normalized()

        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False, "An apply run is already in progress."

            self._stop_event.clear()
            self._state = {
                "running": True,
                "phase": "starting",
                "message": "Launching browser...",
                "search_url": normalized_url,
                "started_at": _utc_now(),
                "finished_at": None,
                "current_job": None,
                "countdown_seconds": None,
                "stats": RunStats().to_dict(),
            }
            worker = threading.Thread(
                target=self._run_worker,
                args=(normalized_url, resume_dict, env.gemini_api_key, env.gemini_model, pacing),
                daemon=True,
            )
            self._thread = worker
            worker.start()

        if pacing.max_delay_seconds > 0:
            return True, f"Started applying one by one with {pacing.min_delay_seconds:.0f}–{pacing.max_delay_seconds:.0f}s pacing."
        return True, "Started applying one by one immediately (no delay)."

    def _on_status(self, fields: dict[str, Any]) -> None:
        with self._lock:
            self._state.update(fields)

    def _run_worker(
        self,
        search_url: str,
        resume_dict: dict[str, Any],
        api_key: str,
        gemini_model: str,
        pacing: SafetyPacing,
    ) -> None:
        final_stats = RunStats()
        final_phase = "completed"
        final_message = "Run completed."
        try:
            with JobStore(self.paths.db_file) as store:
                bot = NaukriApplyBot(
                    search_url=search_url,
                    resume=resume_dict,
                    store=store,
                    auth_file=self.paths.auth_file,
                    api_key=api_key,
                    gemini_model=gemini_model,
                    pacing=pacing,
                    stop_event=self._stop_event,
                    status_callback=self._on_status,
                )
                final_stats = bot.run()
                final_message = final_stats.stopped_reason or "Run completed."
                if final_stats.blocked or not final_stats.session_valid:
                    final_phase = "error"
                elif self._stop_event.is_set():
                    final_phase = "stopped"
        except Exception as exc:  # noqa: BLE001
            logger.exception("Apply worker crashed: %s", exc)
            final_phase = "error"
            final_message = f"Run stopped due to unexpected error: {exc}"
        finally:
            with self._lock:
                self._state.update(
                    {
                        "running": False,
                        "phase": final_phase,
                        "message": final_message,
                        "finished_at": _utc_now(),
                        "current_job": None,
                        "countdown_seconds": None,
                        "stats": final_stats.to_dict(),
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
            return dict(self._state)


class WebAppContext:
    def __init__(self, project_root: Path | None = None) -> None:
        self.project_root = (project_root or get_project_root()).resolve()
        self.paths = build_paths(self.project_root)
        self.runner = ApplyRunner(self.project_root)
        self.login_manager = NaukriLoginManager(self.paths.auth_file)

    def shutdown(self) -> None:
        self.runner.shutdown()
        self.login_manager.shutdown()


def build_state_payload(
    ctx: WebAppContext,
    *,
    status_filter: str = "ALL",
    query: str = "",
    limit: int = 200,
) -> dict[str, Any]:
    env = read_env_settings(ctx.project_root)
    resume = load_resume_cache(ctx.project_root)

    with JobStore(ctx.paths.db_file) as store:
        jobs = store.list_jobs(status=status_filter, query=query, limit=limit)
        counts = store.get_counts()
        applied_24h = store.count_applied_last_24h()

    return {
        "naukri": ctx.login_manager.get_status(),
        "env": {
            "gemini_configured": bool(env.gemini_api_key),
            "gemini_masked": mask_secret(env.gemini_api_key),
            "gemini_model": env.gemini_model or gemini_ai.DEFAULT_MODEL,
            "headless": env.headless,
        },
        "resume": resume,
        "run": ctx.runner.get_status(),
        "applied_24h": applied_24h,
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

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/api/state":
                qs = parse_qs(parsed.query)
                status_filter = (qs.get("status", ["ALL"])[0] or "ALL").strip()
                query = (qs.get("q", [""])[0] or "").strip()
                try:
                    limit = int(qs.get("limit", ["200"])[0])
                except ValueError:
                    limit = 200
                try:
                    payload = build_state_payload(
                        ctx,
                        status_filter=status_filter,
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
                saved = save_env_settings(
                    {
                        "GEMINI_API_KEY": body.get("gemini_api_key"),
                        "GEMINI_MODEL": body.get("gemini_model"),
                        "HEADLESS": body.get("headless"),
                    },
                    project_root=ctx.project_root,
                )
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "message": "Settings saved to .env.",
                        "env": {
                            "gemini_configured": bool(saved.gemini_api_key),
                            "gemini_masked": mask_secret(saved.gemini_api_key),
                            "gemini_model": saved.gemini_model or gemini_ai.DEFAULT_MODEL,
                            "headless": saved.headless,
                        },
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

            if path == "/api/naukri/login/start":
                ok, msg = ctx.login_manager.start_login()
                payload: dict[str, Any] = {
                    "ok": ok,
                    "message": msg,
                    "naukri": ctx.login_manager.get_status(),
                }
                if not ok:
                    payload["error"] = msg
                self._send_json(
                    HTTPStatus.OK if ok else HTTPStatus.CONFLICT,
                    payload,
                )
                return

            if path == "/api/naukri/login/save":
                ok, msg = ctx.login_manager.save_session()
                payload = {
                    "ok": ok,
                    "message": msg,
                    "naukri": ctx.login_manager.get_status(),
                }
                if not ok:
                    payload["error"] = msg
                self._send_json(
                    HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST,
                    payload,
                )
                return

            if path == "/api/naukri/login/cancel":
                ok, msg = ctx.login_manager.cancel_login()
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": ok, "message": msg, "naukri": ctx.login_manager.get_status()},
                )
                return

            if path == "/api/run/start":
                try:
                    min_d = float(body.get("min_delay_seconds", 0.0))
                    max_d = float(body.get("max_delay_seconds", 0.0))
                    daily_cap = int(body.get("max_applications_per_day") or 0)
                    max_pages = int(body.get("max_pages") or 0)
                except (TypeError, ValueError):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid pacing numbers."})
                    return

                ok, msg = ctx.runner.start_run(
                    search_url=str(body.get("naukri_url") or ""),
                    resume_payload=body.get("resume") if isinstance(body.get("resume"), dict) else None,
                    min_delay_seconds=min_d,
                    max_delay_seconds=max_d,
                    max_applications_per_day=daily_cap,
                    max_pages=max_pages,
                    headless=body.get("headless") if "headless" in body and body.get("headless") is not None else None,
                )
                payload: dict[str, Any] = {
                    "ok": ok,
                    "message": msg,
                    "run": ctx.runner.get_status(),
                }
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

            if path == "/api/resume":
                clear_resume_cache(ctx.project_root)
                self._send_json(HTTPStatus.OK, {"ok": True, "message": "Resume cleared."})
                return

            if path == "/api/jobs":
                qs = parse_qs(parsed.query)
                status_filter = (qs.get("status", ["ALL"])[0] or "ALL").strip()
                try:
                    with JobStore(ctx.paths.db_file) as store:
                        count = store.clear_jobs(None if status_filter == "ALL" else status_filter)
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "count": count, "message": f"Cleared {count} job record(s)."},
                    )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path.startswith("/api/jobs/"):
                job_id = unquote(path[len("/api/jobs/") :]).strip()
                if not job_id:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Missing job ID"})
                    return
                with JobStore(ctx.paths.db_file) as store:
                    deleted = store.delete_job(job_id)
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
    parser = argparse.ArgumentParser(description="Naukri Auto-Apply Web App")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="Port (default: 8000)")
    parser.add_argument("--open", action="store_true", help="Open web app in browser")
    args = parser.parse_args(argv)

    paths = build_paths()
    configure_logging(paths.log_file)

    server, ctx = create_server(host=args.host, port=args.port)
    url = f"http://{args.host}:{args.port}"
    print(f"Naukri Auto-Apply running at {url}")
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
