"""Shared Playwright bot utilities, pacing models, access-block checks, and login manager."""

from __future__ import annotations

import json
import logging
import queue
import random
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from playwright.sync_api import Locator, Page, sync_playwright

from src.gemini_ai import ScreeningDecision

logger = logging.getLogger(__name__)

DEFAULT_VIEWPORT = {"width": 1366, "height": 768}
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

MIN_SAFE_DELAY_FLOOR = 2.0

# Bot-check pages are short. Longer pages, such as job descriptions, can mention these words.
MAX_BLOCK_PAGE_CHARS = 1_500

ACCESS_BLOCK_MARKERS = (
    "access denied",
    "you don't have permission to access",
    "errors.edgesuite.net",
    "verify you are human",
    "please verify you are a human",
    "unusual traffic",
    "too many requests",
    "captcha",
    "datadome",
    "cf-turnstile",
    "checking your browser before accessing",
    "just a moment...",
    "attention required! | cloudflare",
)

AnswerFn = Callable[
    [str, list[str] | None, str, dict[str, Any], list[dict[str, str]]],
    ScreeningDecision,
]
NoteFn = Callable[[dict[str, Any], str], str]
StatusCallback = Callable[[dict[str, Any]], None]


@dataclass(slots=True)
class SafetyPacing:
    """Human-like delays and safety caps shared across platforms."""

    min_delay_seconds: float = 0.0
    max_delay_seconds: float = 0.0
    batch_pause_every: int = 10
    batch_pause_min_seconds: float = 0.0
    batch_pause_max_seconds: float = 0.0
    max_applications_per_day: int = 0
    max_pages: int = 0
    headless: bool = False
    enforce_safety_floor: bool = False

    def normalized(self) -> SafetyPacing:
        min_d = float(self.min_delay_seconds)
        if self.enforce_safety_floor:
            min_d = max(MIN_SAFE_DELAY_FLOOR, min_d)
        else:
            min_d = max(0.0, min_d)
        max_d = max(min_d, float(self.max_delay_seconds))
        daily_cap = max(0, int(self.max_applications_per_day))
        pages_cap = max(0, int(self.max_pages))
        batch_every = max(1, int(self.batch_pause_every))
        b_min = max(0.0, float(self.batch_pause_min_seconds))
        b_max = max(b_min, float(self.batch_pause_max_seconds))
        return SafetyPacing(
            min_delay_seconds=min_d,
            max_delay_seconds=max_d,
            batch_pause_every=batch_every,
            batch_pause_min_seconds=b_min,
            batch_pause_max_seconds=b_max,
            max_applications_per_day=daily_cap,
            max_pages=pages_cap,
            headless=bool(self.headless),
            enforce_safety_floor=self.enforce_safety_floor,
        )


@dataclass(slots=True)
class JobCard:
    job_id: str
    title: str
    company: str
    experience: str
    salary: str
    location: str
    job_url: str


@dataclass(slots=True)
class RunStats:
    pages_visited: int = 0
    discovered: int = 0
    skipped_seen: int = 0
    applied: int = 0
    already_applied: int = 0
    skipped_external: int = 0
    skipped_unavailable: int = 0
    failed: int = 0
    stopped_reason: str = ""
    session_valid: bool = True
    blocked: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "pages_visited": self.pages_visited,
            "discovered": self.discovered,
            "skipped_seen": self.skipped_seen,
            "applied": self.applied,
            "already_applied": self.already_applied,
            "skipped_external": self.skipped_external,
            "skipped_unavailable": self.skipped_unavailable,
            "failed": self.failed,
            "stopped_reason": self.stopped_reason,
            "session_valid": self.session_valid,
            "blocked": self.blocked,
        }

    def merge(self, other: RunStats) -> RunStats:
        return RunStats(
            pages_visited=self.pages_visited + other.pages_visited,
            discovered=self.discovered + other.discovered,
            skipped_seen=self.skipped_seen + other.skipped_seen,
            applied=self.applied + other.applied,
            already_applied=self.already_applied + other.already_applied,
            skipped_external=self.skipped_external + other.skipped_external,
            skipped_unavailable=self.skipped_unavailable + other.skipped_unavailable,
            failed=self.failed + other.failed,
            stopped_reason=other.stopped_reason or self.stopped_reason,
            session_valid=self.session_valid and other.session_valid,
            blocked=self.blocked or other.blocked,
        )


def first_text(root: Locator | Page, selectors: tuple[str, ...], default: str = "") -> str:
    for selector in selectors:
        try:
            locs = root.locator(selector)
            for idx in range(min(locs.count(), 4)):
                text = locs.nth(idx).inner_text(timeout=1_500).strip()
                if text:
                    return text
        except Exception:  # noqa: BLE001
            continue
    return default


def detect_access_block(page: Page, platform_label: str = "Naukri") -> str | None:
    """Detect WAF / Akamai / DataDome / Cloudflare Turnstile blocks or CAPTCHA screens."""
    try:
        url_lower = (page.url or "").lower()
    except Exception:  # noqa: BLE001
        url_lower = ""
    try:
        title = page.title().strip().lower()
    except Exception:  # noqa: BLE001
        title = ""
    try:
        body = page.locator("body").inner_text(timeout=2_000).lower()
    except Exception:  # noqa: BLE001
        body = ""
    try:
        # Only visible ones: sites also load these invisibly on normal pages.
        has_challenge_frame = (
            page.locator(
                "iframe[src*='captcha-delivery']:visible, iframe[src*='datadome']:visible, "
                "iframe[src*='challenges.cloudflare.com']:visible, .cf-turnstile:visible, "
                "iframe[src*='recaptcha'][title*='challenge']:visible, "
                "iframe[src*='hcaptcha.com'][title*='challenge']:visible"
            ).count()
            > 0
        )
    except Exception:  # noqa: BLE001
        has_challenge_frame = False

    if has_challenge_frame:
        return (
            f"{platform_label} showed a protection screen ('bot challenge'). "
            "Stopping immediately to protect your account."
        )

    combined = f"{url_lower}\n{title}"
    if len(body) <= MAX_BLOCK_PAGE_CHARS:
        combined = f"{combined}\n{body}"
    for marker in ACCESS_BLOCK_MARKERS:
        if marker in combined:
            return (
                f"{platform_label} showed a protection screen ('{marker}'). "
                "Stopping immediately to protect your account."
            )
    return None


def is_element_actionable(loc: Locator) -> bool:
    try:
        if loc.count() == 0 or not loc.is_visible():
            return False
        return bool(
            loc.evaluate(
                """(el) => {
                    const style = window.getComputedStyle(el);
                    if (
                        style.display === 'none' ||
                        style.visibility === 'hidden' ||
                        style.pointerEvents === 'none'
                    ) {
                        return false;
                    }
                    if (el.disabled || el.getAttribute('aria-disabled') === 'true') {
                        return false;
                    }
                    return !el.closest(
                        '.disabled, [disabled], [aria-disabled="true"], .visibility-hidden, .d-none'
                    );
                }"""
            )
        )
    except Exception:  # noqa: BLE001
        return False


def interruptible_sleep(
    seconds: float,
    reason: str,
    *,
    stop_event: threading.Event,
    sleep_fn: Callable[[float], None],
    emit_fn: Callable[..., None],
) -> bool:
    """Sleep in 1s increments so UI shows countdown and Stop responds immediately."""
    remaining = int(round(max(0.0, seconds)))
    if remaining <= 0:
        emit_fn(countdown_seconds=None)
        return not stop_event.is_set()

    while remaining > 0:
        if stop_event.is_set():
            emit_fn(countdown_seconds=None)
            return False
        emit_fn(
            phase="waiting",
            message=f"{reason} ({remaining}s)",
            countdown_seconds=remaining,
        )
        step = min(1.0, float(remaining))
        sleep_fn(step)
        remaining -= 1
    emit_fn(countdown_seconds=None)
    return not stop_event.is_set()


def human_delay(
    pacing: SafetyPacing,
    label: str,
    *,
    stop_event: threading.Event,
    sleep_fn: Callable[[float], None],
    emit_fn: Callable[..., None],
) -> bool:
    delay = random.uniform(pacing.min_delay_seconds, pacing.max_delay_seconds)
    return interruptible_sleep(
        delay,
        label,
        stop_event=stop_event,
        sleep_fn=sleep_fn,
        emit_fn=emit_fn,
    )


class PlatformLoginManager:
    """Manages an interactive headed Chromium window for signing into a job platform."""

    def __init__(
        self,
        *,
        platform: str,
        platform_label: str,
        login_url: str,
        auth_path: Path,
        logged_in_check: Callable[[str], bool] | None = None,
    ) -> None:
        self.platform = platform
        self.platform_label = platform_label
        self.login_url = login_url
        self.auth_path = Path(auth_path).resolve()
        self._logged_in_check = logged_in_check or (lambda _url: False)
        self._lock = threading.Lock()
        self._status = "idle"
        self._message = ""
        self._current_url = ""
        self._cmd_queue: queue.Queue[str] | None = None
        self._result_queue: queue.Queue[tuple[bool, str]] | None = None
        self._thread: threading.Thread | None = None

    def start_login(self) -> tuple[bool, str]:
        with self._lock:
            if self._status in {"launching", "awaiting_login", "saving"}:
                return False, f"A {self.platform_label} login browser window is already open."
            self._status = "launching"
            self._message = f"Opening Chromium at {self.platform_label} login..."
            self._current_url = self.login_url
            cmd_q: queue.Queue[str] = queue.Queue()
            res_q: queue.Queue[tuple[bool, str]] = queue.Queue()
            self._cmd_queue = cmd_q
            self._result_queue = res_q
            self._thread = threading.Thread(
                target=self._run_browser,
                args=(cmd_q, res_q),
                daemon=True,
            )
            self._thread.start()

        try:
            return res_q.get(timeout=25.0)
        except queue.Empty:
            return False, f"Timed out launching Chromium for {self.platform_label} login."

    def save_session(self) -> tuple[bool, str]:
        with self._lock:
            if self._status != "awaiting_login" or not self._cmd_queue or not self._result_queue:
                return (
                    False,
                    f"No active {self.platform_label} login window. Click 'Sign in to {self.platform_label}' first.",
                )
            self._status = "saving"
            cmd_q = self._cmd_queue
            res_q = self._result_queue

        cmd_q.put("save")
        try:
            return res_q.get(timeout=20.0)
        except queue.Empty:
            return False, f"Timed out saving {self.platform_label} session."

    def cancel_login(self) -> tuple[bool, str]:
        with self._lock:
            if (
                self._status not in {"launching", "awaiting_login"}
                or not self._cmd_queue
                or not self._result_queue
            ):
                return False, f"No active {self.platform_label} login window."
            cmd_q = self._cmd_queue
            res_q = self._result_queue

        cmd_q.put("cancel")
        try:
            return res_q.get(timeout=10.0)
        except queue.Empty:
            return True, "Login window closed."

    def _run_browser(
        self,
        cmd_q: queue.Queue[str],
        res_q: queue.Queue[tuple[bool, str]],
    ) -> None:
        self.auth_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(
                    headless=False,
                    args=["--disable-blink-features=AutomationControlled"],
                )
                context = browser.new_context(
                    viewport=DEFAULT_VIEWPORT,
                    user_agent=DEFAULT_USER_AGENT,
                )
                context.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
                )
                page = context.new_page()
                try:
                    page.goto(self.login_url, wait_until="domcontentloaded", timeout=45_000)
                    with self._lock:
                        self._status = "awaiting_login"
                        self._current_url = page.url
                        self._message = (
                            f"Sign in to {self.platform_label} in the browser window, "
                            "then click 'Save Session'."
                        )
                    res_q.put((True, self._message))

                    while True:
                        try:
                            cmd = cmd_q.get(timeout=0.5)
                        except queue.Empty:
                            if page.is_closed():
                                with self._lock:
                                    self._status = "idle"
                                    self._message = "Login window was closed before saving."
                                return
                            with self._lock:
                                self._current_url = page.url
                                if self._logged_in_check(page.url):
                                    self._message = "Login detected! Click 'Save Session' to store cookies."
                            continue

                        if cmd == "save":
                            current_url = page.url
                            state = context.storage_state(path=str(self.auth_path))
                            cookie_count = len(state.get("cookies", []))
                            msg = f"Saved {self.platform_label} session ({cookie_count} cookies)."
                            with self._lock:
                                self._status = "idle"
                                self._current_url = current_url
                                self._message = msg
                            res_q.put((True, msg))
                            return

                        if cmd == "cancel":
                            cancel_msg = f"{self.platform_label} sign-in cancelled."
                            with self._lock:
                                self._status = "idle"
                                self._message = cancel_msg
                            res_q.put((True, cancel_msg))
                            return
                finally:
                    for closer in (context.close, browser.close):
                        try:
                            closer()
                        except Exception:  # noqa: BLE001
                            pass
        except Exception as exc:  # noqa: BLE001
            err = f"Browser launch error: {exc}"
            with self._lock:
                self._status = "error"
                self._message = err
            try:
                res_q.put_nowait((False, err))
            except queue.Full:
                pass

    def shutdown(self) -> None:
        with self._lock:
            if self._cmd_queue is not None and self._status in {"launching", "awaiting_login"}:
                self._cmd_queue.put("cancel")
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=4.0)

    def get_status(self) -> dict[str, Any]:
        exists = self.auth_path.exists()
        cookie_count = 0
        updated_at: str | None = None
        if exists:
            try:
                stat = self.auth_path.stat()
                updated_at = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).strftime(
                    "%Y-%m-%d %H:%M:%S UTC"
                )
                raw = json.loads(self.auth_path.read_text(encoding="utf-8"))
                cookie_count = len(raw.get("cookies", []))
            except Exception:  # noqa: BLE001
                pass

        with self._lock:
            return {
                "platform": self.platform,
                "auth_exists": exists,
                "cookie_count": cookie_count,
                "updated_at": updated_at,
                "login_status": self._status,
                "login_message": self._message,
                "current_url": self._current_url,
            }
