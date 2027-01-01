"""Local HTTP server and REST API for the Auto-Apply web app."""

from __future__ import annotations

import argparse
import base64
import json
import logging
import mimetypes
import sys
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from src import ai_router, gemini_ai, local_llm
from src.bot_common import PlatformLoginManager
from src.platforms import all_platforms
from src.runner import ApplyRunner
from src.store import (
    AI_PROVIDER_ENV_KEYS,
    JobStore,
    build_paths,
    clear_resume_cache,
    get_project_root,
    load_resume_cache,
    load_saved_answers,
    mask_secret,
    normalize_ai_provider,
    normalize_platform,
    read_env_settings,
    save_env_settings,
    save_resume_cache,
    save_saved_answers,
)

logger = logging.getLogger(__name__)

# The web page is a React app in `frontend/`. `npm run build` there writes this directory.
STATIC_DIR = Path(__file__).resolve().parent.parent / "frontend" / "dist"
FRONTEND_NOT_BUILT = (
    "The web page is not built yet. Run `npm install` and `npm run build` in `frontend/`, "
    "then reload."
)
MAX_RESUME_BYTES = 10 * 1024 * 1024  # Keep in sync with frontend/src/components/ResumeCard.tsx
MAX_BODY_BYTES = 14 * 1024 * 1024  # Resumes arrive as base64, which is a third larger than the file
RESUME_TOO_LARGE = "Resume file must be 10 MB or smaller."

mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("image/svg+xml", ".svg")
mimetypes.add_type("application/json", ".json")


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
    local_online, local_error = local_llm.check_local_health(env.local_llm_url, use_cache=True)
    return {
        "gemini_configured": bool(env.gemini_api_key),
        "gemini_masked": mask_secret(env.gemini_api_key),
        "gemini_model": env.gemini_model or gemini_ai.DEFAULT_MODEL,
        "local_llm_url": env.local_llm_url,
        "local_llm_model": env.local_llm_model,
        "local_llm_online": local_online,
        "local_llm_error": local_error,
        "ai_providers": env.ai_providers,
    }


class WebAppContext:
    def __init__(self, project_root: Path | None = None) -> None:
        self.project_root = (project_root or get_project_root()).resolve()
        self.paths = build_paths(self.project_root)
        self.runner = ApplyRunner(self.project_root)
        self.login_managers: dict[str, PlatformLoginManager] = {
            spec.id: PlatformLoginManager(
                platform=spec.id,
                platform_label=spec.label,
                login_url=spec.login_url,
                auth_path=self.paths.auth_file_for(spec.id),
                logged_in_check=spec.logged_in_check,
            )
            for spec in all_platforms()
        }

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
    saved_answers = load_saved_answers(ctx.project_root)
    norm_platform = normalize_platform(platform_filter, allow_all=True) or "ALL"

    with JobStore(ctx.paths.db_file) as store:
        jobs = store.list_jobs(
            status=status_filter,
            platform=norm_platform,
            query=query,
            limit=limit,
        )
        counts = store.get_counts(platform=norm_platform)
        guesses = store.list_guesses(saved_answers)
        platforms = [
            {
                **spec.to_public_dict(),
                "session": ctx.login_managers[spec.id].get_status(),
                "headless": env.headless_for(spec.id),
                "applied_24h": store.count_applied_last_24h(platform=spec.id),
            }
            for spec in all_platforms()
        ]

    return {
        "platforms": platforms,
        "env": _build_env_payload(env),
        "resume": resume,
        "saved_answers": saved_answers,
        "guesses": guesses,
        "run": ctx.runner.get_status(),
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
                raise ValueError("Request exceeds 14 MB limit.")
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
                "session": manager.get_status(),
            }
            if not ok:
                payload["error"] = msg
            self._send_json(status_code, payload)

        def _handle_guess_action(self, action: str, body: dict[str, Any]) -> None:
            key = str(body.get("key") or "")
            with JobStore(ctx.paths.db_file) as store:
                if not store.has_guess(key):
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Question not found."})
                    return
                if action == "dismiss":
                    store.dismiss_guess(key)
                    self._send_json(HTTPStatus.OK, {"ok": True, "message": "Question dismissed."})
                    return

                question = " ".join(str(body.get("question") or "").split())
                answer = str(body.get("answer") or "").strip()
                if not question or not answer:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST, {"error": "Enter both a question and an answer."}
                    )
                    return
                saved = save_saved_answers(
                    [
                        *load_saved_answers(ctx.project_root),
                        {"question": question, "answer": answer},
                    ],
                    project_root=ctx.project_root,
                )
                store.mark_guess_saved(key, question)
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "message": "Answer saved. It will be used from the next run.",
                    "saved": {"question": question, "answer": answer},
                    "saved_answers": saved,
                },
            )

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

            built = (static_dir / "index.html").is_file()
            self._send_json(
                HTTPStatus.NOT_FOUND, {"error": "Not found" if built else FRONTEND_NOT_BUILT}
            )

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
                if "local_llm_url" in body and body.get("local_llm_url") is not None:
                    updates["LOCAL_LLM_URL"] = body.get("local_llm_url")
                if "local_llm_model" in body and body.get("local_llm_model") is not None:
                    updates["LOCAL_LLM_MODEL"] = body.get("local_llm_model")

                ai_providers = body.get("ai_providers")
                if ai_providers is not None:
                    if not isinstance(ai_providers, dict):
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"error": "ai_providers must be an object."},
                        )
                        return
                    try:
                        for task, env_key in AI_PROVIDER_ENV_KEYS.items():
                            if task in ai_providers and ai_providers[task] is not None:
                                updates[env_key] = normalize_ai_provider(ai_providers[task])
                    except ValueError as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                        return

                headless = body.get("headless")
                if isinstance(headless, dict):
                    for spec in all_platforms():
                        if headless.get(spec.id) is not None:
                            updates[spec.headless_env_key] = headless[spec.id]

                try:
                    saved = save_env_settings(updates, project_root=ctx.project_root)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return

                if "LOCAL_LLM_URL" in updates:
                    local_llm.invalidate_health_cache()

                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "message": "Settings saved to .env.",
                        "env": _build_env_payload(saved),
                        "headless": saved.headless_by_platform,
                    },
                )
                return

            if path == "/api/answers":
                try:
                    answers = save_saved_answers(
                        body.get("answers"), project_root=ctx.project_root
                    )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "message": "Answers saved.", "saved_answers": answers},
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
                provider = env.provider_for("resume")
                ready, ready_err = ai_router.check_providers_ready(
                    env, ("resume",), use_cache=False
                )
                if not ready:
                    err_status = (
                        HTTPStatus.BAD_REQUEST
                        if provider == "gemini"
                        else HTTPStatus.BAD_GATEWAY
                    )
                    self._send_json(err_status, {"error": ready_err})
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
                    if len(file_bytes) > MAX_RESUME_BYTES:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": RESUME_TOO_LARGE})
                        return

                provider_label = "local LLM" if provider == "local" else "Gemini"
                try:
                    parsed = ai_router.parse_resume_input(
                        provider=provider,
                        text=text or None,
                        file_bytes=file_bytes,
                        filename=filename or None,
                        mime_type=mime_type or None,
                        api_key=env.gemini_api_key,
                        gemini_model=env.gemini_model or None,
                        local_url=env.local_llm_url,
                        local_model=env.local_llm_model,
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
                            "message": f"Resume parsed with {provider_label}.",
                            "resume": cached,
                        },
                    )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                except Exception as exc:  # noqa: BLE001
                    logger.exception("Resume parse error")
                    self._send_json(
                        HTTPStatus.BAD_GATEWAY,
                        {"error": f"{provider_label} parse failed: {exc}"},
                    )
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

            if path in {"/api/guesses/save", "/api/guesses/dismiss"}:
                self._handle_guess_action(path.rsplit("/", 1)[1], body)
                return

            for platform in ctx.login_managers:
                prefix = f"/api/{platform}/login/"
                if path.startswith(prefix):
                    action = path[len(prefix) :].strip()
                    self._handle_login_action(platform, action)
                    return

            if path == "/api/run/start":
                platforms = body.get("platforms")
                config = body.get("config")
                resume = body.get("resume")
                result = ctx.runner.start_run(
                    platforms=platforms if isinstance(platforms, list) else [],
                    config=config if isinstance(config, dict) else None,
                    resume_payload=resume if isinstance(resume, dict) else None,
                )
                payload: dict[str, Any] = {
                    "ok": result.ok,
                    "message": result.message,
                    "run": ctx.runner.get_status(),
                }
                if result.missing_platforms:
                    payload["missing_platforms"] = list(result.missing_platforms)
                if not result.ok:
                    payload["error"] = result.message
                self._send_json(
                    HTTPStatus.OK if result.ok else HTTPStatus.BAD_REQUEST,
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
    parser = argparse.ArgumentParser(description="Auto-Apply Web App")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="Port (default: 8000)")
    parser.add_argument("--open", action="store_true", help="Open web app in browser")
    args = parser.parse_args(argv)

    paths = build_paths()
    configure_logging(paths.log_file)

    server, ctx = create_server(host=args.host, port=args.port)
    url = f"http://{args.host}:{args.port}"
    labels = ", ".join(spec.label for spec in all_platforms())
    print(f"Auto-Apply Bot ({labels}) running at {url}")
    if not (STATIC_DIR / "index.html").is_file():
        print(FRONTEND_NOT_BUILT)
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
