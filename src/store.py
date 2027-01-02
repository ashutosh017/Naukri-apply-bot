"""Persistence layer: SQLite application history, parsed resume cache, and .env settings."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, get_args

from dotenv import dotenv_values, load_dotenv, set_key

from src.platforms import all_platforms, get_platform

ApplyStatus = Literal[
    "APPLIED",
    "ALREADY_APPLIED",
    "SKIPPED_EXTERNAL",
    "SKIPPED_UNAVAILABLE",
    "FAILED",
]

VALID_STATUSES: frozenset[str] = frozenset(get_args(ApplyStatus))
SKIP_ON_RERUN_STATUSES: frozenset[str] = frozenset(
    {"APPLIED", "ALREADY_APPLIED", "SKIPPED_EXTERNAL", "SKIPPED_UNAVAILABLE"}
)

_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}

DEFAULT_LOCAL_LLM_URL = "http://127.0.0.1:8080/v1"
DEFAULT_LOCAL_LLM_MODEL = "/Users/ashutosh/Llama-3.1-8B-4bit"
VALID_AI_PROVIDERS: frozenset[str] = frozenset({"gemini", "local"})
DEFAULT_AI_PROVIDERS: dict[str, str] = {
    "resume": "gemini",
    "qa": "local",
    "note": "local",
}
AI_PROVIDER_ENV_KEYS: dict[str, str] = {
    "resume": "AI_PROVIDER_RESUME",
    "qa": "AI_PROVIDER_QA",
    "note": "AI_PROVIDER_NOTE",
}


def normalize_ai_provider(value: Any, *, default: str | None = None) -> str:
    cleaned = str(value or "").strip().lower()
    if not cleaned:
        if default is not None:
            return default
        raise ValueError(f"AI provider must be one of: {', '.join(sorted(VALID_AI_PROVIDERS))}.")
    if cleaned not in VALID_AI_PROVIDERS:
        raise ValueError(
            f"Invalid AI provider {value!r}. Must be one of: {', '.join(sorted(VALID_AI_PROVIDERS))}."
        )
    return cleaned


def normalize_local_llm_url(value: Any) -> str:
    cleaned = str(value or "").strip().rstrip("/")
    return cleaned or DEFAULT_LOCAL_LLM_URL


def normalize_platform(platform: str | None, *, allow_all: bool = False) -> str | None:
    if platform is None:
        return None
    cleaned = str(platform).strip().lower()
    if not cleaned:
        return None
    if allow_all and cleaned == "all":
        return "ALL"
    return get_platform(cleaned).id


@dataclass(frozen=True, slots=True)
class AppPaths:
    """Resolved workspace and state file locations."""

    project_root: Path
    state_dir: Path
    db_file: Path
    resume_file: Path
    answers_file: Path
    log_file: Path
    env_file: Path

    def auth_file_for(self, platform: str) -> Path:
        return self.state_dir / get_platform(platform).auth_file_name

    @property
    def auth_file(self) -> Path:
        return self.auth_file_for("naukri")

    @property
    def wellfound_auth_file(self) -> Path:
        return self.auth_file_for("wellfound")


def get_project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def build_paths(project_root: Path | None = None) -> AppPaths:
    root = (project_root or get_project_root()).resolve()
    state_dir = root / "state"
    return AppPaths(
        project_root=root,
        state_dir=state_dir,
        db_file=state_dir / "app.db",
        resume_file=state_dir / "resume.json",
        answers_file=state_dir / "saved_answers.json",
        log_file=state_dir / "app.log",
        env_file=root / ".env",
    )


def mask_secret(value: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned:
        return ""
    if len(cleaned) <= 8:
        return "••••"
    return f"{cleaned[:4]}••••{cleaned[-4:]}"


def _parse_bool(raw: Any, default: bool = False) -> bool:
    if isinstance(raw, bool):
        return raw
    if raw is None or str(raw).strip() == "":
        return default
    norm = str(raw).strip().lower()
    if norm in _TRUTHY:
        return True
    if norm in _FALSY:
        return False
    return default


@dataclass(slots=True)
class EnvSettings:
    gemini_api_key: str = ""
    gemini_model: str = ""
    local_llm_url: str = DEFAULT_LOCAL_LLM_URL
    local_llm_model: str = DEFAULT_LOCAL_LLM_MODEL
    ai_provider_resume: str = DEFAULT_AI_PROVIDERS["resume"]
    ai_provider_qa: str = DEFAULT_AI_PROVIDERS["qa"]
    ai_provider_note: str = DEFAULT_AI_PROVIDERS["note"]
    headless_by_platform: dict[str, bool] = field(default_factory=dict)

    @property
    def ai_providers(self) -> dict[str, str]:
        return {
            "resume": self.ai_provider_resume,
            "qa": self.ai_provider_qa,
            "note": self.ai_provider_note,
        }

    def provider_for(self, task: str) -> str:
        if task == "resume":
            return self.ai_provider_resume
        if task == "qa":
            return self.ai_provider_qa
        if task == "note":
            return self.ai_provider_note
        raise ValueError(f"Unknown AI task: {task!r}")

    def headless_for(self, platform: str) -> bool:
        return self.headless_by_platform.get(platform, False)

    @property
    def headless(self) -> bool:
        return self.headless_for("naukri")

    @property
    def naukri_headless(self) -> bool:
        return self.headless_for("naukri")

    @property
    def wellfound_headless(self) -> bool:
        return self.headless_for("wellfound")


def read_env_settings(project_root: Path | None = None) -> EnvSettings:
    paths = build_paths(project_root)
    if paths.env_file.exists():
        load_dotenv(dotenv_path=paths.env_file, override=False)
        file_vals = dotenv_values(paths.env_file)
    else:
        file_vals = {}

    def _get(key: str) -> str:
        val = file_vals.get(key)
        if val is None:
            val = os.getenv(key, "")
        return str(val).strip()

    def _provider(task: str) -> str:
        default = DEFAULT_AI_PROVIDERS[task]
        raw = _get(AI_PROVIDER_ENV_KEYS[task])
        if not raw:
            return default
        norm = raw.lower()
        return norm if norm in VALID_AI_PROVIDERS else default

    headless_by_platform: dict[str, bool] = {}
    for spec in all_platforms():
        fallback = (
            _parse_bool(_get(spec.headless_env_fallback), default=False)
            if spec.headless_env_fallback
            else False
        )
        headless_by_platform[spec.id] = _parse_bool(_get(spec.headless_env_key), default=fallback)

    return EnvSettings(
        gemini_api_key=_get("GEMINI_API_KEY"),
        gemini_model=_get("GEMINI_MODEL"),
        local_llm_url=normalize_local_llm_url(_get("LOCAL_LLM_URL")),
        local_llm_model=_get("LOCAL_LLM_MODEL") or DEFAULT_LOCAL_LLM_MODEL,
        ai_provider_resume=_provider("resume"),
        ai_provider_qa=_provider("qa"),
        ai_provider_note=_provider("note"),
        headless_by_platform=headless_by_platform,
    )


def save_env_settings(
    updates: dict[str, Any],
    project_root: Path | None = None,
) -> EnvSettings:
    paths = build_paths(project_root)
    paths.env_file.parent.mkdir(parents=True, exist_ok=True)
    if not paths.env_file.exists():
        paths.env_file.write_text("", encoding="utf-8")

    normalized_updates: dict[str, Any] = {}
    for key, raw_value in updates.items():
        if raw_value is None:
            continue
        normalized_updates[key] = raw_value

    provider_keys = set(AI_PROVIDER_ENV_KEYS.values())
    # Validate all provider updates before writing anything to .env.
    for key in provider_keys:
        if key in normalized_updates:
            normalized_updates[key] = normalize_ai_provider(normalized_updates[key])

    # Keep HEADLESS and NAUKRI_HEADLESS synchronized for backwards compatibility.
    if "NAUKRI_HEADLESS" in normalized_updates:
        nk_bool = _parse_bool(normalized_updates["NAUKRI_HEADLESS"], default=False)
        normalized_updates["NAUKRI_HEADLESS"] = nk_bool
        normalized_updates["HEADLESS"] = nk_bool
    elif "HEADLESS" in normalized_updates:
        nk_bool = _parse_bool(normalized_updates["HEADLESS"], default=False)
        normalized_updates["HEADLESS"] = nk_bool
        normalized_updates["NAUKRI_HEADLESS"] = nk_bool

    headless_keys = {"HEADLESS", *(spec.headless_env_key for spec in all_platforms())}
    allowed = {
        "GEMINI_API_KEY",
        "GEMINI_MODEL",
        "LOCAL_LLM_URL",
        "LOCAL_LLM_MODEL",
        *provider_keys,
        *headless_keys,
    }
    for key, raw_value in normalized_updates.items():
        if key not in allowed:
            continue
        if key in headless_keys:
            val_str = "true" if _parse_bool(raw_value, default=False) else "false"
        elif key == "LOCAL_LLM_URL":
            val_str = normalize_local_llm_url(raw_value)
        else:
            val_str = str(raw_value).strip()
            if key == "GEMINI_API_KEY" and not val_str:
                continue
        set_key(str(paths.env_file), key, val_str, quote_mode="never")
        os.environ[key] = val_str

    return read_env_settings(project_root=paths.project_root)


def save_resume_cache(
    resume_data: dict[str, Any],
    *,
    filename: str = "",
    project_root: Path | None = None,
) -> dict[str, Any]:
    paths = build_paths(project_root)
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "filename": filename,
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "parsed": resume_data,
    }
    tmp_path = paths.resume_file.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp_path.replace(paths.resume_file)
    return payload


def load_resume_cache(project_root: Path | None = None) -> dict[str, Any] | None:
    paths = build_paths(project_root)
    if not paths.resume_file.exists():
        return None
    try:
        data = json.loads(paths.resume_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def clear_resume_cache(project_root: Path | None = None) -> None:
    paths = build_paths(project_root)
    if paths.resume_file.exists():
        paths.resume_file.unlink()


def load_saved_answers(project_root: Path | None = None) -> list[dict[str, str]]:
    """Return the user's own answers to common questions, as `{question, answer}` items."""
    paths = build_paths(project_root)
    try:
        return _clean_answers(json.loads(paths.answers_file.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return []


def save_saved_answers(
    answers: Any, *, project_root: Path | None = None
) -> list[dict[str, str]]:
    cleaned = _clean_answers(answers)
    paths = build_paths(project_root)
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = paths.answers_file.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(cleaned, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp_path.replace(paths.answers_file)
    return cleaned


def _clean_answers(raw: Any) -> list[dict[str, str]]:
    """Drop incomplete rows, and keep the last answer when a question is repeated."""
    if not isinstance(raw, list):
        raise ValueError("Answers must be a list.")
    by_question: dict[str, dict[str, str]] = {}
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("Each answer needs a question and an answer.")
        question = " ".join(str(item.get("question") or "").split())
        answer = str(item.get("answer") or "").strip()
        if question and answer:
            by_question[question.lower()] = {"question": question, "answer": answer}
    return list(by_question.values())


# Naukri's chat opens with this greeting, sometimes with the first question right after it.
_GREETING = re.compile(
    r"^hi\b[^,]*,\s*thank you for showing interest\.\s*"
    r"kindly answer all the recruiter.?s questions to successfully apply for the job\.?\s*",
    re.IGNORECASE,
)
# Recorded when a field has no label: its form name, or only its type.
_FIELD_NAME = re.compile(r"^(?=\S*[._\[])\S+$")
_NOT_QUESTIONS = frozenset(
    {
        *("text", "number", "textarea", "select", "radio", "checkbox"),
        # Wellfound's location step is a fixed choice, so a saved answer would not change it.
        *("i can relocate to (location)", "update your location preferences"),
    }
)


def _clean_guess_question(raw: Any) -> str:
    """Return the readable question, or "" when there is nothing the user could review."""
    question = _GREETING.sub("", " ".join(str(raw or "").split())).rstrip(" *")
    if question.lower() in _NOT_QUESTIONS or _FIELD_NAME.match(question):
        return ""
    return question


def _question_key(question: str) -> str:
    return " ".join(question.lower().split()).rstrip(" *?:.")


class JobStore:
    """SQLite persistence for job history, 24-hour safety cap tracking, and guessed answers."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        self._init_guesses()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS applications (
                    job_id TEXT NOT NULL,
                    platform TEXT NOT NULL DEFAULT 'naukri',
                    title TEXT NOT NULL,
                    company TEXT NOT NULL,
                    url TEXT NOT NULL,
                    location TEXT DEFAULT '',
                    salary TEXT DEFAULT '',
                    status TEXT NOT NULL,
                    detail TEXT DEFAULT '',
                    qa_json TEXT DEFAULT '[]',
                    search_url TEXT DEFAULT '',
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (platform, job_id)
                )
                """
            )
            self._migrate_applications_schema()
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_applications_status_updated
                ON applications (status, updated_at)
                """
            )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_applications_platform_status_updated
                ON applications (platform, status, updated_at)
                """
            )

    def _migrate_applications_schema(self) -> None:
        """Idempotently migrate legacy applications table to include platform and composite PK."""
        rows = self._conn.execute("PRAGMA table_info(applications)").fetchall()
        if not rows:
            return
        col_names = {str(r["name"]) for r in rows}
        pk_cols = [
            str(r["name"])
            for r in sorted(rows, key=lambda r: int(r["pk"]))
            if int(r["pk"]) > 0
        ]
        if "platform" in col_names and pk_cols == ["platform", "job_id"]:
            return

        platform_expr = (
            "COALESCE(NULLIF(LOWER(TRIM(platform)), ''), 'naukri')"
            if "platform" in col_names
            else "'naukri'"
        )
        self._conn.execute("DROP TABLE IF EXISTS applications_new")
        self._conn.execute(
            """
            CREATE TABLE applications_new (
                job_id TEXT NOT NULL,
                platform TEXT NOT NULL DEFAULT 'naukri',
                title TEXT NOT NULL,
                company TEXT NOT NULL,
                url TEXT NOT NULL,
                location TEXT DEFAULT '',
                salary TEXT DEFAULT '',
                status TEXT NOT NULL,
                detail TEXT DEFAULT '',
                qa_json TEXT DEFAULT '[]',
                search_url TEXT DEFAULT '',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (platform, job_id)
            )
            """
        )
        self._conn.execute(
            f"""
            INSERT OR REPLACE INTO applications_new (
                job_id, platform, title, company, url, location, salary,
                status, detail, qa_json, search_url, updated_at
            )
            SELECT
                job_id,
                {platform_expr},
                title,
                company,
                url,
                location,
                salary,
                status,
                detail,
                qa_json,
                search_url,
                updated_at
            FROM applications
            """
        )
        self._conn.execute("DROP TABLE applications")
        self._conn.execute("ALTER TABLE applications_new RENAME TO applications")

    def _init_guesses(self) -> None:
        """Create the guesses table, filling it once from the job history."""
        exists_sql = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'guessed_questions'"
        if self._conn.execute(exists_sql).fetchone():
            return
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            if self._conn.execute(exists_sql).fetchone():
                return  # Another connection created it while this one waited.
            self._conn.execute(
                """
                CREATE TABLE guessed_questions (
                    question_key TEXT PRIMARY KEY,
                    question TEXT NOT NULL,
                    answer TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    times_asked INTEGER NOT NULL DEFAULT 1,
                    last_seen TIMESTAMP NOT NULL,
                    dismissed INTEGER NOT NULL DEFAULT 0,
                    saved_as TEXT NOT NULL DEFAULT ''
                )
                """
            )
            rows = self._conn.execute(
                "SELECT platform, qa_json, updated_at FROM applications ORDER BY updated_at, rowid"
            ).fetchall()
            for row in rows:
                try:
                    qa = json.loads(row["qa_json"] or "[]")
                except json.JSONDecodeError:
                    continue
                self._add_guesses(str(row["platform"]), qa, seen_at=row["updated_at"])

    def _add_guesses(
        self, platform: str, qa: list[dict[str, Any]], *, seen_at: str | None = None
    ) -> None:
        guesses: dict[str, tuple[str, str]] = {}
        for item in qa:
            if item.get("source") != "guess":
                continue
            question = _clean_guess_question(item.get("question"))
            answer = str(item.get("answer") or "").strip()
            if question and answer and answer.lower() != question.lower():
                guesses[_question_key(question)] = (question, answer)
        self._conn.executemany(
            """
            INSERT INTO guessed_questions (question_key, question, answer, platform, last_seen)
            VALUES (?, ?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP))
            ON CONFLICT(question_key) DO UPDATE SET
                question = excluded.question,
                answer = excluded.answer,
                platform = excluded.platform,
                last_seen = excluded.last_seen,
                times_asked = times_asked + 1
            """,
            [(key, q, a, platform, seen_at) for key, (q, a) in guesses.items()],
        )

    def list_guesses(self, saved_answers: list[dict[str, str]]) -> list[dict[str, Any]]:
        """Return guesses to review, most asked first.

        A guess is hidden only while its saved answer exists, so deleting that answer brings it back.
        """
        saved_keys = {_question_key(item["question"]) for item in saved_answers}
        rows = self._conn.execute(
            """
            SELECT question_key AS key, question, answer, platform, times_asked, last_seen, saved_as
            FROM guessed_questions
            WHERE dismissed = 0
            ORDER BY times_asked DESC, last_seen DESC, question_key
            """
        ).fetchall()
        guesses = [dict(row) for row in rows]
        return [g for g in guesses if not {g["key"], g.pop("saved_as")} & saved_keys]

    def has_guess(self, key: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM guessed_questions WHERE question_key = ?", (key,)
        ).fetchone()
        return row is not None

    def mark_guess_saved(self, key: str, question: str) -> None:
        """Link a guess to its saved answer, whose question the user may have reworded."""
        with self._conn:
            self._conn.execute(
                "UPDATE guessed_questions SET saved_as = ? WHERE question_key = ?",
                (_question_key(question), key),
            )

    def dismiss_guess(self, key: str) -> bool:
        with self._conn:
            cursor = self._conn.execute(
                "UPDATE guessed_questions SET dismissed = 1 WHERE question_key = ?", (key,)
            )
            return cursor.rowcount > 0

    def should_skip(self, job_id: str, *, platform: str = "naukri") -> bool:
        """Return True if this job was already applied or confirmed external on this platform."""
        norm_platform = normalize_platform(platform) or "naukri"
        row = self._conn.execute(
            "SELECT status FROM applications WHERE platform = ? AND job_id = ? LIMIT 1",
            (norm_platform, job_id),
        ).fetchone()
        if row is None:
            return False
        return str(row["status"]) in SKIP_ON_RERUN_STATUSES

    def record(
        self,
        *,
        job_id: str,
        title: str,
        company: str,
        url: str,
        status: ApplyStatus,
        platform: str = "naukri",
        detail: str = "",
        location: str = "",
        salary: str = "",
        qa: list[dict[str, Any]] | None = None,
        search_url: str = "",
    ) -> None:
        if status not in VALID_STATUSES:
            raise ValueError(f"Invalid status {status!r}")
        norm_platform = normalize_platform(platform) or "naukri"
        qa_json = json.dumps(qa or [], ensure_ascii=False)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO applications (
                    job_id, platform, title, company, url, location, salary,
                    status, detail, qa_json, search_url, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(platform, job_id) DO UPDATE SET
                    title = excluded.title,
                    company = excluded.company,
                    url = excluded.url,
                    location = excluded.location,
                    salary = excluded.salary,
                    status = excluded.status,
                    detail = excluded.detail,
                    qa_json = excluded.qa_json,
                    search_url = excluded.search_url,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    job_id,
                    norm_platform,
                    title,
                    company,
                    url,
                    location,
                    salary,
                    status,
                    detail,
                    qa_json,
                    search_url,
                ),
            )
            self._add_guesses(norm_platform, qa or [])

    def count_applied_last_24h(self, platform: str | None = None) -> int:
        norm_platform = normalize_platform(platform, allow_all=True)
        if norm_platform and norm_platform != "ALL":
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS total
                FROM applications
                WHERE status = 'APPLIED'
                  AND platform = ?
                  AND updated_at >= datetime('now', '-24 hours')
                """,
                (norm_platform,),
            ).fetchone()
        else:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS total
                FROM applications
                WHERE status = 'APPLIED'
                  AND updated_at >= datetime('now', '-24 hours')
                """
            ).fetchone()
        return int(row["total"]) if row is not None else 0

    def list_jobs(
        self,
        *,
        status: str | None = None,
        platform: str | None = None,
        query: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []

        if status and status != "ALL":
            if status not in VALID_STATUSES:
                raise ValueError(f"Invalid status filter: {status!r}")
            clauses.append("status = ?")
            params.append(status)

        norm_platform = normalize_platform(platform, allow_all=True)
        if norm_platform and norm_platform != "ALL":
            clauses.append("platform = ?")
            params.append(norm_platform)

        if query and query.strip():
            term = f"%{query.strip()}%"
            clauses.append("(title LIKE ? OR company LIKE ? OR detail LIKE ?)")
            params.extend([term, term, term])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        safe_limit = max(1, min(int(limit), 1000))
        params.append(safe_limit)

        rows = self._conn.execute(
            f"""
            SELECT job_id, platform, title, company, url, location, salary,
                   status, detail, qa_json, search_url, updated_at
            FROM applications
            {where_sql}
            ORDER BY updated_at DESC, rowid DESC
            LIMIT ?
            """,
            params,
        ).fetchall()

        results: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                item["qa"] = json.loads(item.pop("qa_json") or "[]")
            except json.JSONDecodeError:
                item["qa"] = []
            results.append(item)
        return results

    def get_counts(self, *, platform: str | None = None) -> dict[str, int]:
        counts: dict[str, int] = {status: 0 for status in sorted(VALID_STATUSES)}
        norm_platform = normalize_platform(platform, allow_all=True)
        if norm_platform and norm_platform != "ALL":
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM applications WHERE platform = ? GROUP BY status",
                (norm_platform,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM applications GROUP BY status"
            ).fetchall()
        total = 0
        for row in rows:
            st = str(row["status"])
            cnt = int(row["cnt"])
            counts[st] = cnt
            total += cnt
        counts["TOTAL"] = total
        return counts

    def delete_job(self, job_id: str, *, platform: str | None = None) -> bool:
        norm_platform = normalize_platform(platform)
        with self._conn:
            if norm_platform:
                cursor = self._conn.execute(
                    "DELETE FROM applications WHERE platform = ? AND job_id = ?",
                    (norm_platform, job_id),
                )
            else:
                cursor = self._conn.execute(
                    "DELETE FROM applications WHERE job_id = ?",
                    (job_id,),
                )
            return cursor.rowcount > 0

    def clear_jobs(
        self,
        status: str | None = None,
        *,
        platform: str | None = None,
    ) -> int:
        clauses: list[str] = []
        params: list[Any] = []
        if status and status != "ALL":
            if status not in VALID_STATUSES:
                raise ValueError(f"Invalid status: {status!r}")
            clauses.append("status = ?")
            params.append(status)

        norm_platform = normalize_platform(platform, allow_all=True)
        if norm_platform and norm_platform != "ALL":
            clauses.append("platform = ?")
            params.append(norm_platform)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._conn:
            cursor = self._conn.execute(
                f"DELETE FROM applications {where_sql}",
                params,
            )
            return int(cursor.rowcount)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> JobStore:
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()
