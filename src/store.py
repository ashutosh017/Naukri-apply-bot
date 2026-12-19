"""Persistence layer: SQLite application history, parsed resume cache, and .env settings."""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, get_args

from dotenv import dotenv_values, load_dotenv, set_key

ApplyStatus = Literal[
    "APPLIED",
    "ALREADY_APPLIED",
    "SKIPPED_EXTERNAL",
    "SKIPPED_UNAVAILABLE",
    "FAILED",
]

VALID_STATUSES: frozenset[str] = frozenset(get_args(ApplyStatus))
SKIP_ON_RERUN_STATUSES: frozenset[str] = frozenset(
    {"APPLIED", "ALREADY_APPLIED", "SKIPPED_EXTERNAL"}
)

_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}


@dataclass(frozen=True, slots=True)
class AppPaths:
    """Resolved workspace and state file locations."""

    project_root: Path
    state_dir: Path
    auth_file: Path
    db_file: Path
    resume_file: Path
    log_file: Path
    env_file: Path


def get_project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def build_paths(project_root: Path | None = None) -> AppPaths:
    root = (project_root or get_project_root()).resolve()
    state_dir = root / "state"
    return AppPaths(
        project_root=root,
        state_dir=state_dir,
        auth_file=state_dir / "auth.json",
        db_file=state_dir / "app.db",
        resume_file=state_dir / "resume.json",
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
    headless: bool = False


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

    headless_raw = file_vals.get("HEADLESS")
    if headless_raw is None:
        headless_raw = os.getenv("HEADLESS")

    return EnvSettings(
        gemini_api_key=_get("GEMINI_API_KEY"),
        gemini_model=_get("GEMINI_MODEL"),
        headless=_parse_bool(headless_raw, default=False),
    )


def save_env_settings(
    updates: dict[str, Any],
    project_root: Path | None = None,
) -> EnvSettings:
    paths = build_paths(project_root)
    paths.env_file.parent.mkdir(parents=True, exist_ok=True)
    if not paths.env_file.exists():
        paths.env_file.write_text("", encoding="utf-8")

    allowed = {"GEMINI_API_KEY", "GEMINI_MODEL", "HEADLESS"}
    for key, raw_value in updates.items():
        if key not in allowed or raw_value is None:
            continue
        if key == "HEADLESS":
            val_str = "true" if _parse_bool(raw_value, default=False) else "false"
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


class JobStore:
    """SQLite persistence for applied/skipped jobs and 24-hour safety cap tracking."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS applications (
                    job_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    company TEXT NOT NULL,
                    url TEXT NOT NULL,
                    location TEXT DEFAULT '',
                    salary TEXT DEFAULT '',
                    status TEXT NOT NULL,
                    detail TEXT DEFAULT '',
                    qa_json TEXT DEFAULT '[]',
                    search_url TEXT DEFAULT '',
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_applications_status_updated
                ON applications (status, updated_at)
                """
            )

    def should_skip(self, job_id: str) -> bool:
        """Return True if this job was already applied or confirmed external."""
        row = self._conn.execute(
            "SELECT status FROM applications WHERE job_id = ? LIMIT 1",
            (job_id,),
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
        detail: str = "",
        location: str = "",
        salary: str = "",
        qa: list[dict[str, Any]] | None = None,
        search_url: str = "",
    ) -> None:
        if status not in VALID_STATUSES:
            raise ValueError(f"Invalid status {status!r}")
        qa_json = json.dumps(qa or [], ensure_ascii=False)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO applications (
                    job_id, title, company, url, location, salary,
                    status, detail, qa_json, search_url, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(job_id) DO UPDATE SET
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

    def count_applied_last_24h(self) -> int:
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

        if query and query.strip():
            term = f"%{query.strip()}%"
            clauses.append("(title LIKE ? OR company LIKE ? OR detail LIKE ?)")
            params.extend([term, term, term])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        safe_limit = max(1, min(int(limit), 1000))
        params.append(safe_limit)

        rows = self._conn.execute(
            f"""
            SELECT job_id, title, company, url, location, salary,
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

    def get_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {status: 0 for status in sorted(VALID_STATUSES)}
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

    def delete_job(self, job_id: str) -> bool:
        with self._conn:
            cursor = self._conn.execute(
                "DELETE FROM applications WHERE job_id = ?",
                (job_id,),
            )
            return cursor.rowcount > 0

    def clear_jobs(self, status: str | None = None) -> int:
        with self._conn:
            if status and status != "ALL":
                if status not in VALID_STATUSES:
                    raise ValueError(f"Invalid status: {status!r}")
                cursor = self._conn.execute(
                    "DELETE FROM applications WHERE status = ?",
                    (status,),
                )
            else:
                cursor = self._conn.execute("DELETE FROM applications")
            return int(cursor.rowcount)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> JobStore:
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()
