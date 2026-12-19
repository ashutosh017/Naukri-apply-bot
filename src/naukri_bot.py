"""Playwright Naukri.com auto-apply engine, anti-block pacing, and login manager."""

from __future__ import annotations

import logging
import queue
import random
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

from playwright.sync_api import (
    BrowserContext,
    Locator,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

from src import gemini_ai
from src.gemini_ai import ParsedResume, ScreeningDecision
from src.store import JobStore

logger = logging.getLogger(__name__)

NAUKRI_BASE_URL = "https://www.naukri.com"
NAUKRI_HOMEPAGE_URL = "https://www.naukri.com/mnjuser/homepage"
NAUKRI_LOGIN_URL = "https://www.naukri.com/nlogin/login"
DEFAULT_VIEWPORT = {"width": 1366, "height": 768}
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

MIN_SAFE_DELAY_FLOOR = 2.0
MAX_CHATBOT_TURNS = 12

CARD_CONTAINER_SELECTOR = (
    "article.jobTuple, .srp-jobtuple-wrapper, .cust-job-tuple, [data-job-id]"
)
ALREADY_APPLIED_SELECTORS = (
    "#already-applied",
    ".already-applied",
    "[class*='already-applied']",
    "#already-shared-interest",
    ".already-shared-interest",
)
APPLY_BUTTON_SELECTORS = (
    "#apply-button",
    "button#apply-button",
    "button#company-site-button",
    "button[class*='apply-button']",
    "a[class*='apply-button']",
    "[class*='apply-btn']",
    "button:has-text('Apply')",
    "a:has-text('Apply')",
)
APPLY_CONFIRMATION_SELECTORS = (
    "[class*='apply-message']",
    ".applied-status",
    "[class*='appliedStatus']",
    "[class*='applySuccess']",
    "[class*='apply-success']",
    "[class*='success']",
    ".applied-job-content",
    ".acp-header-container .job-title-text",
    ".acp-container .job-title-text",
)
APPLY_CONFIRMATION_PHRASES = (
    "successfully applied",
    "you have successfully applied",
    "applied successfully",
    "you have applied",
    "you've applied",
    "application submitted",
    "application has been submitted",
    "thank you for applying",
    "already applied to this job",
    'applied to "',
)
APPLY_ERROR_PHRASES = (
    "something went wrong",
    "unable to apply",
    "could not apply",
    "application failed",
)
DRAWER_SUBMIT_SELECTORS = (
    "button:has-text('Save')",
    "button:has-text('Next')",
    "button:has-text('Submit')",
    "button:has-text('Continue')",
    "button:has-text('Apply')",
    "button:has-text('Confirm')",
    ".send:not(.disabled) .sendMsg",
    ".sendMsg",
    "button[type='submit']",
)
CHATBOT_DRAWER_SELECTORS = (
    ".chatbot_Drawer",
    "[class*='chatbot_Drawer']",
    "[class*='apply-modal']",
    "[class*='chatbot']",
)
JD_SNIPPET_SELECTORS = (
    "section.styles_job-desc-container__txpYf",
    "div.styles_JDC__dang-inner-html__h0K4t",
    "section[class*='job-desc']",
    "div[class*='job-desc']",
    ".job-desc",
)
NEXT_PAGE_SELECTORS = (
    "a:has-text('Next')",
    "button:has-text('Next')",
    "a[class*='next']",
    "[class*='pagination'] a:last-child",
)

_MARKDOWN_LINK_RE = re.compile(r"^\[([^\]]+)\]\((https?://[^)\s]+)\)$")
_JOB_ID_FROM_URL_RE = re.compile(r"-(\d{6,})(?:\?|$|/)")

AnswerFn = Callable[
    [str, list[str] | None, str, dict[str, Any], list[dict[str, str]]],
    ScreeningDecision,
]
StatusCallback = Callable[[dict[str, Any]], None]


def normalize_naukri_url(raw_url: str) -> str:
    """Validate and normalize a Naukri search/listing URL."""
    cleaned = (raw_url or "").strip()
    match = _MARKDOWN_LINK_RE.match(cleaned)
    if match:
        cleaned = match.group(2).strip()
    if cleaned and not cleaned.startswith(("http://", "https://")):
        cleaned = f"https://{cleaned}"
    parsed = urlparse(cleaned)
    host = parsed.netloc.lower()
    if parsed.scheme not in {"http", "https"} or not host:
        raise ValueError("Please enter a valid Naukri URL (e.g. https://www.naukri.com/...).")
    if not (host == "naukri.com" or host.endswith(".naukri.com")):
        raise ValueError("URL must be a naukri.com link.")
    return cleaned


def extract_job_id_from_url(job_url: str) -> str:
    match = _JOB_ID_FROM_URL_RE.search(job_url)
    if match:
        return match.group(1)
    return re.sub(r"[^a-zA-Z0-9]", "", job_url)[-16:] or "job"


def is_external_url(url: str) -> bool:
    if not url:
        return False
    parsed = urlparse(url)
    if parsed.scheme in {"about", "javascript", "data", ""}:
        return False
    if not parsed.netloc:
        return False
    host = parsed.netloc.lower()
    return not (host == "naukri.com" or host.endswith(".naukri.com"))


def _first_text(root: Locator | Page, selectors: tuple[str, ...], default: str = "") -> str:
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


def detect_access_block(page: Page) -> str | None:
    """Detect WAF / Akamai block, CAPTCHA, or rate-limiting responses."""
    markers = (
        "access denied",
        "you don't have permission to access",
        "errors.edgesuite.net",
        "verify you are human",
        "unusual traffic",
        "too many requests",
        "captcha",
    )
    try:
        title = page.title().strip().lower()
    except Exception:  # noqa: BLE001
        title = ""
    try:
        body = page.locator("body").inner_text(timeout=2_000).lower()
    except Exception:  # noqa: BLE001
        body = ""

    combined = f"{title}\n{body}"
    for marker in markers:
        if marker in combined:
            return (
                f"Naukri showed a protection screen ('{marker}'). "
                "Stopping immediately to protect your account."
            )
    return None


def is_login_redirect(page: Page) -> bool:
    url = (page.url or "").lower()
    if "nlogin" in url or "/login" in url:
        return True
    try:
        login_inputs = page.locator(
            "form[name='login-form'], input[placeholder*='Username'], input[placeholder*='Email ID']"
        )
        if login_inputs.count() > 0 and login_inputs.first.is_visible():
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


@dataclass(slots=True)
class SafetyPacing:
    """Human-like delays and safety caps to keep the Naukri account safe."""

    min_delay_seconds: float = 4.0
    max_delay_seconds: float = 8.0
    batch_pause_every: int = 10
    batch_pause_min_seconds: float = 20.0
    batch_pause_max_seconds: float = 35.0
    max_applications_per_day: int = 0
    max_pages: int = 0
    headless: bool = False
    enforce_safety_floor: bool = True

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


class NaukriApplyBot:
    """Applies to all eligible internal Naukri jobs from a search URL with safe pacing."""

    def __init__(
        self,
        *,
        search_url: str,
        resume: ParsedResume | dict[str, Any],
        store: JobStore,
        auth_file: Path,
        api_key: str = "",
        gemini_model: str = "",
        pacing: SafetyPacing | None = None,
        answer_fn: AnswerFn | None = None,
        stop_event: threading.Event | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        status_callback: StatusCallback | None = None,
    ) -> None:
        self.search_url = normalize_naukri_url(search_url)
        self.resume = resume if isinstance(resume, dict) else resume.model_dump()
        self.store = store
        self.auth_file = Path(auth_file)
        self.pacing = (pacing or SafetyPacing()).normalized()
        self.stop_event = stop_event or threading.Event()
        self.sleep_fn = sleep_fn
        self.status_callback = status_callback

        if answer_fn is not None:
            self.answer_fn = answer_fn
        else:
            model_opt = gemini_model.strip() or None
            self.answer_fn = lambda q, opts, ftype, meta, hist: gemini_ai.answer_screening_question(
                question=q,
                options=opts,
                field_type=ftype,
                resume=self.resume,
                job_meta=meta,
                qa_history=hist,
                api_key=api_key or None,
                model=model_opt,
            )

    def _emit(self, **fields: Any) -> None:
        if self.status_callback is not None:
            try:
                self.status_callback(fields)
            except Exception:  # noqa: BLE001
                pass

    def _interruptible_sleep(self, seconds: float, reason: str) -> bool:
        """Sleep in 1s increments so UI shows countdown and Stop responds immediately."""
        remaining = int(round(max(0.0, seconds)))
        if remaining <= 0:
            self._emit(countdown_seconds=None)
            return not self.stop_event.is_set()

        while remaining > 0:
            if self.stop_event.is_set():
                self._emit(countdown_seconds=None)
                return False
            self._emit(
                phase="waiting",
                message=f"{reason} ({remaining}s)",
                countdown_seconds=remaining,
            )
            step = min(1.0, float(remaining))
            self.sleep_fn(step)
            remaining -= 1
        self._emit(countdown_seconds=None)
        return not self.stop_event.is_set()

    def _human_delay(self, label: str = "Safe human pacing before next job") -> bool:
        delay = random.uniform(
            self.pacing.min_delay_seconds,
            self.pacing.max_delay_seconds,
        )
        return self._interruptible_sleep(delay, label)

    def run(self) -> RunStats:
        if not self.auth_file.exists():
            msg = "Naukri session not found. Click 'Sign in to Naukri' first."
            logger.error(msg)
            self._emit(phase="error", message=msg)
            return RunStats(session_valid=False, stopped_reason=msg)

        stats = RunStats()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=self.pacing.headless,
                args=["--disable-blink-features=AutomationControlled"],
            )
            context_kwargs: dict[str, Any] = {
                "storage_state": str(self.auth_file),
                "viewport": DEFAULT_VIEWPORT,
                "user_agent": DEFAULT_USER_AGENT,
            }
            context = browser.new_context(**context_kwargs)
            context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
            )
            try:
                stats = self.run_with_context(context)
            finally:
                for closer in (context.close, browser.close):
                    try:
                        closer()
                    except Exception:  # noqa: BLE001
                        pass
        return stats

    def run_with_context(self, context: BrowserContext) -> RunStats:
        stats = RunStats()
        search_page = context.new_page()
        try:
            self._emit(phase="checking_session", message="Verifying Naukri login session...")
            if not self.validate_session(search_page, stats):
                return stats

            self._emit(phase="loading_search", message=f"Opening search URL...")
            if not self._open_search_url(search_page, stats):
                return stats

            seen_in_run: set[str] = set()
            seen_page_signatures: set[tuple[str, ...]] = set()
            applied_since_break = 0

            page_idx = 0
            while True:
                if self.stop_event.is_set():
                    stats.stopped_reason = "Stopped by user."
                    break
                page_idx += 1

                stats.pages_visited += 1
                cards = self.extract_cards_from_current_page(search_page)
                if not cards:
                    if page_idx == 1:
                        logger.info("No job cards found on %s", self.search_url)
                        stats.stopped_reason = "No job listings found on this Naukri URL."
                    else:
                        stats.stopped_reason = "Reached end of search results."
                    break

                signature = tuple(c.job_id for c in cards)
                if signature in seen_page_signatures:
                    stats.stopped_reason = "Reached end of search results."
                    break
                seen_page_signatures.add(signature)
                stats.discovered += len(cards)
                logger.info("Page %d: found %d job cards.", page_idx, len(cards))

                applied_24h = self.store.count_applied_last_24h()
                if (
                    self.pacing.max_applications_per_day > 0
                    and applied_24h >= self.pacing.max_applications_per_day
                ):
                    stats.stopped_reason = (
                        f"Reached daily safety cap ({applied_24h}/"
                        f"{self.pacing.max_applications_per_day} in 24h)."
                    )
                    logger.info(stats.stopped_reason)
                    return stats

                remaining_tabs = self._precheck_page_cards(
                    context, search_page, cards, seen_in_run, stats
                )
                try:
                    if stats.blocked or not stats.session_valid:
                        return stats

                    for card, job_page, prechecked_button in remaining_tabs:
                        if self.stop_event.is_set():
                            stats.stopped_reason = "Stopped by user."
                            break

                        applied_24h = self.store.count_applied_last_24h()
                        if (
                            self.pacing.max_applications_per_day > 0
                            and applied_24h >= self.pacing.max_applications_per_day
                        ):
                            stats.stopped_reason = (
                                f"Reached daily safety cap ({applied_24h}/"
                                f"{self.pacing.max_applications_per_day} in 24h)."
                            )
                            logger.info(stats.stopped_reason)
                            return stats

                        self._scroll_to_job_card(search_page, card)
                        if not self._human_delay("Waiting safely before next job"):
                            stats.stopped_reason = "Stopped by user."
                            return stats

                        was_applied = self._process_job_card(
                            context,
                            card,
                            stats,
                            preopened_page=job_page,
                            prechecked_button=prechecked_button,
                        )
                        if stats.blocked or not stats.session_valid:
                            return stats

                        if was_applied:
                            applied_since_break += 1
                            if applied_since_break >= self.pacing.batch_pause_every:
                                applied_since_break = 0
                                breather = random.uniform(
                                    self.pacing.batch_pause_min_seconds,
                                    self.pacing.batch_pause_max_seconds,
                                )
                                if not self._interruptible_sleep(
                                    breather,
                                    "Taking a natural breather to prevent Naukri rate-limiting",
                                ):
                                    stats.stopped_reason = "Stopped by user."
                                    return stats
                finally:
                    for _, leftover_page, _ in remaining_tabs:
                        try:
                            if not leftover_page.is_closed():
                                leftover_page.close()
                        except Exception:  # noqa: BLE001
                            pass

                if self.stop_event.is_set():
                    stats.stopped_reason = "Stopped by user."
                    break

                if self.pacing.max_pages > 0 and page_idx >= self.pacing.max_pages:
                    stats.stopped_reason = f"Completed {self.pacing.max_pages} search pages."
                    break

                self._emit(phase="paginating", message=f"Checking for page {page_idx + 1}...")
                if not self._advance_to_next_page(search_page):
                    stats.stopped_reason = "Finished all available pages on this link."
                    break
        finally:
            try:
                search_page.close()
            except Exception:  # noqa: BLE001
                pass

        if not stats.stopped_reason:
            stats.stopped_reason = "Finished applying to all eligible jobs."
        return stats

    def _scroll_to_job_card(self, search_page: Page, card: JobCard) -> None:
        """Scroll the search results page to bring the active job card into view."""
        if not card.job_id:
            return
        for selector in (
            f"[data-job-id='{card.job_id}']",
            f"a[href*='{card.job_id}']",
        ):
            try:
                loc = search_page.locator(selector).first
                if loc.count() == 0:
                    continue
                loc.evaluate(
                    "(el) => el.scrollIntoView({ behavior: 'smooth', block: 'center', inline: 'nearest' })"
                )
                return
            except Exception:  # noqa: BLE001
                continue

    def validate_session(self, page: Page, stats: RunStats) -> bool:
        try:
            page.goto(NAUKRI_HOMEPAGE_URL, wait_until="domcontentloaded", timeout=30_000)
            page.wait_for_timeout(1_500)
        except Exception as exc:  # noqa: BLE001
            stats.session_valid = False
            stats.stopped_reason = f"Could not reach Naukri homepage: {exc}"
            logger.error(stats.stopped_reason)
            return False

        if is_login_redirect(page):
            stats.session_valid = False
            stats.stopped_reason = (
                "Naukri session expired. Click 'Sign in to Naukri' to log in again."
            )
            logger.error(stats.stopped_reason)
            return False

        block = detect_access_block(page)
        if block:
            stats.blocked = True
            stats.stopped_reason = block
            logger.error(block)
            return False

        logger.info("Naukri session verified at %s", page.url)
        return True

    def _open_search_url(self, page: Page, stats: RunStats) -> bool:
        try:
            page.goto(self.search_url, wait_until="domcontentloaded", timeout=35_000)
            block = detect_access_block(page)
            if block:
                stats.blocked = True
                stats.stopped_reason = block
                return False
            page.wait_for_selector(CARD_CONTAINER_SELECTOR, timeout=15_000)
            return True
        except PlaywrightTimeoutError:
            block = detect_access_block(page)
            if block:
                stats.blocked = True
                stats.stopped_reason = block
                return False
            try:
                body_text = page.locator("body").inner_text(timeout=2_500).lower()
            except Exception:  # noqa: BLE001
                body_text = ""
            if any(m in body_text for m in ("no results found", "0 jobs", "no jobs found")):
                stats.stopped_reason = "No jobs found on this Naukri search link."
                return False
            stats.stopped_reason = (
                "Could not find job cards on this Naukri link. "
                "Make sure it's a Naukri job search results URL."
            )
            logger.error(stats.stopped_reason)
            return False
        except Exception as exc:  # noqa: BLE001
            stats.stopped_reason = f"Failed to load Naukri URL: {exc}"
            logger.exception(stats.stopped_reason)
            return False

    def extract_cards_from_current_page(self, page: Page) -> list[JobCard]:
        raw_cards = page.locator(CARD_CONTAINER_SELECTOR)
        count = raw_cards.count()
        extracted: list[JobCard] = []
        seen_ids: set[str] = set()
        for idx in range(count):
            parsed = self._parse_single_card(raw_cards.nth(idx))
            if parsed is None or parsed.job_id in seen_ids:
                continue
            seen_ids.add(parsed.job_id)
            extracted.append(parsed)
        return extracted

    def _parse_single_card(self, card_loc: Locator) -> JobCard | None:
        title = ""
        href = ""
        for selector in ("a.title", "a[class*='title']", "h2 a", "a[href*='job-listings']"):
            try:
                link = card_loc.locator(selector).first
                if link.count() > 0:
                    title = link.inner_text(timeout=1_500).strip()
                    href = (link.get_attribute("href") or "").strip()
                    if title and href:
                        break
            except Exception:  # noqa: BLE001
                continue

        if not title or not href:
            return None

        job_url = urljoin(NAUKRI_BASE_URL, href)
        job_id = (card_loc.get_attribute("data-job-id") or "").strip()
        if not job_id:
            try:
                nested = card_loc.locator("[data-job-id]").first
                if nested.count() > 0:
                    job_id = (nested.get_attribute("data-job-id") or "").strip()
            except Exception:  # noqa: BLE001
                pass
        if not job_id:
            job_id = extract_job_id_from_url(job_url)

        company = _first_text(
            card_loc,
            ("a.comp-name", ".comp-name", "a.subTitle", "[class*='comp-name']", "[class*='company']"),
            default="Unknown Company",
        )
        experience = _first_text(card_loc, (".expwdth", ".exp", "[class*='exp']"), default="")
        salary = _first_text(card_loc, (".sal", ".sal-wrap", "[class*='sal']"), default="")
        location = _first_text(card_loc, (".locWdth", ".loc", "[class*='loc']"), default="")

        return JobCard(
            job_id=job_id,
            title=title,
            company=company,
            experience=experience,
            salary=salary,
            location=location,
            job_url=job_url,
        )

    def _advance_to_next_page(self, page: Page) -> bool:
        prev_url = page.url
        for selector in NEXT_PAGE_SELECTORS:
            try:
                loc = page.locator(selector).last
                if loc.count() == 0 or not loc.is_visible():
                    continue
                classes = (loc.get_attribute("class") or "").lower()
                disabled_attr = loc.get_attribute("disabled")
                aria_disabled = (loc.get_attribute("aria-disabled") or "").lower()
                if disabled_attr is not None or aria_disabled == "true" or "disabled" in classes:
                    continue
                txt = loc.inner_text(timeout=1_000).strip().lower()
                if selector.endswith("last-child") and "next" not in txt and not txt.isdigit():
                    href = (loc.get_attribute("href") or "").strip()
                    if not href:
                        continue

                self.sleep_fn(random.uniform(2.0, 4.0))
                loc.click(timeout=8_000)
                page.wait_for_timeout(2_500)
                page.wait_for_selector(CARD_CONTAINER_SELECTOR, timeout=12_000)
                if page.url == prev_url:
                    # Wait a beat in case SPA updates DOM without changing URL
                    page.wait_for_timeout(1_000)
                return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def _precheck_page_cards(
        self,
        context: BrowserContext,
        search_page: Page,
        cards: list[JobCard],
        seen_in_run: set[str],
        stats: RunStats,
    ) -> list[tuple[JobCard, Page, tuple[str, Locator | None]]]:
        """Open unseen jobs on the page 1s apart, close external/already-applied tabs, and return remaining tabs."""
        opened: list[tuple[JobCard, Page]] = []
        for card in cards:
            if self.stop_event.is_set():
                stats.stopped_reason = "Stopped by user."
                break
            if card.job_id in seen_in_run or self.store.should_skip(card.job_id):
                stats.skipped_seen += 1
                continue
            seen_in_run.add(card.job_id)

            if is_external_url(card.job_url):
                self.store.record(
                    job_id=card.job_id,
                    title=card.title,
                    company=card.company,
                    url=card.job_url,
                    location=card.location,
                    salary=card.salary,
                    status="SKIPPED_EXTERNAL",
                    detail="Job link points outside naukri.com.",
                    search_url=self.search_url,
                )
                stats.skipped_external += 1
                continue

            self._scroll_to_job_card(search_page, card)
            job_page = context.new_page()
            try:
                job_page.goto(card.job_url, wait_until="domcontentloaded", timeout=35_000)
                opened.append((card, job_page))
            except Exception as exc:  # noqa: BLE001
                detail = f"Failed to load job page: {exc}"
                logger.warning("Job %s load error: %s", card.job_id, exc)
                self.store.record(
                    job_id=card.job_id,
                    title=card.title,
                    company=card.company,
                    url=card.job_url,
                    location=card.location,
                    salary=card.salary,
                    status="FAILED",
                    detail=detail,
                    search_url=self.search_url,
                )
                stats.failed += 1
                try:
                    job_page.close()
                except Exception:  # noqa: BLE001
                    pass

            if self.stop_event.is_set():
                stats.stopped_reason = "Stopped by user."
                break
            self.sleep_fn(1.0)

        remaining: list[tuple[JobCard, Page]] = []
        for idx, (card, job_page) in enumerate(opened):
            if self.stop_event.is_set() or stats.blocked or not stats.session_valid:
                for _, leftover in opened[idx:]:
                    try:
                        if not leftover.is_closed():
                            leftover.close()
                    except Exception:  # noqa: BLE001
                        pass
                break

            if is_login_redirect(job_page):
                stats.session_valid = False
                stats.stopped_reason = "Naukri session expired mid-run. Please sign in again."
                for _, leftover in opened[idx:]:
                    try:
                        if not leftover.is_closed():
                            leftover.close()
                    except Exception:  # noqa: BLE001
                        pass
                break

            block = detect_access_block(job_page)
            if block:
                stats.blocked = True
                stats.stopped_reason = block
                for _, leftover in opened[idx:]:
                    try:
                        if not leftover.is_closed():
                            leftover.close()
                    except Exception:  # noqa: BLE001
                        pass
                break

            if is_external_url(job_page.url):
                self.store.record(
                    job_id=card.job_id,
                    title=card.title,
                    company=card.company,
                    url=card.job_url,
                    location=card.location,
                    salary=card.salary,
                    status="SKIPPED_EXTERNAL",
                    detail=f"Redirected to external website ({job_page.url}).",
                    search_url=self.search_url,
                )
                stats.skipped_external += 1
                try:
                    job_page.close()
                except Exception:  # noqa: BLE001
                    pass
                continue

            button_kind, apply_btn = self._inspect_apply_button(job_page)
            if button_kind == "EXTERNAL":
                self.store.record(
                    job_id=card.job_id,
                    title=card.title,
                    company=card.company,
                    url=card.job_url,
                    location=card.location,
                    salary=card.salary,
                    status="SKIPPED_EXTERNAL",
                    detail="Requires applying on an external company website.",
                    search_url=self.search_url,
                )
                stats.skipped_external += 1
                logger.info("Skipped external job: %s @ %s", card.title, card.company)
                try:
                    job_page.close()
                except Exception:  # noqa: BLE001
                    pass
                continue

            if button_kind == "ALREADY_APPLIED":
                self.store.record(
                    job_id=card.job_id,
                    title=card.title,
                    company=card.company,
                    url=card.job_url,
                    location=card.location,
                    salary=card.salary,
                    status="ALREADY_APPLIED",
                    detail="Already applied on Naukri.",
                    search_url=self.search_url,
                )
                stats.already_applied += 1
                try:
                    job_page.close()
                except Exception:  # noqa: BLE001
                    pass
                continue

            remaining.append((card, job_page, (button_kind, apply_btn)))

        return remaining

    def _process_job_card(
        self,
        context: BrowserContext,
        card: JobCard,
        stats: RunStats,
        *,
        preopened_page: Page | None = None,
        prechecked_button: tuple[str, Locator | None] | None = None,
    ) -> bool:
        """Open a single job listing and apply if internal. Returns True if applied."""
        self._emit(
            phase="applying",
            current_job={"job_id": card.job_id, "title": card.title, "company": card.company, "url": card.job_url},
            message=f"Opening {card.title} @ {card.company}...",
        )

        if is_external_url(card.job_url):
            self.store.record(
                job_id=card.job_id,
                title=card.title,
                company=card.company,
                url=card.job_url,
                location=card.location,
                salary=card.salary,
                status="SKIPPED_EXTERNAL",
                detail="Job link points outside naukri.com.",
                search_url=self.search_url,
            )
            stats.skipped_external += 1
            return False

        job_page = preopened_page if preopened_page is not None else context.new_page()
        try:
            if preopened_page is None:
                try:
                    job_page.goto(card.job_url, wait_until="domcontentloaded", timeout=35_000)
                except Exception as exc:  # noqa: BLE001
                    detail = f"Failed to load job page: {exc}"
                    logger.warning("Job %s load error: %s", card.job_id, exc)
                    self.store.record(
                        job_id=card.job_id,
                        title=card.title,
                        company=card.company,
                        url=card.job_url,
                        location=card.location,
                        salary=card.salary,
                        status="FAILED",
                        detail=detail,
                        search_url=self.search_url,
                    )
                    stats.failed += 1
                    return False

            if is_login_redirect(job_page):
                stats.session_valid = False
                stats.stopped_reason = "Naukri session expired mid-run. Please sign in again."
                return False

            block = detect_access_block(job_page)
            if block:
                stats.blocked = True
                stats.stopped_reason = block
                return False

            if is_external_url(job_page.url):
                self.store.record(
                    job_id=card.job_id,
                    title=card.title,
                    company=card.company,
                    url=card.job_url,
                    location=card.location,
                    salary=card.salary,
                    status="SKIPPED_EXTERNAL",
                    detail=f"Redirected to external website ({job_page.url}).",
                    search_url=self.search_url,
                )
                stats.skipped_external += 1
                return False

            # Natural reading pause + subtle scroll
            self.sleep_fn(random.uniform(0.6, 1.4))
            try:
                job_page.evaluate("window.scrollBy(0, 260)")
            except Exception:  # noqa: BLE001
                pass

            button_kind, apply_btn = (
                prechecked_button
                if prechecked_button is not None
                else self._inspect_apply_button(job_page)
            )

            if button_kind == "ALREADY_APPLIED":
                self.store.record(
                    job_id=card.job_id,
                    title=card.title,
                    company=card.company,
                    url=card.job_url,
                    location=card.location,
                    salary=card.salary,
                    status="ALREADY_APPLIED",
                    detail="Already applied on Naukri.",
                    search_url=self.search_url,
                )
                stats.already_applied += 1
                return False

            if button_kind == "EXTERNAL":
                self.store.record(
                    job_id=card.job_id,
                    title=card.title,
                    company=card.company,
                    url=card.job_url,
                    location=card.location,
                    salary=card.salary,
                    status="SKIPPED_EXTERNAL",
                    detail="Applies on external company website.",
                    search_url=self.search_url,
                )
                stats.skipped_external += 1
                logger.info("Skipped external job: %s @ %s", card.title, card.company)
                return False

            if button_kind == "MISSING" or apply_btn is None:
                self.store.record(
                    job_id=card.job_id,
                    title=card.title,
                    company=card.company,
                    url=card.job_url,
                    location=card.location,
                    salary=card.salary,
                    status="SKIPPED_UNAVAILABLE",
                    detail="Apply button not available (job may be closed).",
                    search_url=self.search_url,
                )
                stats.skipped_unavailable += 1
                return False

            jd_snippet = _first_text(job_page, JD_SNIPPET_SELECTORS, default="")[:2000]
            job_meta = {
                "job_id": card.job_id,
                "title": card.title,
                "company": card.company,
                "experience": card.experience,
                "salary": card.salary,
                "location": card.location,
                "jd_excerpt": jd_snippet,
            }

            # Click Apply and watch for external popup tabs or redirects
            pages_before = set(context.pages)
            try:
                apply_btn.click(timeout=10_000)
            except Exception as exc:  # noqa: BLE001
                self.store.record(
                    job_id=card.job_id,
                    title=card.title,
                    company=card.company,
                    url=card.job_url,
                    location=card.location,
                    salary=card.salary,
                    status="FAILED",
                    detail=f"Could not click Apply button: {exc}",
                    search_url=self.search_url,
                )
                stats.failed += 1
                return False

            job_page.wait_for_timeout(1_500)

            new_pages = [p for p in context.pages if p not in pages_before]
            if new_pages:
                opened_external = False
                external_dest = ""
                for new_p in new_pages:
                    try:
                        new_p.wait_for_load_state("domcontentloaded", timeout=5_000)
                    except Exception:  # noqa: BLE001
                        pass
                    if is_external_url(new_p.url):
                        opened_external = True
                        external_dest = new_p.url
                    try:
                        new_p.close()
                    except Exception:  # noqa: BLE001
                        pass
                if opened_external:
                    self.store.record(
                        job_id=card.job_id,
                        title=card.title,
                        company=card.company,
                        url=card.job_url,
                        location=card.location,
                        salary=card.salary,
                        status="SKIPPED_EXTERNAL",
                        detail=f"Apply opened external website ({external_dest}).",
                        search_url=self.search_url,
                    )
                    stats.skipped_external += 1
                    logger.info("Skipped external popup: %s @ %s", card.title, card.company)
                    return False

            if is_external_url(job_page.url):
                self.store.record(
                    job_id=card.job_id,
                    title=card.title,
                    company=card.company,
                    url=card.job_url,
                    location=card.location,
                    salary=card.salary,
                    status="SKIPPED_EXTERNAL",
                    detail=f"Apply redirected to external site ({job_page.url}).",
                    search_url=self.search_url,
                )
                stats.skipped_external += 1
                return False

            applied_ok, qa_log, note = self._handle_apply_drawer(job_page, card, job_meta)
            if note == "EXTERNAL_REDIRECT":
                self.store.record(
                    job_id=card.job_id,
                    title=card.title,
                    company=card.company,
                    url=card.job_url,
                    location=card.location,
                    salary=card.salary,
                    status="SKIPPED_EXTERNAL",
                    detail="Redirected to external website during apply flow.",
                    qa=qa_log,
                    search_url=self.search_url,
                )
                stats.skipped_external += 1
                return False

            if applied_ok:
                detail = (
                    f"Applied ({len(qa_log)} sidepanel question(s) answered)"
                    if qa_log
                    else "Applied directly (1-click)"
                )
                self.store.record(
                    job_id=card.job_id,
                    title=card.title,
                    company=card.company,
                    url=card.job_url,
                    location=card.location,
                    salary=card.salary,
                    status="APPLIED",
                    detail=detail,
                    qa=qa_log,
                    search_url=self.search_url,
                )
                stats.applied += 1
                logger.info("Applied: %s @ %s (%d Q&As)", card.title, card.company, len(qa_log))
                return True

            self.store.record(
                job_id=card.job_id,
                title=card.title,
                company=card.company,
                url=card.job_url,
                location=card.location,
                salary=card.salary,
                status="FAILED",
                detail=note or "Application confirmation not detected.",
                qa=qa_log,
                search_url=self.search_url,
            )
            stats.failed += 1
            logger.warning("Failed: %s @ %s -> %s", card.title, card.company, note)
            return False
        finally:
            try:
                job_page.close()
            except Exception:  # noqa: BLE001
                pass

    def _inspect_apply_button(self, job_page: Page) -> tuple[str, Locator | None]:
        for selector in ALREADY_APPLIED_SELECTORS:
            try:
                loc = job_page.locator(selector).first
                if loc.count() > 0 and loc.is_visible():
                    text = loc.inner_text(timeout=1_500).strip().lower()
                    if "applied" in text or "interest shared" in text:
                        return "ALREADY_APPLIED", loc
            except Exception:  # noqa: BLE001
                continue

        for selector in APPLY_BUTTON_SELECTORS:
            try:
                loc = job_page.locator(selector).first
                if loc.count() == 0 or not loc.is_visible():
                    continue
                text = loc.inner_text(timeout=2_000).strip().lower()
                btn_id = (loc.get_attribute("id") or "").lower()
                href = (loc.get_attribute("href") or "").strip()

                if "already applied" in text or text == "applied":
                    return "ALREADY_APPLIED", loc
                if (
                    "company site" in text
                    or "company website" in text
                    or "external" in text
                    or "walk-in" in text
                    or "walkin" in text
                    or "company-site" in btn_id
                    or is_external_url(href)
                ):
                    return "EXTERNAL", loc
                if "apply" in text:
                    return "INTERNAL", loc
            except Exception:  # noqa: BLE001
                continue
        return "MISSING", None

    def _is_page_applied_state(self, job_page: Page) -> bool:
        """Detect post-apply completion states on the Naukri page or /myapply/ confirmation URL."""
        for selector in ALREADY_APPLIED_SELECTORS:
            try:
                loc = job_page.locator(selector)
                for idx in range(min(loc.count(), 3)):
                    item = loc.nth(idx)
                    if item.is_visible():
                        txt = item.inner_text(timeout=1_000).strip().lower()
                        if "applied" in txt or "interest shared" in txt:
                            return True
            except Exception:  # noqa: BLE001
                continue

        for selector in (
            "[class*='apply-button-container']",
            "#apply-button",
            "button[class*='apply-button']",
        ):
            try:
                loc = job_page.locator(selector).first
                if loc.count() > 0 and loc.is_visible():
                    txt = loc.inner_text(timeout=1_000).strip().lower()
                    if txt in {"applied", "already applied", "interest shared"} or "already applied" in txt:
                        return True
            except Exception:  # noqa: BLE001
                continue

        try:
            url_lower = (job_page.url or "").lower()
            if "/myapply/" in url_lower:
                title_lower = job_page.title().strip().lower()
                body_text = job_page.locator("body").inner_text(timeout=2_000).lower()
                if any(neg in body_text for neg in APPLY_ERROR_PHRASES):
                    return False
                if (
                    "apply confirmation" in title_lower
                    or "applied to" in body_text
                    or "already applied" in body_text
                    or "successfully applied" in body_text
                    or "application submitted" in body_text
                ):
                    return True
        except Exception:  # noqa: BLE001
            pass
        return False

    def _is_drawer_confirmed(self, drawer: Locator) -> bool:
        try:
            txt = drawer.inner_text(timeout=1_200).strip().lower()
        except Exception:  # noqa: BLE001
            return False
        if not txt or any(neg in txt for neg in APPLY_ERROR_PHRASES):
            return False
        return any(phrase in txt for phrase in APPLY_CONFIRMATION_PHRASES)

    def _is_application_confirmed(self, job_page: Page) -> bool:
        if self._is_page_applied_state(job_page):
            return True

        for selector in APPLY_CONFIRMATION_SELECTORS:
            try:
                loc = job_page.locator(selector)
                for idx in range(min(loc.count(), 3)):
                    item = loc.nth(idx)
                    if item.is_visible():
                        txt = item.inner_text(timeout=1_000).strip().lower()
                        if ("applied" in txt or "submitted" in txt) and not any(
                            neg in txt for neg in APPLY_ERROR_PHRASES
                        ):
                            return True
            except Exception:  # noqa: BLE001
                continue

        try:
            body_text = job_page.locator("body").inner_text(timeout=2_000).lower()
            if any(neg in body_text for neg in APPLY_ERROR_PHRASES):
                return False
            if any(phrase in body_text for phrase in APPLY_CONFIRMATION_PHRASES):
                return True
        except Exception:  # noqa: BLE001
            pass
        return False

    def _is_element_actionable(self, loc: Locator) -> bool:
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

    def _is_drawer_open(self, drawer: Locator) -> bool:
        try:
            if drawer.count() == 0 or not drawer.is_visible():
                return False
            return bool(
                drawer.evaluate(
                    """(el) => {
                        const cls = typeof el.className === 'string' ? el.className : '';
                        if (/(?:^|\\s)(?:chatbot_Hidden|d-none|visibility-hidden|chatbot_[a-z]+Hide)(?:\\s|$)/i.test(cls)) {
                            return false;
                        }
                        const style = window.getComputedStyle(el);
                        if (
                            style.display === 'none' ||
                            style.visibility === 'hidden' ||
                            parseFloat(style.opacity || '1') <= 0.05
                        ) {
                            return false;
                        }
                        const rect = el.getBoundingClientRect();
                        if (rect.width < 120 || rect.height < 80) {
                            return false;
                        }
                        if (rect.right <= 0 || rect.left >= window.innerWidth) {
                            return false;
                        }
                        return true;
                    }"""
                )
            )
        except Exception:  # noqa: BLE001
            return False

    def _find_chatbot_drawer(self, job_page: Page) -> Locator | None:
        for selector in CHATBOT_DRAWER_SELECTORS:
            try:
                locs = job_page.locator(selector)
                for idx in range(min(locs.count(), 4)):
                    candidate = locs.nth(idx)
                    if self._is_drawer_open(candidate):
                        return candidate
            except Exception:  # noqa: BLE001
                continue
        return None

    def _read_latest_bot_prompt(self, drawer: Locator) -> str:
        """Read the active bot question(s) appearing after the last user response."""
        try:
            items = drawer.locator("li.botItem, li.userItem, [class*='botItem'], [class*='userItem']")
            item_count = items.count()
            if item_count > 0:
                trailing_bot_msgs: list[str] = []
                for idx in range(item_count - 1, -1, -1):
                    el = items.nth(idx)
                    if not el.is_visible():
                        continue
                    cls = (el.get_attribute("class") or "").lower()
                    if "user" in cls:
                        break
                    txt = el.inner_text(timeout=1_000).strip()
                    if txt:
                        trailing_bot_msgs.append(txt)
                if trailing_bot_msgs:
                    trailing_bot_msgs.reverse()
                    return "\n".join(trailing_bot_msgs)
        except Exception:  # noqa: BLE001
            pass

        for selector in (
            ".botMsg",
            "[class*='botMsg']",
            "[class*='bot-msg']",
            "[class*='question']",
        ):
            try:
                msgs = drawer.locator(selector)
                count = msgs.count()
                if count > 0:
                    for idx in range(count - 1, -1, -1):
                        item = msgs.nth(idx)
                        if item.is_visible():
                            txt = item.inner_text(timeout=1_200).strip()
                            if txt:
                                return txt
            except Exception:  # noqa: BLE001
                continue

        try:
            return drawer.inner_text(timeout=1_200).strip()
        except Exception:  # noqa: BLE001
            return ""

    def _is_choice_option_element(self, opt_loc: Locator, kind: str) -> bool:
        try:
            if opt_loc.locator(f"input[type='{kind}']").count() > 0:
                return True
            return bool(
                opt_loc.evaluate(
                    """(el, k) => {
                        if (el.tagName.toLowerCase() !== 'label') return false;
                        const targetId = el.getAttribute('for');
                        if (!targetId) return false;
                        const input = document.getElementById(targetId);
                        return !!input && input.type === k;
                    }""",
                    kind,
                )
            )
        except Exception:  # noqa: BLE001
            return False

    def _resolve_choice_click_target(self, opt_loc: Locator) -> Locator:
        """Prefer clicking the inner <label> so hidden custom-styled inputs still toggle."""
        try:
            tag = opt_loc.evaluate("(el) => el.tagName.toLowerCase()")
            if tag != "label":
                inner_label = opt_loc.locator("label").first
                if inner_label.count() > 0 and inner_label.is_visible():
                    return inner_label
        except Exception:  # noqa: BLE001
            pass
        return opt_loc

    def _inspect_drawer_controls(
        self, drawer: Locator
    ) -> tuple[str, list[tuple[str, Locator]], Locator | None]:
        """Detect active input field type, options (if any), and input locator."""
        ignored_labels = {"save", "next", "submit", "skip", "continue", "apply", "confirm", "load more"}

        # 1. Checkboxes
        cb_options: list[tuple[str, Locator]] = []
        seen_cb: set[str] = set()
        for selector in ("label", "[class*='checkbox']", "[class*='option']"):
            try:
                locs = drawer.locator(selector)
                for idx in range(locs.count()):
                    opt = locs.nth(idx)
                    if not opt.is_visible():
                        continue
                    txt = opt.inner_text(timeout=1_000).strip()
                    if not txt or txt in seen_cb or txt.lower() in ignored_labels:
                        continue
                    if self._is_choice_option_element(opt, "checkbox"):
                        seen_cb.add(txt)
                        cb_options.append((txt, self._resolve_choice_click_target(opt)))
                if cb_options:
                    return "checkbox", cb_options, None
            except Exception:  # noqa: BLE001
                continue

        # 2. Radio / choice cards
        radio_options: list[tuple[str, Locator]] = []
        seen_radio: set[str] = set()
        for selector in (".ssrc__radio-btn-container", "label", "[class*='option']"):
            try:
                locs = drawer.locator(selector)
                for idx in range(locs.count()):
                    opt = locs.nth(idx)
                    if not opt.is_visible():
                        continue
                    txt = opt.inner_text(timeout=1_000).strip()
                    if not txt or txt in seen_radio or txt.lower() in ignored_labels:
                        continue
                    if selector == ".ssrc__radio-btn-container" or self._is_choice_option_element(
                        opt, "radio"
                    ):
                        seen_radio.add(txt)
                        radio_options.append((txt, self._resolve_choice_click_target(opt)))
                if radio_options:
                    return "radio", radio_options, None
            except Exception:  # noqa: BLE001
                continue

        # 3. <select> dropdown
        try:
            select_loc = drawer.locator("select").last
            if self._is_element_actionable(select_loc):
                opt_locs = select_loc.locator("option")
                select_opts: list[tuple[str, Locator]] = []
                for idx in range(opt_locs.count()):
                    txt = opt_locs.nth(idx).inner_text(timeout=1_000).strip()
                    if txt and not txt.lower().startswith("select"):
                        select_opts.append((txt, select_loc))
                if select_opts:
                    return "select", select_opts, select_loc
        except Exception:  # noqa: BLE001
            pass

        # 4. Quick-reply chips (Naukri chatbot_Chips / chatbot_Chip)
        chip_options: list[tuple[str, Locator]] = []
        seen_chips: set[str] = set()
        for selector in (".chatbot_Chip:not(.cursorDisabled)", "[class*='chatbot_Chip']:not(.cursorDisabled)"):
            try:
                locs = drawer.locator(selector)
                for idx in range(locs.count()):
                    opt = locs.nth(idx)
                    if not self._is_element_actionable(opt):
                        continue
                    txt = opt.inner_text(timeout=1_000).strip()
                    if not txt or txt in seen_chips or txt.lower() in ignored_labels:
                        continue
                    seen_chips.add(txt)
                    chip_options.append((txt, opt))
                if chip_options:
                    return "chip", chip_options, None
            except Exception:  # noqa: BLE001
                continue

        # 5. Text / Number / Textarea / ContentEditable
        for selector in (
            "input[type='number']",
            "input[type='text']",
            "input:not([type])",
            "textarea",
            "[contenteditable='true']",
            ".textArea",
        ):
            try:
                locs = drawer.locator(selector)
                for idx in range(locs.count() - 1, -1, -1):
                    field = locs.nth(idx)
                    if not self._is_element_actionable(field):
                        continue
                    input_type = (field.get_attribute("type") or "").lower()
                    input_mode = (field.get_attribute("inputmode") or "").lower()
                    ftype = "number" if (input_type == "number" or input_mode in {"numeric", "decimal"}) else "text"
                    return ftype, [], field
            except Exception:  # noqa: BLE001
                continue

        return "text", [], None

    def _click_drawer_submit(self, drawer: Locator) -> bool:
        for btn_selector in DRAWER_SUBMIT_SELECTORS:
            try:
                locs = drawer.locator(btn_selector)
                for idx in range(locs.count() - 1, -1, -1):
                    btn = locs.nth(idx)
                    if self._is_element_actionable(btn):
                        btn.click(timeout=5_000)
                        return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def _has_visible_submit_control(self, drawer: Locator) -> bool:
        for btn_selector in DRAWER_SUBMIT_SELECTORS:
            try:
                locs = drawer.locator(btn_selector)
                for idx in range(locs.count()):
                    if locs.nth(idx).is_visible():
                        return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def _submit_drawer_answer(
        self,
        drawer: Locator,
        decision: ScreeningDecision,
        field_type: str,
        options: list[tuple[str, Locator]],
        field_loc: Locator | None,
    ) -> bool:
        interacted = False

        if field_type == "checkbox" and options:
            targets = {opt.strip().lower() for opt in (decision.selected_options or [decision.answer])}
            for opt_text, opt_loc in options:
                if opt_text.strip().lower() in targets:
                    opt_loc.click(timeout=5_000)
                    interacted = True
            if not interacted:
                options[0][1].click(timeout=5_000)
                interacted = True

        elif field_type in {"radio", "chip"} and options:
            target = (decision.selected_options[0] if decision.selected_options else decision.answer).strip().lower()
            chosen_loc = options[0][1]
            for opt_text, opt_loc in options:
                if opt_text.strip().lower() == target:
                    chosen_loc = opt_loc
                    break
            chosen_loc.click(timeout=5_000)
            interacted = True

        elif field_type == "select" and field_loc is not None:
            target = decision.selected_options[0] if decision.selected_options else decision.answer
            try:
                field_loc.select_option(label=target)
                interacted = True
            except Exception:  # noqa: BLE001
                if options:
                    field_loc.select_option(label=options[0][0])
                    interacted = True

        elif field_loc is not None:
            try:
                field_loc.click(timeout=3_000)
            except Exception:  # noqa: BLE001
                pass
            try:
                field_loc.fill(decision.answer, timeout=5_000)
                interacted = True
            except Exception:  # noqa: BLE001
                try:
                    field_loc.press_sequentially(decision.answer, delay=25)
                    interacted = True
                except Exception:  # noqa: BLE001
                    pass

        if self._click_drawer_submit(drawer):
            return True

        if field_type == "chip":
            # Single-select chatbot chips submit immediately on click with footer hidden
            return interacted

        if interacted and field_loc is None:
            try:
                drawer.page.wait_for_timeout(150)
            except Exception:  # noqa: BLE001
                pass
            if self._click_drawer_submit(drawer):
                return True
            if self._has_visible_submit_control(drawer):
                return False
            return True

        # For contenteditable/chat inputs where Save/Send might wake up after typing or Enter
        if field_loc is not None and interacted:
            try:
                field_loc.press_sequentially(" ", delay=10)
                field_loc.press("Backspace")
            except Exception:  # noqa: BLE001
                pass
            if self._click_drawer_submit(drawer):
                return True
            try:
                field_loc.press("Enter")
                return True
            except Exception:  # noqa: BLE001
                pass

        return False

    def _wait_for_confirmation_or_drawer(
        self,
        job_page: Page,
        *,
        timeout_ms: int = 4_400,
        step_ms: int = 400,
    ) -> tuple[bool, bool, Locator | None]:
        """Poll briefly for direct-apply confirmation, external redirect, or an opening drawer."""
        elapsed = 0
        while elapsed <= timeout_ms:
            if self.stop_event.is_set():
                return False, False, None
            if is_external_url(job_page.url):
                return False, True, None
            if self._is_application_confirmed(job_page):
                return True, False, None
            drawer = self._find_chatbot_drawer(job_page)
            if drawer is not None:
                return False, False, drawer
            if elapsed >= timeout_ms:
                break
            job_page.wait_for_timeout(step_ms)
            elapsed += step_ms
        return False, False, None

    def _wait_while_drawer_has_no_controls(
        self,
        job_page: Page,
        drawer: Locator,
        *,
        timeout_ms: int = 5_200,
        step_ms: int = 350,
    ) -> str:
        """Wait for an open non-question drawer to auto-close/confirm, reveal controls, or offer an action button."""
        elapsed = 0
        current_drawer: Locator | None = drawer
        while elapsed <= timeout_ms:
            if self.stop_event.is_set():
                return "STOPPED"
            if is_external_url(job_page.url):
                return "EXTERNAL"
            if self._is_page_applied_state(job_page):
                return "CONFIRMED"

            current_drawer = self._find_chatbot_drawer(job_page)
            if current_drawer is None:
                confirmed, external, reopened = self._wait_for_confirmation_or_drawer(
                    job_page, timeout_ms=2_800, step_ms=350
                )
                if external:
                    return "EXTERNAL"
                if confirmed:
                    return "CONFIRMED"
                return "RETRY_TURN" if reopened is not None else "CLOSED_UNCONFIRMED"

            _, options, field_loc = self._inspect_drawer_controls(current_drawer)
            if options or field_loc is not None:
                return "CONTROLS_READY"

            if elapsed >= 1_400 and not self._is_drawer_confirmed(current_drawer):
                if self._click_drawer_submit(current_drawer):
                    job_page.wait_for_timeout(1_000)
                    return "RETRY_TURN"

            if elapsed >= timeout_ms:
                break
            job_page.wait_for_timeout(step_ms)
            elapsed += step_ms

        if self._is_application_confirmed(job_page):
            return "CONFIRMED"
        if current_drawer is not None and self._is_drawer_confirmed(current_drawer):
            return "CONFIRMED"
        return "STUCK_NO_CONTROLS"

    def _handle_apply_drawer(
        self,
        job_page: Page,
        card: JobCard,
        job_meta: dict[str, Any],
    ) -> tuple[bool, list[dict[str, str]], str | None]:
        qa_log: list[dict[str, str]] = []
        previous_state: tuple[str, tuple[str, ...], str] | None = None
        previous_question = ""
        repeat_count = 0
        same_question_count = 0

        for turn in range(MAX_CHATBOT_TURNS):
            if self.stop_event.is_set():
                return False, qa_log, "Stopped by user."

            if is_external_url(job_page.url):
                return False, qa_log, "EXTERNAL_REDIRECT"

            if self._is_application_confirmed(job_page):
                return True, qa_log, None

            drawer = self._find_chatbot_drawer(job_page)
            if drawer is None:
                confirmed, external, drawer = self._wait_for_confirmation_or_drawer(job_page)
                if self.stop_event.is_set():
                    return False, qa_log, "Stopped by user."
                if external:
                    return False, qa_log, "EXTERNAL_REDIRECT"
                if confirmed:
                    return True, qa_log, None
                if drawer is None:
                    return False, qa_log, "Sidepanel closed without application confirmation."

            question = self._read_latest_bot_prompt(drawer)
            field_type, options, field_loc = self._inspect_drawer_controls(drawer)
            if not options and field_loc is None:
                outcome = self._wait_while_drawer_has_no_controls(job_page, drawer)
                if outcome == "STOPPED":
                    return False, qa_log, "Stopped by user."
                if outcome == "EXTERNAL":
                    return False, qa_log, "EXTERNAL_REDIRECT"
                if outcome == "CONFIRMED":
                    return True, qa_log, None
                if outcome == "CLOSED_UNCONFIRMED":
                    return False, qa_log, "Sidepanel closed without application confirmation."
                if outcome == "RETRY_TURN":
                    continue
                if outcome == "STUCK_NO_CONTROLS":
                    if not question:
                        return False, qa_log, f"Sidepanel open on step {turn + 1} with no readable question."
                    return False, qa_log, f"Sidepanel open on step {turn + 1} with no interactive controls."

                drawer = self._find_chatbot_drawer(job_page)
                if drawer is None:
                    continue
                question = self._read_latest_bot_prompt(drawer)
                field_type, options, field_loc = self._inspect_drawer_controls(drawer)

            option_labels = [label for label, _ in options] if options else None
            current_state = (question, tuple(option_labels or ()), field_type)

            if current_state == previous_state:
                job_page.wait_for_timeout(1_200)
                if self._is_application_confirmed(job_page):
                    return True, qa_log, None
                drawer = self._find_chatbot_drawer(job_page)
                if drawer is None:
                    continue
                question = self._read_latest_bot_prompt(drawer)
                field_type, options, field_loc = self._inspect_drawer_controls(drawer)
                option_labels = [label for label, _ in options] if options else None
                current_state = (question, tuple(option_labels or ()), field_type)

            if current_state == previous_state:
                repeat_count += 1
                if repeat_count >= 2:
                    return False, qa_log, f"Sidepanel stuck on step {turn + 1} without advancing."
            else:
                repeat_count = 0

            normalized_q = question.strip().lower()
            if normalized_q and normalized_q == previous_question:
                same_question_count += 1
                if same_question_count >= 2:
                    return False, qa_log, f"Sidepanel stuck on step {turn + 1} without advancing."
            else:
                same_question_count = 0

            if not question and not option_labels and field_loc is None:
                return False, qa_log, f"Sidepanel open on step {turn + 1} with no readable question."

            previous_state = current_state
            previous_question = normalized_q

            self._emit(
                phase="answering",
                current_job={"job_id": card.job_id, "title": card.title, "company": card.company, "url": card.job_url},
                message=f"Answering question {turn + 1} for {card.title}...",
            )

            decision = self.answer_fn(
                question or "Please answer this screening prompt.",
                option_labels,
                field_type,
                job_meta,
                qa_log,
            )
            qa_log.append(
                {
                    "question": question,
                    "answer": decision.answer,
                    "source": decision.source,
                    "reasoning": decision.reasoning,
                }
            )
            logger.info(
                "Sidepanel %d/%d (%s, %s, opts=%s) | Q: %s | A: %s",
                turn + 1,
                MAX_CHATBOT_TURNS,
                decision.source,
                field_type,
                option_labels,
                question[:100],
                decision.answer,
            )

            self.sleep_fn(random.uniform(0.8, 1.5))
            submitted = self._submit_drawer_answer(
                drawer, decision, field_type, options, field_loc
            )
            if not submitted:
                return (
                    False,
                    qa_log,
                    f"Could not submit answer in sidepanel (step {turn + 1}).",
                )

            job_page.wait_for_timeout(1_200)

        if self._is_application_confirmed(job_page):
            return True, qa_log, None

        return (
            False,
            qa_log,
            f"Sidepanel did not confirm within {MAX_CHATBOT_TURNS} questions.",
        )


class NaukriLoginManager:
    """Manages an interactive headed Chromium window for signing into Naukri.com."""

    def __init__(self, auth_path: Path) -> None:
        self.auth_path = Path(auth_path).resolve()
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
                return False, "A Naukri login browser window is already open."
            self._status = "launching"
            self._message = "Opening Chromium at Naukri login..."
            self._current_url = NAUKRI_LOGIN_URL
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
            return False, "Timed out launching Chromium for Naukri login."

    def save_session(self) -> tuple[bool, str]:
        with self._lock:
            if self._status != "awaiting_login" or not self._cmd_queue or not self._result_queue:
                return False, "No active Naukri login window. Click 'Sign in to Naukri' first."
            self._status = "saving"
            cmd_q = self._cmd_queue
            res_q = self._result_queue

        cmd_q.put("save")
        try:
            return res_q.get(timeout=20.0)
        except queue.Empty:
            return False, "Timed out saving Naukri session."

    def cancel_login(self) -> tuple[bool, str]:
        with self._lock:
            if self._status not in {"launching", "awaiting_login"} or not self._cmd_queue or not self._result_queue:
                return False, "No active Naukri login window."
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
                context = browser.new_context(viewport=DEFAULT_VIEWPORT, user_agent=DEFAULT_USER_AGENT)
                page = context.new_page()
                try:
                    page.goto(NAUKRI_LOGIN_URL, wait_until="domcontentloaded", timeout=45_000)
                    with self._lock:
                        self._status = "awaiting_login"
                        self._current_url = page.url
                        self._message = "Sign in to Naukri in the browser window, then click 'Save Session'."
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
                                if "mnjuser" in page.url.lower():
                                    self._message = "Login detected! Click 'Save Session' to store cookies."
                            continue

                        if cmd == "save":
                            current_url = page.url
                            state = context.storage_state(path=str(self.auth_path))
                            cookie_count = len(state.get("cookies", []))
                            msg = f"Saved Naukri session ({cookie_count} cookies)."
                            with self._lock:
                                self._status = "idle"
                                self._current_url = current_url
                                self._message = msg
                            res_q.put((True, msg))
                            return

                        if cmd == "cancel":
                            with self._lock:
                                self._status = "idle"
                                self._message = "Naukri sign-in cancelled."
                            res_q.put((True, "Naukri sign-in cancelled."))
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

    def get_status(self) -> dict[str, Any]:
        import json
        from datetime import datetime, timezone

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
                "auth_exists": exists,
                "cookie_count": cookie_count,
                "updated_at": updated_at,
                "login_status": self._status,
                "login_message": self._message,
                "current_url": self._current_url,
            }
