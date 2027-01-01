"""Background worker that applies on the selected platforms, one after another."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from src import ai_router
from src.bot_common import RunStats, SafetyPacing
from src.gemini_ai import ParsedResume
from src.platforms import all_platforms, get_bot_class, get_platform
from src.platforms.spec import PlatformSpec
from src.store import (
    EnvSettings,
    JobStore,
    _parse_bool,
    build_paths,
    load_resume_cache,
    load_saved_answers,
    read_env_settings,
    save_resume_cache,
)

logger = logging.getLogger(__name__)

# "completed" covers normal ends, including daily caps and site application limits.
Outcome = Literal["completed", "session_expired", "blocked", "error", "stopped", "not_run"]

# Outcomes the user has to do something about after the run.
ATTENTION_OUTCOMES: frozenset[str] = frozenset({"session_expired", "blocked", "error"})


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _join_labels(labels: list[str]) -> str:
    if len(labels) <= 1:
        return "".join(labels)
    return f"{', '.join(labels[:-1])} and {labels[-1]}"


def parse_pacing(cfg: dict[str, Any], *, default_headless: bool) -> SafetyPacing:
    """Build pacing from a platform's request config. Raises ValueError/TypeError on bad numbers."""
    return SafetyPacing(
        min_delay_seconds=float(cfg.get("min_delay_seconds") or 0.0),
        max_delay_seconds=float(cfg.get("max_delay_seconds") or 0.0),
        max_applications_per_day=int(cfg.get("max_applications_per_day") or 0),
        max_pages=int(cfg.get("max_pages") or 0),
        headless=_parse_bool(cfg.get("headless"), default=default_headless),
    ).normalized()


@dataclass(frozen=True, slots=True)
class PlatformPlan:
    """One platform's validated settings for a run."""

    spec: PlatformSpec
    search_url: str
    pacing: SafetyPacing


@dataclass(frozen=True, slots=True)
class StartResult:
    ok: bool
    message: str
    missing_platforms: tuple[str, ...] = ()


class ApplyRunner:
    """Owns the single apply worker thread and the run state shown in the UI."""

    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root.resolve()
        self.paths = build_paths(self.project_root)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._state: dict[str, Any] = {
            "running": False,
            "phase": "idle",
            "platforms": [],
            "active_platform": None,
            "message": "Ready to apply.",
            "started_at": None,
            "finished_at": None,
            "current_job": None,
            "countdown_seconds": None,
            "stats": RunStats().to_dict(),
            "results": [],
        }

    # ------------------------------------------------------------------ Start

    def start_run(
        self,
        *,
        platforms: list[str],
        config: dict[str, Any] | None = None,
        resume_payload: dict[str, Any] | None = None,
    ) -> StartResult:
        """Validate everything up front, then start. Nothing runs if any platform is not ready."""
        try:
            plans = self._build_plans(platforms, config or {})
        except (TypeError, ValueError) as exc:
            return StartResult(False, str(exc))

        env = read_env_settings(self.project_root)
        ready, err_msg = ai_router.check_providers_ready(env, ("qa", "note"), use_cache=False)
        if not ready:
            return StartResult(False, err_msg)

        missing = [
            plan.spec for plan in plans if not self.paths.auth_file_for(plan.spec.id).exists()
        ]
        if missing:
            labels = _join_labels([spec.label for spec in missing])
            return StartResult(
                False,
                f"{labels} session is missing. Sign in to {missing[0].label} first.",
                tuple(spec.id for spec in missing),
            )

        resume = self._resolve_resume(resume_payload)
        if not resume:
            return StartResult(
                False,
                "Upload or paste your resume first so AI can answer screening questions.",
            )

        labels = " → ".join(plan.spec.label for plan in plans)
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return StartResult(False, "An apply run is already in progress.")
            self._stop_event.clear()
            self._state = {
                "running": True,
                "phase": "starting",
                "platforms": [plan.spec.id for plan in plans],
                "active_platform": plans[0].spec.id,
                "message": f"Starting {labels}...",
                "started_at": _utc_now(),
                "finished_at": None,
                "current_job": None,
                "countdown_seconds": None,
                "stats": RunStats().to_dict(),
                "results": [],
            }
            self._thread = threading.Thread(
                target=self._run_worker,
                args=(plans, resume, env),
                daemon=True,
            )
            self._thread.start()
        return StartResult(True, f"Started: {labels}.")

    def _build_plans(self, platforms: list[str], config: dict[str, Any]) -> list[PlatformPlan]:
        selected = {get_platform(str(pid)).id for pid in platforms}
        if not selected:
            raise ValueError("Select at least one platform.")

        env = read_env_settings(self.project_root)
        plans: list[PlatformPlan] = []
        for spec in all_platforms():
            if spec.id not in selected:
                continue
            raw_cfg = config.get(spec.id)
            cfg: dict[str, Any] = raw_cfg if isinstance(raw_cfg, dict) else {}
            search_url = spec.resolve_listing_url(str(cfg.get("search_url") or ""))
            try:
                pacing = parse_pacing(cfg, default_headless=env.headless_for(spec.id))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid pacing numbers for {spec.label}.") from exc
            plans.append(PlatformPlan(spec, search_url, pacing))
        return plans

    def _resolve_resume(self, payload: dict[str, Any] | None) -> dict[str, Any] | None:
        if payload:
            try:
                resume = ParsedResume.model_validate(payload).model_dump()
            except Exception:  # noqa: BLE001
                return payload
            save_resume_cache(resume, project_root=self.project_root)
            return resume
        cached = load_resume_cache(self.project_root)
        if cached and isinstance(cached.get("parsed"), dict):
            return cached["parsed"]
        return None

    # ------------------------------------------------------------------ Worker

    def _run_worker(
        self,
        plans: list[PlatformPlan],
        resume: dict[str, Any],
        env: EnvSettings,
    ) -> None:
        combined = RunStats()
        results: list[dict[str, Any]] = []
        try:
            saved_answers = load_saved_answers(self.project_root)
            with JobStore(self.paths.db_file) as store:
                for plan in plans:
                    if self._stop_event.is_set():
                        results.append(
                            _result(plan.spec, "not_run", RunStats(), "Run was stopped first.")
                        )
                        continue
                    self._update(
                        active_platform=plan.spec.id,
                        phase="starting",
                        message=f"Starting {plan.spec.label}...",
                        current_job=None,
                        countdown_seconds=None,
                    )
                    outcome, stats = self._run_platform(
                        plan, resume, store, env, saved_answers
                    )
                    combined = combined.merge(stats)
                    results.append(_result(plan.spec, outcome, stats, stats.stopped_reason))
                    self._update(stats=combined.to_dict(), results=list(results))
        except Exception as exc:  # noqa: BLE001
            logger.exception("Apply worker crashed")
            finished = {r["platform"] for r in results}
            for plan in plans:
                if plan.spec.id not in finished:
                    results.append(_result(plan.spec, "error", RunStats(), f"Unexpected error: {exc}"))
        finally:
            message = _summarize(results)
            combined.stopped_reason = message
            logger.info("Run finished. %s", message)
            with self._lock:
                self._state.update(
                    running=False,
                    phase=_final_phase(results),
                    active_platform=None,
                    message=message,
                    finished_at=_utc_now(),
                    current_job=None,
                    countdown_seconds=None,
                    stats=combined.to_dict(),
                    results=results,
                )

    def _run_platform(
        self,
        plan: PlatformPlan,
        resume: dict[str, Any],
        store: JobStore,
        env: EnvSettings,
        saved_answers: list[dict[str, str]],
    ) -> tuple[Outcome, RunStats]:
        """Run one platform. Never raises, so one broken platform cannot end the whole run."""
        platform = plan.spec.id
        try:
            bot = get_bot_class(platform)(
                search_url=plan.search_url,
                resume=resume,
                store=store,
                auth_file=self.paths.auth_file_for(platform),
                api_key=env.gemini_api_key,
                gemini_model=env.gemini_model,
                ai_providers=env.ai_providers,
                local_llm_url=env.local_llm_url,
                local_llm_model=env.local_llm_model,
                pacing=plan.pacing,
                saved_answers=saved_answers,
                stop_event=self._stop_event,
                status_callback=lambda fields: self._on_status(platform, fields),
            )
            stats = bot.run()
        except Exception as exc:  # noqa: BLE001
            logger.exception("%s run crashed", plan.spec.label)
            return "error", RunStats(stopped_reason=f"Unexpected error: {exc}")

        if stats.blocked:
            return "blocked", stats
        if not stats.session_valid:
            return "session_expired", stats
        if self._stop_event.is_set():
            return "stopped", stats
        return "completed", stats

    # ------------------------------------------------------------------ State

    def _update(self, **fields: Any) -> None:
        with self._lock:
            if self._stop_event.is_set():
                # Keep showing "Stopping..." instead of the bot's last few progress updates.
                for key in ("phase", "message", "countdown_seconds"):
                    fields.pop(key, None)
            self._state.update(fields)

    def _on_status(self, platform: str, fields: dict[str, Any]) -> None:
        update = {key: value for key, value in fields.items() if key != "platform"}
        self._update(active_platform=platform, **update)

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


def _result(spec: PlatformSpec, outcome: Outcome, stats: RunStats, reason: str) -> dict[str, Any]:
    return {
        "platform": spec.id,
        "label": spec.label,
        "outcome": outcome,
        "needs_attention": outcome in ATTENTION_OUTCOMES,
        "reason": reason or "Done.",
        "stats": stats.to_dict(),
    }


def _summarize(results: list[dict[str, Any]]) -> str:
    applied = sum(r["stats"]["applied"] for r in results)
    parts = [f"Applied to {applied} job{'' if applied == 1 else 's'}."]
    skipped = [r["label"] for r in results if r["needs_attention"]]
    if skipped:
        parts.append(f"{_join_labels(skipped)} did not finish.")
    return " ".join(parts)


def _final_phase(results: list[dict[str, Any]]) -> str:
    outcomes = {r["outcome"] for r in results}
    if outcomes & {"stopped", "not_run"}:
        return "stopped"
    return "completed" if "completed" in outcomes else "error"
