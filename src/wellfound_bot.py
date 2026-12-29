"""Playwright Wellfound auto-apply engine and login manager."""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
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
from src.bot_common import (
    DEFAULT_USER_AGENT,
    DEFAULT_VIEWPORT,
    AnswerFn,
    JobCard,
    NoteFn,
    PlatformLoginManager,
    RunStats,
    SafetyPacing,
    StatusCallback,
    detect_access_block,
    first_text,
    human_delay,
    interruptible_sleep,
    is_element_actionable,
)
from src.gemini_ai import ParsedResume
from src.store import JobStore

logger = logging.getLogger(__name__)

WELLFOUND_BASE_URL = "https://wellfound.com"
WELLFOUND_JOBS_URL = "https://wellfound.com/jobs"
WELLFOUND_LOGIN_URL = "https://wellfound.com/login"

CARD_CONTAINER_SELECTORS = (
    "[data-test='JobListing']",
    "[data-test='StartupResult'] [data-test='JobListing']",
    "article[data-job-id]",
    "[data-test*='job-listing']",
    "[class*='JobListing']",
)

LOAD_MORE_SELECTORS = (
    "button:has-text('Load more')",
    "button:has-text('Show more')",
    "button:has-text('View more jobs')",
    "button[data-test*='load-more']",
    "a:has-text('Load more')",
)

ALREADY_APPLIED_SELECTORS = (
    "[data-test='AppliedButton']",
    "[data-test*='AppliedButton']",
    "[data-test*='already-applied']",
    "button:has-text('Already applied')",
    "button:has-text('Applied')",
    "span:has-text('Already applied')",
    "[class*='applied-badge']",
    "[class*='alreadyApplied']",
)

APPLY_BUTTON_SELECTORS = (
    "button[data-test='JobDetail--ApplyButton']",
    "button[data-test='ApplyButton']",
    "[data-test*='ApplyButton']",
    "button[data-test*='apply-button']",
    "a[data-test*='apply-button']",
    "a[data-test*='ApplyButton']",
    "button:has-text('Apply now')",
    "button:has-text('Apply')",
    "a:has-text('Apply now')",
    "a:has-text('Apply')",
    "[role='button']:has-text('Apply now')",
    "[role='button']:has-text('Apply')",
)

MODAL_SELECTORS = (
    "[role='dialog']",
    "[data-test='ApplicationModal']",
    "[data-test*='apply-modal']",
    "[data-test*='application-modal']",
    "[class*='applyModal']",
    "[class*='styles_modal']",
    "form[data-test*='application']",
)

MODAL_SUBMIT_SELECTORS = (
    "button[type='submit']",
    "button[data-test*='submit' i]",
    "button[data-test*='send' i]",
    "button[data-test*='apply' i]",
    "button:has-text('Send application')",
    "button:has-text('Submit application')",
    "button:has-text('Complete application')",
    "button:has-text('Submit')",
    "button:has-text('Send')",
    "button:has-text('Apply now')",
    "button:has-text('Apply')",
    "[role='button']:has-text('Send application')",
    "[role='button']:has-text('Submit application')",
    "[role='button']:has-text('Submit')",
    "[role='button']:has-text('Send')",
    "[role='button']:has-text('Apply')",
)
MODAL_PORTAL_SUBMIT_SELECTORS = (
    "button[type='submit']",
    "button[data-test*='submit' i]",
    "button:has-text('Send application')",
    "button:has-text('Submit application')",
    "button:has-text('Complete application')",
)
_SUBMIT_IGNORED_TEXT = {
    "cancel",
    "close",
    "dismiss",
    "back",
    "learn more",
    "save job",
    "bookmark",
    "share",
}

JD_SNIPPET_SELECTORS = (
    "[data-test='JobDescription']",
    "[data-test*='job-description']",
    "[class*='JobDescription']",
    "[class*='description']",
    "main",
)

CONFIRMATION_PHRASES = (
    "application sent",
    "application submitted",
    "your application has been sent",
    "we've sent your application",
    "we sent your application",
    "successfully applied",
    "you have applied",
    "you've applied",
    "already applied",
    "thank you for applying",
    "thanks for applying",
    "applied to this job",
)

ERROR_PHRASES = (
    "something went wrong",
    "unable to apply",
    "could not apply",
    "application failed",
    "please fill out",
    "this field is required",
)

NOTE_FIELD_KEYWORDS = (
    "note",
    "message",
    "hiring manager",
    "cover letter",
    "what interests you",
    "why are you interested",
    "why do you want",
    "pitch",
    "tell us about yourself",
    "anything else",
    "additional information",
    "write a note",
)

_JOB_ID_FROM_URL_RE = re.compile(r"/jobs/(\d+)")
_NON_LISTING_JOB_PATHS = (
    "/jobs/applications",
    "/jobs/saved",
    "/jobs/home",
    "/jobs/messages",
    "/jobs/preferences",
    "/jobs/profile",
    "/jobs/discover",
)
_NAV_LINK_NOISE_TEXT = (
    "applied jobs",
    "my applications",
    "apply filter",
    "apply filters",
    "save filters",
    "how to apply",
)

_MODAL_CONSTRAINT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"doesn'?t\s+accept\s+applications?[^.\n]*", re.IGNORECASE),
    re.compile(r"does\s+not\s+accept\s+applications?[^.\n]*", re.IGNORECASE),
    re.compile(r"not\s+accepting\s+applications?[^.\n]*", re.IGNORECASE),
    re.compile(r"(?:cannot|can'?t|unable\s+to|not\s+eligible\s+to)\s+apply[^.\n]*", re.IGNORECASE),
    re.compile(
        r"outside\s+(?:the\s+)?(?:required\s+|preferred\s+|listed\s+|company'?s\s+)?"
        r"(?:time\s*zone|location|region|country)[^.\n]*",
        re.IGNORECASE,
    ),
    re.compile(r"(?:time\s*zone|location)\s+(?:does\s+not|doesn'?t)\s+match[^.\n]*", re.IGNORECASE),
    re.compile(r"must\s+be\s+(?:located|based|residing)\s+in[^.\n]*", re.IGNORECASE),
    re.compile(r"only\s+(?:hiring|accepting\s+applications?)\s+(?:in|from)[^.\n]*", re.IGNORECASE),
    re.compile(
        r"your\s+(?:current\s+)?(?:location|time\s*zone|country)\s+(?:is\s+not|isn'?t)[^.\n]*",
        re.IGNORECASE,
    ),
)

_MAX_ACTIVE_APPLICATIONS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:you(?:'ve|\s+have)\s+)?reached\s+(?:the\s+|your\s+)?"
        r"(?:max(?:imum)?\s+(?:number\s+of\s+)?active\s+applications?|active\s+applications?\s+limit)[^.\n]*",
        re.IGNORECASE,
    ),
    re.compile(
        r"max(?:imum)?\s+(?:number\s+of\s+)?active\s+applications?[^.\n]*",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:too\s+many|limit\s+(?:of|on))\s+active\s+applications?[^.\n]*",
        re.IGNORECASE,
    ),
    re.compile(
        r"active\s+applications?\s+limit[^.\n]*",
        re.IGNORECASE,
    ),
)


def is_wellfound_external_url(url: str) -> bool:
    if not url:
        return False
    parsed = urlparse(url)
    if parsed.scheme in {"about", "javascript", "data", ""}:
        return False
    if not parsed.netloc:
        return False
    host = parsed.netloc.lower()
    return not (host == "wellfound.com" or host.endswith(".wellfound.com"))


def is_wellfound_login_url(url: str) -> bool:
    lower = (url or "").lower()
    return any(tok in lower for tok in ("/login", "/sign_in", "/signup", "/users/sign_in"))


def is_wellfound_login_redirect(page: Page) -> bool:
    if is_wellfound_login_url(page.url or ""):
        return True
    try:
        login_form = page.locator(
            "form[action*='login'], form[action*='sign_in'], input[type='password']"
        )
        if login_form.count() > 0 and login_form.first.is_visible():
            body = page.locator("body").inner_text(timeout=1_500).lower()
            if "log in" in body or "sign in" in body:
                return True
    except Exception:  # noqa: BLE001
        pass
    return False


def extract_wellfound_job_id(job_url: str, fallback: str = "") -> str:
    match = _JOB_ID_FROM_URL_RE.search(job_url or "")
    if match:
        return match.group(1)
    if fallback:
        return fallback.strip()
    digest = hashlib.sha1((job_url or "wellfound-job").encode("utf-8")).hexdigest()[:12]
    return f"wf-{digest}"


def _is_hiring_note_field(label: str, placeholder: str, name: str, field_id: str) -> bool:
    combined = f"{label} {placeholder} {name} {field_id}".lower()
    return any(kw in combined for kw in NOTE_FIELD_KEYWORDS)


def _is_location_action_field(name: str, label: str, options: list[dict[str, str]]) -> bool:
    if name.strip().lower() == "qualification.location.action":
        return True
    combined_label = label.strip().lower()
    opt_values = {str(o.get("value") or "").strip().lower() for o in options}
    opt_texts = " ".join(str(o.get("text") or "").strip().lower() for o in options)
    if "relocate_to" in opt_values:
        return True
    if (
        "update your location preferences" in combined_label
        or "location.action" in name.lower()
    ) and "relocate" in opt_texts:
        return True
    if "currently in" in opt_texts and "relocate" in opt_texts:
        return True
    return False


def _pick_relocate_option(options: list[dict[str, str]]) -> dict[str, str] | None:
    for opt in options:
        if str(opt.get("value") or "").strip().lower() == "relocate_to":
            return opt
    for opt in options:
        if "relocate" in str(opt.get("text") or "").strip().lower():
            return opt
    return None


def _is_location_dropdown_field(
    field: dict[str, Any],
    *,
    handled_location_pref: bool = False,
) -> bool:
    kind = str(field.get("kind") or "").lower()
    if kind not in {"text", "select"}:
        return False
    label = str(field.get("label") or "").strip().lower()
    placeholder = str(field.get("placeholder") or "").strip().lower()
    name = str(field.get("name") or "").strip().lower()
    field_id = str(field.get("id") or "").strip().lower()
    container_text = str(field.get("containerText") or "").strip().lower()
    is_select_input = bool(field.get("isSelectInput"))
    combined = f"{label} {placeholder} {name} {field_id} {container_text}"

    if "please select a location" in combined:
        return True
    if "qualification.location" in combined:
        return True
    if handled_location_pref and is_select_input and (not label or "location" in label):
        return True
    if handled_location_pref and kind == "text" and not label and not placeholder:
        # Wellfound's react-select location input often has no label/placeholder after relocate_to
        return True
    return False


class WellfoundLoginManager(PlatformLoginManager):
    """Manages an interactive headed Chromium window for signing into Wellfound."""

    def __init__(self, auth_path: Path) -> None:
        super().__init__(
            platform="wellfound",
            platform_label="Wellfound",
            login_url=WELLFOUND_LOGIN_URL,
            auth_path=auth_path,
            logged_in_check=lambda url: (
                bool(url)
                and not is_wellfound_external_url(url)
                and not is_wellfound_login_url(url)
                and any(seg in url.lower() for seg in ("/jobs", "/home", "/profile", "/messages"))
            ),
        )


class WellfoundApplyBot:
    """Applies to native Wellfound jobs from the user's logged-in feed."""

    def __init__(
        self,
        *,
        search_url: str = WELLFOUND_JOBS_URL,
        resume: ParsedResume | dict[str, Any],
        store: JobStore,
        auth_file: Path,
        api_key: str = "",
        gemini_model: str = "",
        pacing: SafetyPacing | None = None,
        answer_fn: AnswerFn | None = None,
        note_fn: NoteFn | None = None,
        stop_event: threading.Event | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        status_callback: StatusCallback | None = None,
    ) -> None:
        self.search_url = (search_url or WELLFOUND_JOBS_URL).strip() or WELLFOUND_JOBS_URL
        self.resume = resume if isinstance(resume, dict) else resume.model_dump()
        self.store = store
        self.auth_file = Path(auth_file)
        self.pacing = (pacing or SafetyPacing()).normalized()
        self.stop_event = stop_event or threading.Event()
        self.sleep_fn = sleep_fn
        self.status_callback = status_callback
        self._limit_reached = False

        model_opt = gemini_model.strip() or None
        if answer_fn is not None:
            self.answer_fn = answer_fn
        else:
            self.answer_fn = lambda q, opts, ftype, meta, hist: gemini_ai.answer_screening_question(
                question=q,
                options=opts,
                field_type=ftype,
                platform="wellfound",
                resume=self.resume,
                job_meta=meta,
                qa_history=hist,
                api_key=api_key or None,
                model=model_opt,
            )

        if note_fn is not None:
            self.note_fn = note_fn
        else:
            self.note_fn = lambda meta, label: gemini_ai.generate_hiring_note(
                resume=self.resume,
                job_meta=meta,
                prompt_label=label,
                api_key=api_key or None,
                model=model_opt,
            )

    def _emit(self, **fields: Any) -> None:
        if self.status_callback is not None:
            payload = {"platform": "wellfound", **fields}
            try:
                self.status_callback(payload)
            except Exception:  # noqa: BLE001
                pass

    def _interruptible_sleep(self, seconds: float, reason: str) -> bool:
        return interruptible_sleep(
            seconds,
            reason,
            stop_event=self.stop_event,
            sleep_fn=self.sleep_fn,
            emit_fn=self._emit,
        )

    def _human_delay(self, label: str = "Waiting safely before next Wellfound job") -> bool:
        if self.pacing.max_delay_seconds <= 0:
            return not self.stop_event.is_set()
        return human_delay(
            self.pacing,
            label,
            stop_event=self.stop_event,
            sleep_fn=self.sleep_fn,
            emit_fn=self._emit,
        )

    def run(self) -> RunStats:
        if not self.auth_file.exists():
            msg = "Wellfound session not found. Click 'Sign in to Wellfound' first."
            logger.error(msg)
            self._emit(phase="error", message=msg)
            return RunStats(session_valid=False, stopped_reason=msg)

        stats = RunStats()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=self.pacing.headless,
                args=["--disable-blink-features=AutomationControlled"],
            )
            context = browser.new_context(
                storage_state=str(self.auth_file),
                viewport=DEFAULT_VIEWPORT,
                user_agent=DEFAULT_USER_AGENT,
            )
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
        self._limit_reached = False
        feed_page = context.new_page()
        try:
            self._emit(phase="checking_session", message="Opening Wellfound jobs feed...")
            if not self._open_feed(feed_page, stats):
                return stats

            seen_in_run: set[str] = set()
            applied_since_break = 0
            batch_idx = 0

            while True:
                if self.stop_event.is_set():
                    stats.stopped_reason = "Stopped by user."
                    break

                batch_idx += 1
                stats.pages_visited += 1

                if is_wellfound_login_redirect(feed_page):
                    stats.session_valid = False
                    stats.stopped_reason = (
                        "Wellfound session expired. Click 'Sign in to Wellfound' to log in again."
                    )
                    logger.error(stats.stopped_reason)
                    return stats

                block = detect_access_block(feed_page, platform_label="Wellfound")
                if block:
                    stats.blocked = True
                    stats.stopped_reason = block
                    logger.error(block)
                    return stats

                limit_msg = self._detect_max_active_applications(feed_page)
                if limit_msg:
                    self._limit_reached = True
                    stats.stopped_reason = f"Stopped Wellfound: {limit_msg}"
                    logger.warning(
                        "Wellfound active application limit reached on feed (%s); closing automatically.",
                        limit_msg,
                    )
                    return stats

                all_cards = self.extract_cards_from_current_feed(feed_page)
                new_cards = [c for c in all_cards if c.job_id not in seen_in_run]

                if not all_cards and batch_idx == 1:
                    stats.stopped_reason = "No job listings found on your Wellfound jobs feed."
                    logger.info(stats.stopped_reason)
                    break

                if not new_cards:
                    stats.stopped_reason = "Reached end of Wellfound jobs feed."
                    logger.info(stats.stopped_reason)
                    break

                stats.discovered += len(new_cards)
                logger.info("Wellfound batch %d: %d new job card(s).", batch_idx, len(new_cards))

                for card in new_cards:
                    if self.stop_event.is_set():
                        stats.stopped_reason = "Stopped by user."
                        return stats

                    seen_in_run.add(card.job_id)
                    if self.store.should_skip(card.job_id, platform="wellfound"):
                        stats.skipped_seen += 1
                        continue

                    applied_24h = self.store.count_applied_last_24h(platform="wellfound")
                    if (
                        self.pacing.max_applications_per_day > 0
                        and applied_24h >= self.pacing.max_applications_per_day
                    ):
                        stats.stopped_reason = (
                            f"Reached Wellfound daily safety cap ({applied_24h}/"
                            f"{self.pacing.max_applications_per_day} in 24h)."
                        )
                        logger.info(stats.stopped_reason)
                        return stats

                    if self.pacing.max_delay_seconds > 0:
                        if not self._human_delay("Waiting safely before next Wellfound job"):
                            stats.stopped_reason = "Stopped by user."
                            return stats

                    was_applied = self._process_job_card(context, card, stats)
                    if stats.blocked or not stats.session_valid or self._limit_reached:
                        return stats

                    if was_applied and self.pacing.batch_pause_max_seconds > 0:
                        applied_since_break += 1
                        if applied_since_break >= self.pacing.batch_pause_every:
                            applied_since_break = 0
                            if not self._interruptible_sleep(
                                self.pacing.batch_pause_min_seconds,
                                "Taking a natural breather on Wellfound",
                            ):
                                stats.stopped_reason = "Stopped by user."
                                return stats

                if self.pacing.max_pages > 0 and batch_idx >= self.pacing.max_pages:
                    stats.stopped_reason = (
                        f"Completed {self.pacing.max_pages} Wellfound scroll batch(es)."
                    )
                    break

                self._emit(
                    phase="paginating",
                    message=f"Loading more Wellfound jobs (batch {batch_idx + 1})...",
                )
                prev_ids = {c.job_id for c in all_cards}
                if not self._load_more_jobs(feed_page, prev_ids):
                    stats.stopped_reason = "Finished all available jobs on Wellfound feed."
                    break
        finally:
            try:
                feed_page.close()
            except Exception:  # noqa: BLE001
                pass

        if not stats.stopped_reason:
            stats.stopped_reason = "Finished applying to all eligible Wellfound jobs."
        return stats

    def _open_feed(self, page: Page, stats: RunStats) -> bool:
        try:
            page.goto(self.search_url, wait_until="domcontentloaded", timeout=35_000)
            page.wait_for_timeout(1_200)
        except Exception as exc:  # noqa: BLE001
            stats.session_valid = False
            stats.stopped_reason = f"Could not reach Wellfound jobs feed: {exc}"
            logger.error(stats.stopped_reason)
            return False

        if is_wellfound_login_redirect(page):
            stats.session_valid = False
            stats.stopped_reason = (
                "Wellfound session expired. Click 'Sign in to Wellfound' to log in again."
            )
            logger.error(stats.stopped_reason)
            return False

        block = detect_access_block(page, platform_label="Wellfound")
        if block:
            stats.blocked = True
            stats.stopped_reason = block
            logger.error(block)
            return False

        combined_selector = ", ".join(CARD_CONTAINER_SELECTORS)
        try:
            page.wait_for_selector(combined_selector, timeout=10_000)
        except PlaywrightTimeoutError:
            block = detect_access_block(page, platform_label="Wellfound")
            if block:
                stats.blocked = True
                stats.stopped_reason = block
                return False
            if is_wellfound_login_redirect(page):
                stats.session_valid = False
                stats.stopped_reason = (
                    "Wellfound session expired. Click 'Sign in to Wellfound' to log in again."
                )
                return False
        return True

    def extract_cards_from_current_feed(self, page: Page) -> list[JobCard]:
        extracted: list[JobCard] = []
        seen_ids: set[str] = set()

        for selector in CARD_CONTAINER_SELECTORS:
            try:
                loc = page.locator(selector)
                count = loc.count()
            except Exception:  # noqa: BLE001
                continue
            if count == 0:
                continue
            for idx in range(count):
                card = self._parse_single_card(loc.nth(idx))
                if card is None or card.job_id in seen_ids:
                    continue
                seen_ids.add(card.job_id)
                extracted.append(card)
            if extracted:
                return extracted

        # Fallback: discover links to /jobs/<id>
        try:
            links = page.locator("a[href*='/jobs/']")
            for idx in range(links.count()):
                link = links.nth(idx)
                href = (link.get_attribute("href") or "").strip()
                if not href or not _JOB_ID_FROM_URL_RE.search(href):
                    continue
                title = link.inner_text(timeout=1_000).strip()
                if not title:
                    continue
                job_url = urljoin(WELLFOUND_BASE_URL, href)
                job_id = extract_wellfound_job_id(job_url)
                if job_id in seen_ids:
                    continue
                seen_ids.add(job_id)
                extracted.append(
                    JobCard(
                        job_id=job_id,
                        title=title,
                        company="Wellfound Startup",
                        experience="",
                        salary="",
                        location="",
                        job_url=job_url,
                    )
                )
        except Exception:  # noqa: BLE001
            pass

        return extracted

    def _parse_single_card(self, card_loc: Locator) -> JobCard | None:
        title = ""
        href = ""
        for selector in (
            "a[data-test='JobTitle']",
            "[data-test='JobTitle']",
            "a[href*='/jobs/']",
            "h2 a",
            "h3 a",
            "a",
        ):
            try:
                link = card_loc.locator(selector).first
                if link.count() == 0:
                    continue
                cand_href = (link.get_attribute("href") or "").strip()
                cand_title = link.inner_text(timeout=1_200).strip()
                if cand_title and cand_href:
                    title = cand_title
                    href = cand_href
                    break
            except Exception:  # noqa: BLE001
                continue

        if not title or not href:
            return None

        href_lower = href.lower().split("?", 1)[0]
        if any(href_lower.rstrip("/") == bad or href_lower.startswith(f"{bad}/") for bad in _NON_LISTING_JOB_PATHS):
            return None

        job_url = urljoin(WELLFOUND_BASE_URL, href)
        raw_id = (
            (card_loc.get_attribute("data-job-id") or "").strip()
            or (card_loc.get_attribute("data-id") or "").strip()
        )
        job_id = extract_wellfound_job_id(job_url, fallback=raw_id)

        company = (card_loc.get_attribute("data-company") or "").strip()
        if not company:
            company = first_text(
                card_loc,
                (
                    "[data-test='StartupName']",
                    "[data-test*='startup-name']",
                    "[class*='companyName']",
                    "[class*='company']",
                    "[class*='startup']",
                    "a[href*='/company/']",
                    "h4",
                ),
                default="Unknown Startup",
            )
        if not company or company == title:
            # Check ancestor startup container if nested inside StartupResult
            try:
                ancestor_name = card_loc.evaluate(
                    """(el) => {
                        const group = el.closest("[data-test='StartupResult'], [data-startup-id], section");
                        if (!group) return "";
                        const h = group.querySelector("[data-test='StartupName'], a[href*='/company/'], h2, h3");
                        return h ? (h.textContent || "").trim() : "";
                    }"""
                )
                if ancestor_name:
                    company = ancestor_name
            except Exception:  # noqa: BLE001
                pass

        salary = first_text(
            card_loc,
            ("[data-test*='salary']", "[data-test*='compensation']", "[class*='salary']", "[class*='compensation']"),
            default="",
        )
        location = first_text(
            card_loc,
            ("[data-test*='location']", "[class*='location']"),
            default="",
        )

        return JobCard(
            job_id=job_id,
            title=title,
            company=company or "Unknown Startup",
            experience="",
            salary=salary,
            location=location,
            job_url=job_url,
        )

    def _load_more_jobs(self, page: Page, prev_ids: set[str]) -> bool:
        clicked = False
        for selector in LOAD_MORE_SELECTORS:
            try:
                btn = page.locator(selector).first
                if btn.count() > 0 and is_element_actionable(btn):
                    btn.click(timeout=5_000)
                    clicked = True
                    break
            except Exception:  # noqa: BLE001
                continue

        if not clicked:
            try:
                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            except Exception:  # noqa: BLE001
                return False

        # Wait briefly for new job listings to append
        for _ in range(6):
            if self.stop_event.is_set():
                return False
            page.wait_for_timeout(450)
            current_ids = {c.job_id for c in self.extract_cards_from_current_feed(page)}
            if current_ids - prev_ids:
                return True
        return False

    def _process_job_card(
        self,
        context: BrowserContext,
        card: JobCard,
        stats: RunStats,
    ) -> bool:
        self._emit(
            phase="applying",
            current_job={
                "job_id": card.job_id,
                "title": card.title,
                "company": card.company,
                "url": card.job_url,
                "platform": "wellfound",
            },
            message=f"[Wellfound] Opening {card.title} @ {card.company}...",
        )

        if is_wellfound_external_url(card.job_url):
            self.store.record(
                platform="wellfound",
                job_id=card.job_id,
                title=card.title,
                company=card.company,
                url=card.job_url,
                location=card.location,
                salary=card.salary,
                status="SKIPPED_EXTERNAL",
                detail="Job link points outside wellfound.com.",
                search_url=self.search_url,
            )
            stats.skipped_external += 1
            return False

        job_page = context.new_page()
        try:
            try:
                job_page.goto(card.job_url, wait_until="domcontentloaded", timeout=35_000)
                try:
                    job_page.wait_for_load_state("load", timeout=12_000)
                except PlaywrightTimeoutError:
                    pass
            except Exception as exc:  # noqa: BLE001
                self.store.record(
                    platform="wellfound",
                    job_id=card.job_id,
                    title=card.title,
                    company=card.company,
                    url=card.job_url,
                    location=card.location,
                    salary=card.salary,
                    status="FAILED",
                    detail=f"Failed to load Wellfound job page: {exc}",
                    search_url=self.search_url,
                )
                stats.failed += 1
                return False

            button_kind, apply_btn = self._wait_for_apply_state(job_page, stats)
            if stats.blocked or not stats.session_valid or self._limit_reached:
                return False

            if is_wellfound_external_url(job_page.url):
                self.store.record(
                    platform="wellfound",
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
                logger.info("Wellfound skipped external redirect: %s @ %s -> %s", card.title, card.company, job_page.url)
                return False

            if button_kind == "ALREADY_APPLIED":
                self.store.record(
                    platform="wellfound",
                    job_id=card.job_id,
                    title=card.title,
                    company=card.company,
                    url=card.job_url,
                    location=card.location,
                    salary=card.salary,
                    status="ALREADY_APPLIED",
                    detail="Already applied on Wellfound.",
                    search_url=self.search_url,
                )
                stats.already_applied += 1
                logger.info("Wellfound already applied: %s @ %s (%s)", card.title, card.company, job_page.url)
                return False

            if button_kind == "EXTERNAL":
                self.store.record(
                    platform="wellfound",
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
                logger.info("Wellfound skipped external: %s @ %s (%s)", card.title, card.company, job_page.url)
                return False

            if button_kind == "MISSING" or apply_btn is None:
                self.store.record(
                    platform="wellfound",
                    job_id=card.job_id,
                    title=card.title,
                    company=card.company,
                    url=card.job_url,
                    location=card.location,
                    salary=card.salary,
                    status="SKIPPED_UNAVAILABLE",
                    detail="Apply button not available on Wellfound listing.",
                    search_url=self.search_url,
                )
                stats.skipped_unavailable += 1
                logger.warning(
                    "Wellfound skipped unavailable (no Apply button after wait): %s @ %s (%s)",
                    card.title,
                    card.company,
                    job_page.url,
                )
                return False

            # Update salary/location from detail page if missing on card
            salary = card.salary or first_text(
                job_page,
                ("[data-test*='salary']", "[data-test*='compensation']", "[class*='salary']", "[class*='compensation']"),
                default="",
            )
            location = card.location or first_text(
                job_page,
                ("[data-test*='location']", "[class*='location']"),
                default="",
            )
            jd_snippet = first_text(job_page, JD_SNIPPET_SELECTORS, default="")[:2000]
            job_meta = {
                "platform": "wellfound",
                "job_id": card.job_id,
                "title": card.title,
                "company": card.company,
                "salary": salary,
                "location": location,
                "jd_excerpt": jd_snippet,
            }

            pages_before = set(context.pages)
            try:
                apply_btn.click(timeout=10_000)
            except Exception as exc:  # noqa: BLE001
                self.store.record(
                    platform="wellfound",
                    job_id=card.job_id,
                    title=card.title,
                    company=card.company,
                    url=card.job_url,
                    location=location,
                    salary=salary,
                    status="FAILED",
                    detail=f"Could not click Wellfound Apply button: {exc}",
                    search_url=self.search_url,
                )
                stats.failed += 1
                return False

            job_page.wait_for_timeout(500)

            new_pages = [p for p in context.pages if p not in pages_before]
            if new_pages:
                opened_external = False
                external_dest = ""
                for new_p in new_pages:
                    try:
                        new_p.wait_for_load_state("domcontentloaded", timeout=4_000)
                    except Exception:  # noqa: BLE001
                        pass
                    if is_wellfound_external_url(new_p.url):
                        opened_external = True
                        external_dest = new_p.url
                    try:
                        new_p.close()
                    except Exception:  # noqa: BLE001
                        pass
                if opened_external:
                    self.store.record(
                        platform="wellfound",
                        job_id=card.job_id,
                        title=card.title,
                        company=card.company,
                        url=card.job_url,
                        location=location,
                        salary=salary,
                        status="SKIPPED_EXTERNAL",
                        detail=f"Apply opened external website ({external_dest}).",
                        search_url=self.search_url,
                    )
                    stats.skipped_external += 1
                    return False

            if is_wellfound_external_url(job_page.url):
                self.store.record(
                    platform="wellfound",
                    job_id=card.job_id,
                    title=card.title,
                    company=card.company,
                    url=card.job_url,
                    location=location,
                    salary=salary,
                    status="SKIPPED_EXTERNAL",
                    detail=f"Apply redirected to external site ({job_page.url}).",
                    search_url=self.search_url,
                )
                stats.skipped_external += 1
                return False

            block = detect_access_block(job_page, platform_label="Wellfound")
            if block:
                stats.blocked = True
                stats.stopped_reason = block
                return False

            limit_msg = self._detect_max_active_applications(job_page)
            if limit_msg:
                self._limit_reached = True
                stats.stopped_reason = f"Stopped Wellfound: {limit_msg}"
                logger.warning(
                    "Wellfound active application limit reached (%s); closing automatically.",
                    limit_msg,
                )
                return False

            applied_ok, qa_log, note = self._handle_apply_modal(job_page, card, job_meta)
            if note and note.startswith("BLOCKED:"):
                stats.blocked = True
                stats.stopped_reason = note[len("BLOCKED:") :].strip()
                return False
            if note and note.startswith("LIMIT_REACHED:"):
                limit_detail = note[len("LIMIT_REACHED:") :].strip() or (
                    "You've reached the maximum number of active applications."
                )
                self._limit_reached = True
                stats.stopped_reason = f"Stopped Wellfound: {limit_detail}"
                logger.warning(
                    "Wellfound active application limit reached (%s); closing automatically.",
                    limit_detail,
                )
                return False
            if note == "EXTERNAL_REDIRECT":
                self.store.record(
                    platform="wellfound",
                    job_id=card.job_id,
                    title=card.title,
                    company=card.company,
                    url=card.job_url,
                    location=location,
                    salary=salary,
                    status="SKIPPED_EXTERNAL",
                    detail="Redirected to external website during Wellfound apply flow.",
                    qa=qa_log,
                    search_url=self.search_url,
                )
                stats.skipped_external += 1
                return False
            if note and note.startswith("SKIPPED_UNAVAILABLE:"):
                skip_detail = note[len("SKIPPED_UNAVAILABLE:") :].strip() or (
                    "Send application button is disabled or not clickable."
                )
                self.store.record(
                    platform="wellfound",
                    job_id=card.job_id,
                    title=card.title,
                    company=card.company,
                    url=card.job_url,
                    location=location,
                    salary=salary,
                    status="SKIPPED_UNAVAILABLE",
                    detail=skip_detail,
                    qa=qa_log,
                    search_url=self.search_url,
                )
                stats.skipped_unavailable += 1
                logger.info(
                    "Wellfound skipped unavailable: %s @ %s -> %s",
                    card.title,
                    card.company,
                    skip_detail,
                )
                return False

            if applied_ok:
                detail = (
                    f"Applied on Wellfound ({len(qa_log)} field(s) filled)"
                    if qa_log
                    else "Applied on Wellfound (1-click)"
                )
                self.store.record(
                    platform="wellfound",
                    job_id=card.job_id,
                    title=card.title,
                    company=card.company,
                    url=card.job_url,
                    location=location,
                    salary=salary,
                    status="APPLIED",
                    detail=detail,
                    qa=qa_log,
                    search_url=self.search_url,
                )
                stats.applied += 1
                logger.info("Wellfound applied: %s @ %s (%d fields)", card.title, card.company, len(qa_log))
                return True

            self.store.record(
                platform="wellfound",
                job_id=card.job_id,
                title=card.title,
                company=card.company,
                url=card.job_url,
                location=location,
                salary=salary,
                status="FAILED",
                detail=note or "Wellfound application confirmation not detected.",
                qa=qa_log,
                search_url=self.search_url,
            )
            stats.failed += 1
            logger.warning("Wellfound failed: %s @ %s -> %s", card.title, card.company, note)
            return False
        finally:
            try:
                job_page.close()
            except Exception:  # noqa: BLE001
                pass

    def _is_site_chrome(self, loc: Locator) -> bool:
        try:
            return bool(
                loc.evaluate(
                    """(el) => {
                        if (el.closest('nav, [role="navigation"], footer')) return true;
                        const hdr = el.closest('header');
                        if (hdr && !el.closest('main')) return true;
                        return false;
                    }"""
                )
            )
        except Exception:  # noqa: BLE001
            return False

    def _wait_for_apply_state(
        self,
        job_page: Page,
        stats: RunStats | None = None,
        timeout_ms: int = 15_000,
        step_ms: int = 350,
    ) -> tuple[str, Locator | None]:
        """Poll until a real Apply / External / Already Applied control renders or timeout elapses."""
        elapsed = 0
        while elapsed <= timeout_ms:
            if self.stop_event.is_set():
                return "MISSING", None

            if is_wellfound_login_redirect(job_page):
                if stats is not None:
                    stats.session_valid = False
                    stats.stopped_reason = "Wellfound session expired mid-run. Please sign in again."
                return "MISSING", None

            block = detect_access_block(job_page, platform_label="Wellfound")
            if block:
                if stats is not None:
                    stats.blocked = True
                    stats.stopped_reason = block
                return "MISSING", None

            limit_msg = self._detect_max_active_applications(job_page)
            if limit_msg:
                self._limit_reached = True
                if stats is not None:
                    stats.stopped_reason = f"Stopped Wellfound: {limit_msg}"
                logger.warning(
                    "Wellfound active application limit reached (%s); closing automatically.",
                    limit_msg,
                )
                return "MISSING", None

            if is_wellfound_external_url(job_page.url):
                return "EXTERNAL", None

            button_kind, apply_btn = self._inspect_apply_button(job_page)
            if button_kind != "MISSING":
                return button_kind, apply_btn

            if elapsed >= timeout_ms:
                break
            job_page.wait_for_timeout(step_ms)
            elapsed += step_ms
        return "MISSING", None

    def _inspect_apply_button(self, job_page: Page) -> tuple[str, Locator | None]:
        for selector in ALREADY_APPLIED_SELECTORS:
            try:
                locs = job_page.locator(selector)
                count = min(locs.count(), 12)
                for idx in range(count):
                    loc = locs.nth(idx)
                    if not loc.is_visible() or self._is_site_chrome(loc):
                        continue
                    text = re.sub(r"\s+", " ", loc.inner_text(timeout=1_200)).strip().lower()
                    if not text or any(noise in text for noise in _NAV_LINK_NOISE_TEXT):
                        continue
                    if (
                        text == "applied"
                        or "already applied" in text
                        or "application sent" in text
                        or "you have applied" in text
                        or "you've applied" in text
                    ):
                        return "ALREADY_APPLIED", loc
            except Exception:  # noqa: BLE001
                continue

        for selector in APPLY_BUTTON_SELECTORS:
            try:
                locs = job_page.locator(selector)
                count = min(locs.count(), 12)
                for idx in range(count):
                    loc = locs.nth(idx)
                    if not loc.is_visible() or self._is_site_chrome(loc):
                        continue
                    text = re.sub(r"\s+", " ", loc.inner_text(timeout=1_500)).strip().lower()
                    if not text or any(noise in text for noise in _NAV_LINK_NOISE_TEXT):
                        continue
                    href = (loc.get_attribute("href") or "").strip()
                    data_test = (loc.get_attribute("data-test") or "").lower()
                    disabled = (
                        loc.get_attribute("disabled") is not None
                        or (loc.get_attribute("aria-disabled") or "").lower() == "true"
                    )

                    if "already applied" in text or text == "applied":
                        return "ALREADY_APPLIED", loc
                    if (
                        "external" in text
                        or "company site" in text
                        or "company website" in text
                        or "apply externally" in text
                        or is_wellfound_external_url(href)
                    ):
                        return "EXTERNAL", loc
                    if disabled:
                        continue
                    if "apply" in text or "applybutton" in data_test or "apply-button" in data_test:
                        return "INTERNAL", loc
            except Exception:  # noqa: BLE001
                continue
        return "MISSING", None

    def _find_modal(self, job_page: Page) -> Locator | None:
        for selector in MODAL_SELECTORS:
            try:
                locs = job_page.locator(selector)
                for idx in range(min(locs.count(), 4)):
                    candidate = locs.nth(idx)
                    if candidate.is_visible():
                        return candidate
            except Exception:  # noqa: BLE001
                continue
        return None

    def _find_error_phrase(self, scope: Locator | Page) -> str:
        try:
            text = scope.inner_text(timeout=1_500).lower()
        except Exception:  # noqa: BLE001
            return ""
        for err in ERROR_PHRASES:
            if err in text:
                return err
        return ""

    def _find_alert_error(self, job_page: Page) -> str:
        try:
            alerts = job_page.locator("[role='alert']")
            for idx in range(min(alerts.count(), 4)):
                alert = alerts.nth(idx)
                if not alert.is_visible():
                    continue
                err = self._find_error_phrase(alert)
                if err:
                    return err
        except Exception:  # noqa: BLE001
            pass
        return ""

    def _is_confirmed(self, job_page: Page) -> bool:
        for selector in ALREADY_APPLIED_SELECTORS:
            try:
                loc = job_page.locator(selector)
                for idx in range(min(loc.count(), 3)):
                    item = loc.nth(idx)
                    if item.is_visible():
                        txt = item.inner_text(timeout=1_000).strip().lower()
                        if "applied" in txt:
                            return True
            except Exception:  # noqa: BLE001
                continue

        try:
            body_text = job_page.locator("body").inner_text(timeout=1_500).lower()
            if any(err in body_text for err in ERROR_PHRASES):
                return False
            if any(phrase in body_text for phrase in CONFIRMATION_PHRASES):
                return True
        except Exception:  # noqa: BLE001
            pass
        return False

    def _wait_for_modal_or_confirmation(
        self, job_page: Page, timeout_ms: int = 8_000, step_ms: int = 300
    ) -> tuple[bool, bool, Locator | None]:
        elapsed = 0
        while elapsed <= timeout_ms:
            if self.stop_event.is_set():
                return False, False, None
            if is_wellfound_external_url(job_page.url):
                return False, True, None
            modal = self._find_modal(job_page)
            if modal is not None:
                return False, False, modal
            if self._is_confirmed(job_page):
                return True, False, None
            if elapsed >= timeout_ms:
                break
            job_page.wait_for_timeout(step_ms)
            elapsed += step_ms
        return False, False, None

    def _scan_modal_fields(self, modal: Locator) -> list[dict[str, Any]]:
        """Single-pass DOM scan of visible inputs, textareas, selects, radios, and checkboxes."""
        return modal.evaluate(
            """(root) => {
                const isVisible = (el) => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') <= 0.05) {
                        return false;
                    }
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                };

                const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();

                const getLabelFor = (el) => {
                    if (el.id) {
                        const lbl = root.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                        if (lbl) return clean(lbl.textContent);
                    }
                    const wrapLabel = el.closest('label');
                    if (wrapLabel) return clean(wrapLabel.textContent);
                    if (el.getAttribute('aria-label')) return clean(el.getAttribute('aria-label'));
                    const fieldWrap = el.closest('fieldset, [data-test*="field"], .field, .form-group, div');
                    if (fieldWrap) {
                        const lbl = fieldWrap.querySelector('legend, label, .label, [class*="label"]');
                        if (lbl && !lbl.contains(el)) return clean(lbl.textContent);
                    }
                    const prev = el.previousElementSibling;
                    if (prev) return clean(prev.textContent);
                    return clean(el.getAttribute('placeholder') || el.getAttribute('name') || '');
                };

                const isRequired = (el, labelText) => {
                    if (el.required || el.getAttribute('aria-required') === 'true' || el.getAttribute('data-required') === 'true') {
                        return true;
                    }
                    const txt = (labelText || '').toLowerCase();
                    if (txt.includes('optional')) return false;
                    if (txt.includes('*') || txt.includes('(required)') || txt.endsWith(' required')) return true;
                    const fieldWrap = el.closest('fieldset, [data-test*="field"], .field, .form-group');
                    if (fieldWrap) {
                        const lbl = fieldWrap.querySelector('legend, label, .label, [class*="label"]');
                        const lt = clean(lbl ? lbl.textContent : '').toLowerCase();
                        if (lt.includes('optional')) return false;
                        if (lt.includes('*') || lt.includes('(required)')) return true;
                    }
                    return false;
                };

                const fields = [];
                const seenRadioGroups = new Set();
                const seenCheckboxGroups = new Set();

                // Assign stable temp marker so Python can locate exact elements reliably
                let counter = 0;
                const tagEl = (el) => {
                    const id = `wf_f_${counter++}`;
                    el.setAttribute('data-wf-idx', id);
                    return id;
                };

                const nodes = root.querySelectorAll('input, textarea, select');
                for (const el of nodes) {
                    if (el.disabled) continue;
                    const tag = el.tagName.toLowerCase();
                    const type = (el.getAttribute('type') || '').toLowerCase();
                    if (type === 'hidden' || type === 'submit' || type === 'button' || type === 'file') continue;

                    if (tag === 'input' && type === 'radio') {
                        const groupKey = el.name || `radio_${counter}`;
                        if (seenRadioGroups.has(groupKey)) continue;
                        seenRadioGroups.add(groupKey);

                        const groupInputs = Array.from(
                            el.name
                                ? root.querySelectorAll(`input[type="radio"][name="${CSS.escape(el.name)}"]`)
                                : [el]
                        ).filter((r) => !r.disabled);

                        const fieldset = el.closest('fieldset, [role="radiogroup"], [data-test*="field"], .field, .form-group');
                        let qLabel = '';
                        if (fieldset) {
                            const legend = fieldset.querySelector('legend, .question, [class*="question"], [class*="label"]');
                            if (legend) qLabel = clean(legend.textContent);
                        }
                        if (!qLabel) qLabel = clean(el.name || 'Choose an option');

                        const options = [];
                        let alreadySelected = false;
                        for (const r of groupInputs) {
                            if (r.checked) alreadySelected = true;
                            const lbl = (r.id
                                ? root.querySelector(`label[for="${CSS.escape(r.id)}"]`)
                                : null) || r.closest('label');
                            const optText = clean(lbl ? lbl.textContent : r.value);
                            if (!optText) continue;
                            const optIdx = tagEl(r);
                            options.push({ text: optText, value: r.value || '', idx: optIdx });
                        }
                        const isInvalid = (el) => {
                            try {
                                return el.getAttribute('aria-invalid') === 'true'
                                    || (typeof el.matches === 'function' && el.matches(':invalid'));
                            } catch (_) {
                                return false;
                            }
                        };
                        if (options.length > 0 && !alreadySelected) {
                            fields.push({
                                kind: 'radio',
                                label: qLabel,
                                placeholder: '',
                                name: el.name || '',
                                id: el.id || '',
                                required: groupInputs.some((r) => isRequired(r, qLabel)),
                                invalid: groupInputs.some((r) => isInvalid(r)),
                                value: '',
                                options,
                            });
                        }
                        continue;
                    }

                    if (tag === 'input' && type === 'checkbox') {
                        const groupKey = el.name || `cb_${counter}`;
                        if (seenCheckboxGroups.has(groupKey)) continue;
                        seenCheckboxGroups.add(groupKey);

                        const groupInputs = Array.from(
                            el.name
                                ? root.querySelectorAll(`input[type="checkbox"][name="${CSS.escape(el.name)}"]`)
                                : [el]
                        ).filter((c) => !c.disabled);

                        const fieldset = el.closest('fieldset, [role="group"], [data-test*="field"], .field, .form-group');
                        let qLabel = '';
                        if (fieldset) {
                            const legend = fieldset.querySelector('legend, .question, [class*="question"], [class*="label"]');
                            if (legend) qLabel = clean(legend.textContent);
                        }
                        if (!qLabel) qLabel = getLabelFor(el);

                        const options = [];
                        let anyChecked = false;
                        for (const c of groupInputs) {
                            if (c.checked) anyChecked = true;
                            const lbl = c.id
                                ? root.querySelector(`label[for="${CSS.escape(c.id)}"]`)
                                : c.closest('label');
                            const optText = clean(lbl ? lbl.textContent : c.value) || qLabel;
                            const optIdx = tagEl(c);
                            options.push({ text: optText, idx: optIdx });
                        }
                        if (options.length > 0 && !anyChecked) {
                            fields.push({
                                kind: 'checkbox',
                                label: qLabel,
                                placeholder: '',
                                name: el.name || '',
                                id: el.id || '',
                                required: groupInputs.some((c) => isRequired(c, qLabel)),
                                invalid: groupInputs.some((c) => {
                                    try {
                                        return c.getAttribute('aria-invalid') === 'true'
                                            || (typeof c.matches === 'function' && c.matches(':invalid'));
                                    } catch (_) {
                                        return false;
                                    }
                                }),
                                value: '',
                                options,
                            });
                        }
                        continue;
                    }

                    if (!isVisible(el)) continue;

                    const label = getLabelFor(el);
                    const required = isRequired(el, label);
                    const idx = tagEl(el);
                    const role = (el.getAttribute('role') || '').toLowerCase();
                    const ariaAutocomplete = (el.getAttribute('aria-autocomplete') || '').toLowerCase();
                    const selectCtrl = el.closest(
                        '[class*="select__control" i], [class*="-control"], [class*="select" i], [role="combobox"], [data-test*="select" i]'
                    );
                    const isSelectInput = Boolean(
                        /^react-select/i.test(el.id || '') ||
                        role === 'combobox' ||
                        ariaAutocomplete === 'list' ||
                        el.hasAttribute('aria-controls') ||
                        (tag === 'input' && type === 'text' && selectCtrl)
                    );
                    const containerText = selectCtrl ? clean(selectCtrl.textContent).slice(0, 140) : '';

                    const isFieldInvalid = (() => {
                        try {
                            return el.getAttribute('aria-invalid') === 'true'
                                || (typeof el.matches === 'function' && el.matches(':invalid'));
                        } catch (_) {
                            return false;
                        }
                    })();

                    if (tag === 'select') {
                        const opts = Array.from(el.options)
                            .map((o) => clean(o.textContent))
                            .filter((t) => t && !/^select\b|^choose\b|^--/i.test(t));
                        fields.push({
                            kind: 'select',
                            idx,
                            label,
                            placeholder: '',
                            name: el.name || '',
                            id: el.id || '',
                            required,
                            invalid: isFieldInvalid,
                            value: el.value || '',
                            options: opts.map((t) => ({ text: t, idx })),
                            isSelectInput: true,
                            containerText,
                        });
                    } else if (tag === 'textarea') {
                        fields.push({
                            kind: 'textarea',
                            idx,
                            label,
                            placeholder: el.getAttribute('placeholder') || '',
                            name: el.name || '',
                            id: el.id || '',
                            required,
                            invalid: isFieldInvalid,
                            value: clean(el.value || ''),
                            options: [],
                            isSelectInput: false,
                            containerText: '',
                        });
                    } else {
                        const inputMode = (el.getAttribute('inputmode') || '').toLowerCase();
                        const kind = (type === 'number' || inputMode === 'numeric' || inputMode === 'decimal')
                            ? 'number'
                            : 'text';
                        fields.push({
                            kind,
                            idx,
                            label,
                            placeholder: el.getAttribute('placeholder') || '',
                            name: el.name || '',
                            id: el.id || '',
                            required,
                            invalid: isFieldInvalid,
                            value: clean(el.value || ''),
                            options: [],
                            isSelectInput,
                            containerText,
                        });
                    }
                }
                return fields;
            }"""
        )

    def _find_modal_submit(
        self,
        scope: Locator | Page,
        *,
        skip_chrome: bool = False,
        selectors: tuple[str, ...] = MODAL_SUBMIT_SELECTORS,
    ) -> Locator | None:
        for selector in selectors:
            try:
                locs = scope.locator(selector)
                count = min(locs.count(), 12)
                for idx in range(count - 1, -1, -1):
                    btn = locs.nth(idx)
                    if skip_chrome and self._is_site_chrome(btn):
                        continue
                    if not is_element_actionable(btn):
                        continue
                    txt = re.sub(r"\s+", " ", btn.inner_text(timeout=1_000)).strip().lower()
                    if not txt or txt in _SUBMIT_IGNORED_TEXT:
                        continue
                    return btn
            except Exception:  # noqa: BLE001
                continue
        return None

    def _has_visible_disabled_submit(self, scope: Locator) -> bool:
        for selector in MODAL_SUBMIT_SELECTORS:
            try:
                locs = scope.locator(selector)
                count = min(locs.count(), 8)
                for idx in range(count):
                    btn = locs.nth(idx)
                    if not btn.is_visible():
                        continue
                    txt = re.sub(r"\s+", " ", btn.inner_text(timeout=1_000)).strip().lower()
                    if not txt or txt in _SUBMIT_IGNORED_TEXT:
                        continue
                    if not is_element_actionable(btn):
                        return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def _collect_button_labels(self, scope: Locator) -> list[str]:
        try:
            labels = scope.evaluate(
                """(root) => Array.from(root.querySelectorAll('button, [role="button"], input[type="submit"]'))
                    .slice(0, 15)
                    .map((el) => ((el.innerText || el.value || el.getAttribute('aria-label') || '') + '').replace(/\\s+/g, ' ').trim())
                    .filter(Boolean)"""
            )
            return labels if isinstance(labels, list) else []
        except Exception:  # noqa: BLE001
            return []

    def _detect_max_active_applications(self, scope: Locator | Page) -> str:
        try:
            target = scope.locator("body") if isinstance(scope, Page) else scope
            text = target.inner_text(timeout=1_500)
        except Exception:  # noqa: BLE001
            return ""
        if not text:
            return ""
        for pattern in _MAX_ACTIVE_APPLICATIONS_PATTERNS:
            match = pattern.search(text)
            if match:
                snippet = re.sub(r"\s+", " ", match.group(0)).strip()
                if snippet:
                    return snippet[:160]
        return ""

    def _detect_modal_constraint_reason(self, scope: Locator) -> str:
        try:
            text = scope.inner_text(timeout=1_000)
        except Exception:  # noqa: BLE001
            return ""
        if not text:
            return ""
        for pattern in _MODAL_CONSTRAINT_PATTERNS:
            match = pattern.search(text)
            if match:
                snippet = re.sub(r"\s+", " ", match.group(0)).strip()
                if snippet:
                    return snippet[:160]
        return ""

    def _disabled_submit_detail(self, scope: Locator, reason: str = "") -> str:
        resolved = reason or self._detect_modal_constraint_reason(scope)
        if resolved:
            return f"Send application button is not clickable ({resolved})."
        return "Send application button is disabled or not clickable."

    def _wait_for_modal_ready(
        self,
        job_page: Page,
        modal: Locator,
        *,
        timeout_ms: int = 10_000,
        constraint_grace_ms: int = 1_500,
        step_ms: int = 300,
    ) -> tuple[str, Locator, list[dict[str, Any]], str]:
        """Wait until the opened modal finishes rendering fields or a submit button."""
        elapsed = 0
        active_modal = modal
        constraint_detected_at: int | None = None
        constraint_reason = ""
        while elapsed <= timeout_ms:
            if self.stop_event.is_set():
                return "STOPPED", active_modal, [], ""
            if is_wellfound_external_url(job_page.url):
                return "EXTERNAL", active_modal, [], ""
            limit_msg = self._detect_max_active_applications(job_page)
            if limit_msg:
                return "LIMIT_REACHED", active_modal, [], limit_msg
            if self._is_confirmed(job_page):
                return "CONFIRMED", active_modal, [], ""

            active_modal = self._find_modal(job_page) or active_modal
            try:
                fields = self._scan_modal_fields(active_modal)
            except Exception:  # noqa: BLE001
                fields = []
            submit_btn = self._find_modal_submit(active_modal)
            if fields or submit_btn is not None:
                return "READY", active_modal, fields, ""

            if self._has_visible_disabled_submit(active_modal):
                if constraint_detected_at is None:
                    reason = self._detect_modal_constraint_reason(active_modal)
                    if reason:
                        constraint_detected_at = elapsed
                        constraint_reason = reason
                elif elapsed - constraint_detected_at >= constraint_grace_ms:
                    return (
                        "DISABLED",
                        active_modal,
                        [],
                        self._disabled_submit_detail(active_modal, constraint_reason),
                    )
            else:
                constraint_detected_at = None
                constraint_reason = ""

            if elapsed >= timeout_ms:
                break
            job_page.wait_for_timeout(step_ms)
            elapsed += step_ms

        if self._has_visible_disabled_submit(active_modal):
            return (
                "DISABLED",
                active_modal,
                [],
                self._disabled_submit_detail(active_modal, constraint_reason),
            )
        return "TIMEOUT", active_modal, [], ""

    def _click_modal_submit(
        self,
        job_page: Page,
        modal: Locator,
        *,
        timeout_ms: int = 10_000,
        constraint_grace_ms: int = 1_500,
        step_ms: int = 300,
    ) -> tuple[str, str]:
        """Wait for the modal submit button to appear and become actionable, then click it."""
        elapsed = 0
        active_modal = modal
        constraint_detected_at: int | None = None
        constraint_reason = ""
        saw_unclickable_submit = False

        while elapsed <= timeout_ms:
            if self.stop_event.is_set():
                return "STOPPED", "Stopped by user."
            if is_wellfound_external_url(job_page.url) or self._is_confirmed(job_page):
                return "CLICKED", ""
            limit_msg = self._detect_max_active_applications(job_page)
            if limit_msg:
                return "LIMIT_REACHED", limit_msg

            active_modal = self._find_modal(job_page) or active_modal
            btn = self._find_modal_submit(active_modal)
            has_disabled = False
            if btn is None:
                has_disabled = self._has_visible_disabled_submit(active_modal)
                if not has_disabled:
                    # Some modals mount unambiguous submit controls outside [role='dialog']
                    btn = self._find_modal_submit(
                        job_page,
                        skip_chrome=True,
                        selectors=MODAL_PORTAL_SUBMIT_SELECTORS,
                    )
            if btn is not None:
                constraint_detected_at = None
                constraint_reason = ""
                try:
                    btn.scroll_into_view_if_needed(timeout=2_000)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    btn.click(timeout=5_000)
                    return "CLICKED", ""
                except Exception:  # noqa: BLE001
                    saw_unclickable_submit = True
            elif has_disabled:
                if constraint_detected_at is None:
                    reason = self._detect_modal_constraint_reason(active_modal)
                    if reason:
                        constraint_detected_at = elapsed
                        constraint_reason = reason
                elif elapsed - constraint_detected_at >= constraint_grace_ms:
                    detail = self._disabled_submit_detail(active_modal, constraint_reason)
                    logger.info(
                        "Wellfound modal submit button not clickable after %dms (url=%s, detail=%s)",
                        elapsed,
                        job_page.url,
                        detail,
                    )
                    return "DISABLED", detail
            else:
                constraint_detected_at = None
                constraint_reason = ""

            if elapsed >= timeout_ms:
                break
            job_page.wait_for_timeout(step_ms)
            elapsed += step_ms

        seen_buttons = self._collect_button_labels(active_modal)
        if self._has_visible_disabled_submit(active_modal) or saw_unclickable_submit:
            detail = self._disabled_submit_detail(active_modal, constraint_reason)
            logger.info(
                "Wellfound modal submit button not clickable after %dms (url=%s, modal_buttons=%s, detail=%s)",
                timeout_ms,
                job_page.url,
                seen_buttons,
                detail,
            )
            return "DISABLED", detail

        logger.warning(
            "Wellfound modal submit button not found after %dms (url=%s, modal_buttons=%s)",
            timeout_ms,
            job_page.url,
            seen_buttons,
        )
        return "NOT_FOUND", "Could not find submit button in Wellfound modal."

    def _click_input_or_label(self, input_loc: Locator) -> None:
        try:
            input_loc.check(timeout=2_500, force=True)
            return
        except Exception:  # noqa: BLE001
            pass

        # Custom-styled Wellfound radios/checkboxes (e.g. qualification.location.action)
        # often position the native <input> outside the viewport while keeping the <label> visible.
        input_loc.evaluate(
            """(el) => {
                if (el.id) {
                    const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                    if (lbl) {
                        lbl.scrollIntoView({ block: 'center' });
                        lbl.click();
                        if (el.checked) return;
                    }
                }
                const wrap = el.closest('label');
                if (wrap) {
                    wrap.scrollIntoView({ block: 'center' });
                    wrap.click();
                    if (el.checked) return;
                }
                el.click();
            }"""
        )

    def _click_first_dropdown_option(
        self,
        job_page: Page,
        skip_opt_re: re.Pattern[str],
        *,
        listbox_id: str = "",
    ) -> str:
        selectors: list[str] = []
        if listbox_id:
            escaped = listbox_id.replace("'", "\\'")
            selectors.extend([
                f"[id='{escaped}'] [role='option']",
                f"[id='{escaped}'] div",
                f"[id='{escaped}'] li",
            ])
        selectors.extend([
            "[role='listbox'] [role='option']",
            "[role='option']",
            "[id*='-option-']",
            "[class*='select__option' i]",
            "[class*='-option']",
            "[class*='MenuList' i] > div",
        ])
        for selector in selectors:
            try:
                opts = job_page.locator(selector)
                count = min(opts.count(), 25)
                for idx in range(count):
                    opt = opts.nth(idx)
                    if not opt.is_visible():
                        continue
                    text = re.sub(r"\s+", " ", opt.inner_text(timeout=1_000)).strip()
                    if not text or skip_opt_re.match(text):
                        continue
                    # Avoid clicking an entire listbox container whose innerText joins multiple options
                    if listbox_id and selector.endswith(("div", "li")) and "\n" in opt.inner_text(timeout=1_000).strip():
                        continue
                    if (opt.get_attribute("aria-disabled") or "").lower() == "true":
                        continue
                    try:
                        opt.scroll_into_view_if_needed(timeout=1_500)
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        opt.click(timeout=3_000, force=True)
                    except Exception:  # noqa: BLE001
                        opt.evaluate("(el) => el.click()")
                    return text
            except Exception:  # noqa: BLE001
                continue
        return ""

    def _get_listbox_id(self, trigger: Locator) -> str:
        try:
            direct = (
                trigger.get_attribute("aria-controls")
                or trigger.get_attribute("aria-owns")
                or ""
            ).strip()
            if direct:
                return direct
            return str(
                trigger.evaluate(
                    """(el) => {
                        const ctrl = el.closest('[class*="control" i], [class*="select" i]') || el.parentElement;
                        const inp = ctrl ? ctrl.querySelector('[aria-controls], [aria-owns], input[role="combobox"]') : null;
                        return (inp && (inp.getAttribute('aria-controls') || inp.getAttribute('aria-owns'))) || '';
                    }"""
                )
                or ""
            ).strip()
        except Exception:  # noqa: BLE001
            return ""

    def _is_dropdown_open(self, trigger: Locator, listbox_id: str) -> bool:
        try:
            if (trigger.get_attribute("aria-expanded") or "").lower() == "true":
                return True
        except Exception:  # noqa: BLE001
            pass
        try:
            return bool(
                trigger.evaluate(
                    """(el, id) => {
                        const target = id ? document.getElementById(id) : null;
                        if (target) {
                            const st = window.getComputedStyle(target);
                            if (st.display !== 'none' && st.visibility !== 'hidden' && target.getBoundingClientRect().height > 0) {
                                return true;
                            }
                        }
                        const opt = document.querySelector('[role="listbox"] [role="option"], [role="option"], [id*="-option-"], [class*="select__option" i], [class*="-option"]');
                        if (!opt) return false;
                        const st = window.getComputedStyle(opt);
                        return st.display !== 'none' && st.visibility !== 'hidden' && opt.getBoundingClientRect().height > 0;
                    }""",
                    listbox_id,
                )
            )
        except Exception:  # noqa: BLE001
            return False

    def _open_dropdown_trigger(self, trigger: Locator) -> str:
        """Open a custom select / React Select dropdown once (without double-toggling it closed)."""
        listbox_id = self._get_listbox_id(trigger)
        if self._is_dropdown_open(trigger, listbox_id):
            return listbox_id

        try:
            trigger.scroll_into_view_if_needed(timeout=2_000)
        except Exception:  # noqa: BLE001
            pass

        # Attempt 1: single real click (fires native mousedown -> mouseup -> click -> focus).
        clicked = False
        try:
            trigger.click(timeout=2_500)
            clicked = True
        except Exception:  # noqa: BLE001
            try:
                trigger.click(timeout=2_500, force=True)
                clicked = True
            except Exception:  # noqa: BLE001
                pass

        if not listbox_id:
            listbox_id = self._get_listbox_id(trigger)
        if clicked and self._is_dropdown_open(trigger, listbox_id):
            return listbox_id

        # Attempt 2 (fallback only if the menu did not open): dispatch mousedown directly
        # on the enclosing React Select control container and focus the input.
        try:
            trigger.evaluate(
                """(el) => {
                    const ctrl = el.closest('[class*="select__control" i], [class*="-control"], [role="combobox"]') || el;
                    ctrl.scrollIntoView({ block: 'center' });
                    ctrl.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true, button: 0 }));
                    ctrl.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true, button: 0 }));
                    if (typeof el.focus === 'function') el.focus();
                }"""
            )
        except Exception:  # noqa: BLE001
            pass

        if not listbox_id:
            listbox_id = self._get_listbox_id(trigger)
        return listbox_id

    def _select_suggested_location(
        self,
        job_page: Page,
        modal: Locator,
        *,
        preferred_input_idx: str = "",
        timeout_ms: int = 2_500,
        step_ms: int = 250,
    ) -> tuple[str, str]:
        """Select the first suggested location from Wellfound's 'Please select a location' picker."""
        placeholder_re = re.compile(
            r"^(?:please\s+)?select(?:\s+a\s+location)?$|^choose\b|^--$",
            re.IGNORECASE,
        )
        skip_opt_re = re.compile(
            r"^(?:please\s+)?select(?:\s+a\s+location)?$|^choose\b|^--$|^loading\b|^no\s+options?\b",
            re.IGNORECASE,
        )

        elapsed = 0
        while elapsed <= timeout_ms:
            if self.stop_event.is_set():
                return "", ""

            active_modal = self._find_modal(job_page) or modal

            # 1. Native <select> element inside the modal
            try:
                selects = active_modal.locator("select")
                for idx in range(min(selects.count(), 6)):
                    sel = selects.nth(idx)
                    if not sel.is_visible():
                        continue
                    try:
                        if sel.is_disabled():
                            continue
                    except Exception:  # noqa: BLE001
                        pass
                    info = sel.evaluate(
                        """(el) => {
                            const opts = Array.from(el.options).map((o) => ({
                                value: o.value || '',
                                text: (o.textContent || '').replace(/\\s+/g, ' ').trim(),
                                disabled: !!o.disabled,
                            }));
                            const selOpt = el.options[el.selectedIndex];
                            const curText = selOpt ? (selOpt.textContent || '').replace(/\\s+/g, ' ').trim() : '';
                            const firstText = opts.length ? (opts[0].text || '') : '';
                            const wrap = el.closest('fieldset, [data-test*="field"], .field, .form-group, div');
                            const wrapText = wrap ? (wrap.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 200) : '';
                            return {
                                curValue: el.value || '',
                                curText,
                                firstText,
                                name: el.name || '',
                                id: el.id || '',
                                wrapText,
                                wfIdx: el.getAttribute('data-wf-idx') || '',
                                opts,
                            };
                        }"""
                    )
                    wf_idx = str(info.get("wfIdx") or "")
                    if preferred_input_idx and wf_idx != preferred_input_idx:
                        continue
                    meta_text = (
                        f"{info.get('firstText') or ''} {info.get('name') or ''} "
                        f"{info.get('id') or ''} {info.get('wrapText') or ''}"
                    ).lower()
                    if not preferred_input_idx and not any(
                        tok in meta_text
                        for tok in ("please select a location", "qualification.location", "relocate", "location")
                    ):
                        continue
                    cur_text = str(info.get("curText") or "").strip()
                    cur_val = str(info.get("curValue") or "").strip()
                    real_opts = [
                        o
                        for o in (info.get("opts") or [])
                        if not o.get("disabled")
                        and (o.get("text") or "").strip()
                        and not skip_opt_re.match((o.get("text") or "").strip())
                    ]
                    if not real_opts:
                        continue
                    if cur_val and cur_text and not placeholder_re.match(cur_text):
                        return cur_text, str(info.get("wfIdx") or "")
                    first_opt = real_opts[0]
                    try:
                        sel.select_option(label=first_opt["text"], timeout=3_000)
                    except Exception:  # noqa: BLE001
                        sel.select_option(value=first_opt["value"], timeout=3_000)
                    return str(first_opt["text"]), str(info.get("wfIdx") or "")
            except Exception:  # noqa: BLE001
                pass

            # 2. Custom dropdown / React Select combobox showing "Please select a location"
            trigger: Locator | None = None
            trigger_wf_idx = ""
            candidate_selectors: list[str] = []
            if preferred_input_idx:
                candidate_selectors.append(f"[data-wf-idx='{preferred_input_idx}']")
            candidate_selectors.extend([
                "input[id^='react-select' i]",
                "input[role='combobox']",
                "input[aria-autocomplete='list']",
                "[role='combobox']:has-text('Please select a location')",
                "button:has-text('Please select a location')",
                "[role='button']:has-text('Please select a location')",
                "[class*='control' i]:has-text('Please select a location')",
                "input[placeholder*='select a location' i]",
                "[role='combobox'][aria-placeholder*='location' i]",
                "[class*='placeholder' i]:has-text('Please select a location')",
                "text=Please select a location",
            ])
            for selector in candidate_selectors:
                try:
                    locs = active_modal.locator(selector)
                    for idx in range(min(locs.count(), 6)):
                        cand = locs.nth(idx)
                        if not cand.is_visible():
                            continue
                        trigger = cand
                        try:
                            trigger_wf_idx = (cand.get_attribute("data-wf-idx") or "").strip()
                        except Exception:  # noqa: BLE001
                            trigger_wf_idx = ""
                        break
                    if trigger is not None:
                        break
                except Exception:  # noqa: BLE001
                    continue

            if trigger is not None:
                listbox_id = self._open_dropdown_trigger(trigger)

                for _ in range(5):
                    job_page.wait_for_timeout(200)
                    picked = self._click_first_dropdown_option(
                        job_page,
                        skip_opt_re,
                        listbox_id=listbox_id,
                    )
                    if picked:
                        return picked, trigger_wf_idx

                try:
                    had_placeholder = active_modal.locator("text=Please select a location").count() > 0
                    job_page.keyboard.press("ArrowDown")
                    job_page.wait_for_timeout(250)
                    picked = self._click_first_dropdown_option(
                        job_page,
                        skip_opt_re,
                        listbox_id=listbox_id,
                    )
                    if picked:
                        return picked, trigger_wf_idx
                    if had_placeholder:
                        job_page.keyboard.press("Enter")
                        job_page.wait_for_timeout(200)
                        still_placeholder = active_modal.locator("text=Please select a location").count() > 0
                        if not still_placeholder:
                            return "Suggested location", trigger_wf_idx
                except Exception:  # noqa: BLE001
                    pass

            if elapsed >= timeout_ms:
                break
            job_page.wait_for_timeout(step_ms)
            elapsed += step_ms

        return "", ""

    def _fill_modal_fields(
        self,
        job_page: Page,
        modal: Locator,
        fields: list[dict[str, Any]],
        card: JobCard,
        job_meta: dict[str, Any],
        qa_log: list[dict[str, str]],
        *,
        handled_location_pref: bool = False,
        picked_location: bool = False,
        retry_mode: bool = False,
    ) -> tuple[bool, bool, str | None]:
        """Fill scanned modal fields; returns (handled_location_pref, picked_location, error_note)."""
        handled_idxs: set[str] = set()

        for field in fields:
            if self.stop_event.is_set():
                return handled_location_pref, picked_location, "Stopped by user."

            kind: str = field["kind"]
            label: str = field.get("label") or ""
            placeholder: str = field.get("placeholder") or ""
            name: str = field.get("name") or ""
            field_id: str = field.get("id") or ""
            field_wf_idx: str = str(field.get("idx") or "")
            required: bool = bool(field.get("required"))
            existing_val: str = (field.get("value") or "").strip()
            options_raw: list[dict[str, str]] = field.get("options") or []

            if field_wf_idx and field_wf_idx in handled_idxs:
                continue

            # Wellfound "Update your location preferences" prompt:
            # always choose "I can relocate to…" and pick the suggested location.
            if kind == "radio" and _is_location_action_field(name, label, options_raw):
                relocate_opt = _pick_relocate_option(options_raw)
                if relocate_opt is not None:
                    target_loc = modal.locator(f"[data-wf-idx='{relocate_opt['idx']}']").first
                    try:
                        self._click_input_or_label(target_loc)
                    except Exception as exc:  # noqa: BLE001
                        return handled_location_pref, picked_location, f"Could not fill field '{label}': {exc}"
                    handled_location_pref = True
                    qa_log.append(
                        {
                            "question": label or "Update your location preferences",
                            "answer": relocate_opt["text"],
                            "source": "guess",
                            "reasoning": "Selected 'I can relocate to' for job location preference prompt.",
                        }
                    )
                    job_page.wait_for_timeout(250)
                    chosen_loc, loc_wf_idx = self._select_suggested_location(job_page, modal)
                    if loc_wf_idx:
                        handled_idxs.add(loc_wf_idx)
                    if chosen_loc:
                        picked_location = True
                        qa_log.append(
                            {
                                "question": "I can relocate to (location)",
                                "answer": chosen_loc,
                                "source": "guess",
                                "reasoning": "Selected the suggested location for this job.",
                            }
                        )
                        logger.info(
                            "Wellfound selected relocate location '%s' for %s",
                            chosen_loc,
                            card.job_id,
                        )
                    continue

            # Never invoke Gemini on Wellfound's "I can relocate to" location dropdown input.
            if _is_location_dropdown_field(field, handled_location_pref=handled_location_pref):
                if field_wf_idx:
                    handled_idxs.add(field_wf_idx)
                if not picked_location:
                    chosen_loc, loc_wf_idx = self._select_suggested_location(
                        job_page,
                        modal,
                        preferred_input_idx=field_wf_idx,
                    )
                    if loc_wf_idx:
                        handled_idxs.add(loc_wf_idx)
                    if chosen_loc:
                        picked_location = True
                        qa_log.append(
                            {
                                "question": "I can relocate to (location)",
                                "answer": chosen_loc,
                                "source": "guess",
                                "reasoning": "Selected the suggested location for this job.",
                            }
                        )
                        logger.info(
                            "Wellfound selected relocate location '%s' for %s",
                            chosen_loc,
                            card.job_id,
                        )
                        continue
                    # Do not silently skip a labelled required field if it wasn't actually a relocate picker.
                    container_lower = str(field.get("containerText") or "").lower()
                    if not handled_location_pref and label and "please select a location" not in container_lower:
                        pass
                    else:
                        continue
                else:
                    continue

            # Leave optional hiring-manager note / pitch textareas blank.
            if kind == "textarea" and _is_hiring_note_field(label, placeholder, name, field_id):
                if not required and not field.get("invalid"):
                    if not retry_mode:
                        logger.info("Leaving optional Wellfound hiring note blank for %s", card.job_id)
                    continue
                if existing_val and not field.get("invalid"):
                    continue
                note_text = self.note_fn(job_meta, label or placeholder)
                loc = modal.locator(f"[data-wf-idx='{field['idx']}']").first
                try:
                    loc.fill(note_text, timeout=5_000)
                except Exception as exc:  # noqa: BLE001
                    return handled_location_pref, picked_location, f"Could not fill required hiring note: {exc}"
                qa_log.append(
                    {
                        "question": label or "Note to hiring manager (required)",
                        "answer": note_text,
                        "source": "resume",
                        "reasoning": "Tailored note generated for required Wellfound note field.",
                    }
                )
                continue

            # Preserve pre-filled non-empty text/number/textarea/select values
            if kind in {"text", "number", "textarea"} and existing_val and not field.get("invalid"):
                continue

            option_labels = [o["text"] for o in options_raw] if options_raw else None
            decision = self.answer_fn(
                label or placeholder or "Please answer this application question.",
                option_labels,
                kind,
                job_meta,
                qa_log,
            )

            try:
                if kind == "radio" and options_raw:
                    target = (
                        decision.selected_options[0] if decision.selected_options else decision.answer
                    ).strip().lower()
                    chosen_idx = options_raw[0]["idx"]
                    for opt in options_raw:
                        if opt["text"].strip().lower() == target:
                            chosen_idx = opt["idx"]
                            break
                    target_loc = modal.locator(f"[data-wf-idx='{chosen_idx}']").first
                    self._click_input_or_label(target_loc)

                elif kind == "checkbox" and options_raw:
                    targets = {
                        opt.strip().lower()
                        for opt in (decision.selected_options or [decision.answer])
                        if opt and opt.strip()
                    }
                    checked_any = False
                    for opt in options_raw:
                        if opt["text"].strip().lower() in targets:
                            cb_loc = modal.locator(f"[data-wf-idx='{opt['idx']}']").first
                            self._click_input_or_label(cb_loc)
                            checked_any = True
                    if not checked_any:
                        cb_loc = modal.locator(f"[data-wf-idx='{options_raw[0]['idx']}']").first
                        self._click_input_or_label(cb_loc)

                elif kind == "select":
                    sel_loc = modal.locator(f"[data-wf-idx='{field['idx']}']").first
                    target = decision.selected_options[0] if decision.selected_options else decision.answer
                    try:
                        sel_loc.select_option(label=target)
                    except Exception:  # noqa: BLE001
                        if options_raw:
                            sel_loc.select_option(label=options_raw[0]["text"])

                else:
                    inp_loc = modal.locator(f"[data-wf-idx='{field['idx']}']").first
                    inp_loc.fill(decision.answer, timeout=5_000)
            except Exception as exc:  # noqa: BLE001
                return handled_location_pref, picked_location, f"Could not fill field '{label}': {exc}"

            qa_log.append(
                {
                    "question": label or placeholder or kind,
                    "answer": decision.answer,
                    "source": decision.source,
                    "reasoning": decision.reasoning,
                }
            )

        return handled_location_pref, picked_location, None

    def _handle_apply_modal(
        self,
        job_page: Page,
        card: JobCard,
        job_meta: dict[str, Any],
    ) -> tuple[bool, list[dict[str, str]], str | None]:
        qa_log: list[dict[str, str]] = []

        confirmed, external, modal = self._wait_for_modal_or_confirmation(job_page)
        if external:
            return False, qa_log, "EXTERNAL_REDIRECT"
        if confirmed:
            return True, qa_log, None
        if modal is None:
            return False, qa_log, "Wellfound application modal did not open."

        ready_state, modal, fields, ready_detail = self._wait_for_modal_ready(job_page, modal)
        if ready_state == "STOPPED":
            return False, qa_log, "Stopped by user."
        if ready_state == "EXTERNAL":
            return False, qa_log, "EXTERNAL_REDIRECT"
        if ready_state == "LIMIT_REACHED":
            return False, qa_log, f"LIMIT_REACHED:{ready_detail}"
        if ready_state == "CONFIRMED":
            return True, qa_log, None
        if ready_state == "DISABLED":
            return False, qa_log, f"SKIPPED_UNAVAILABLE:{ready_detail}"

        self._emit(
            phase="answering",
            current_job={
                "job_id": card.job_id,
                "title": card.title,
                "company": card.company,
                "url": card.job_url,
                "platform": "wellfound",
            },
            message=f"[Wellfound] Filling application for {card.title} ({len(fields)} field(s))...",
        )

        handled_location_pref = False
        picked_location = False
        for attempt in range(2):
            handled_location_pref, picked_location, fill_err = self._fill_modal_fields(
                job_page,
                modal,
                fields,
                card,
                job_meta,
                qa_log,
                handled_location_pref=handled_location_pref,
                picked_location=picked_location,
                retry_mode=attempt > 0,
            )
            if fill_err:
                return False, qa_log, fill_err

            if not picked_location:
                try:
                    if modal.locator("text=Please select a location").count() > 0:
                        chosen_loc, _ = self._select_suggested_location(job_page, modal, timeout_ms=1_500)
                        if chosen_loc:
                            picked_location = True
                            qa_log.append(
                                {
                                    "question": "I can relocate to (location)",
                                    "answer": chosen_loc,
                                    "source": "guess",
                                    "reasoning": "Selected the suggested location for this job.",
                                }
                            )
                except Exception:  # noqa: BLE001
                    pass

            submit_state, submit_detail = self._click_modal_submit(job_page, modal)
            if submit_state == "LIMIT_REACHED":
                return False, qa_log, f"LIMIT_REACHED:{submit_detail}"
            if submit_state == "DISABLED":
                return False, qa_log, f"SKIPPED_UNAVAILABLE:{submit_detail}"
            if submit_state != "CLICKED":
                return False, qa_log, submit_detail or "Could not find submit button in Wellfound modal."

            # Wait briefly for explicit confirmation, modal close, or an error/redirect.
            # On Wellfound, clicking Send application often closes the modal or removes
            # the submit button without rendering a fixed confirmation banner.
            modal_closed_polls = 0
            submit_gone_polls = 0
            for _ in range(12):
                if self.stop_event.is_set():
                    return False, qa_log, "Stopped by user."
                if is_wellfound_external_url(job_page.url):
                    return False, qa_log, "EXTERNAL_REDIRECT"
                block = detect_access_block(job_page, platform_label="Wellfound")
                if block:
                    return False, qa_log, f"BLOCKED:{block}"
                limit_msg = self._detect_max_active_applications(job_page)
                if limit_msg:
                    return False, qa_log, f"LIMIT_REACHED:{limit_msg}"
                if self._is_confirmed(job_page):
                    return True, qa_log, None

                active_modal = self._find_modal(job_page)
                if active_modal is None:
                    submit_gone_polls = 0
                    alert_err = self._find_alert_error(job_page)
                    if alert_err:
                        return False, qa_log, f"Wellfound application error: {alert_err}."
                    modal_closed_polls += 1
                    if modal_closed_polls >= 2:
                        logger.info(
                            "Wellfound application modal closed without error for %s; treating as applied.",
                            card.job_id,
                        )
                        return True, qa_log, None
                else:
                    modal_closed_polls = 0
                    modal_err = self._find_error_phrase(active_modal)
                    if modal_err:
                        return False, qa_log, f"Wellfound application error: {modal_err}."
                    if (
                        self._find_modal_submit(active_modal) is None
                        and not self._has_visible_disabled_submit(active_modal)
                    ):
                        submit_gone_polls += 1
                        if submit_gone_polls >= 3:
                            logger.info(
                                "Wellfound modal submit button disappeared without error for %s; treating as applied.",
                                card.job_id,
                            )
                            return True, qa_log, None
                    else:
                        submit_gone_polls = 0

                job_page.wait_for_timeout(300)

            limit_msg = self._detect_max_active_applications(job_page)
            if limit_msg:
                return False, qa_log, f"LIMIT_REACHED:{limit_msg}"

            active_modal = self._find_modal(job_page)
            if active_modal is None:
                alert_err = self._find_alert_error(job_page)
                if alert_err:
                    return False, qa_log, f"Wellfound application error: {alert_err}."
                return True, qa_log, None
            modal_err = self._find_error_phrase(active_modal)
            if modal_err:
                return False, qa_log, f"Wellfound application error: {modal_err}."
            if (
                self._find_modal_submit(active_modal) is None
                and not self._has_visible_disabled_submit(active_modal)
            ):
                return True, qa_log, None

            # On first pass only, re-scan for any unfilled required or invalid fields and retry submit once.
            if attempt == 0:
                modal = active_modal
                try:
                    rescanned = self._scan_modal_fields(modal)
                except Exception:  # noqa: BLE001
                    rescanned = []
                unfilled_required = [
                    f
                    for f in rescanned
                    if (f.get("required") or f.get("invalid"))
                    and (
                        f.get("kind") in {"radio", "checkbox"}
                        or not (f.get("value") or "").strip()
                        or f.get("invalid")
                    )
                ]
                if unfilled_required:
                    logger.info(
                        "Wellfound retrying modal submit for %s with %d unfilled required field(s).",
                        card.job_id,
                        len(unfilled_required),
                    )
                    fields = unfilled_required
                    continue
            break

        return False, qa_log, "Wellfound modal submitted without confirmation."
