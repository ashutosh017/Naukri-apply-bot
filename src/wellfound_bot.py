"""Playwright Wellfound auto-apply engine and login manager."""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Any
from urllib.parse import urljoin

from playwright.sync_api import Locator, Page, TimeoutError as PlaywrightTimeoutError

from src.bot_common import (
    JobCard,
    RunStats,
    detect_access_block,
    first_text,
    is_element_actionable,
)
from src.form_filler import click_input_or_label, fill_field, scan_fields
from src.platform_bot import ApplyKind, ApplyResult, PlatformBot
from src.platforms.spec import PlatformSpec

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
    return SPEC.is_external_url(url)


def is_wellfound_login_url(url: str) -> bool:
    lower = (url or "").lower()
    return any(tok in lower for tok in ("/login", "/sign_in", "/signup", "/users/sign_in"))


def _is_wellfound_logged_in_url(url: str) -> bool:
    return (
        bool(url)
        and not is_wellfound_external_url(url)
        and not is_wellfound_login_url(url)
        and any(seg in url.lower() for seg in ("/jobs", "/home", "/profile", "/messages"))
    )


SPEC = PlatformSpec(
    id="wellfound",
    label="Wellfound",
    hosts=("wellfound.com",),
    login_url=WELLFOUND_LOGIN_URL,
    logged_in_check=_is_wellfound_logged_in_url,
    feed_url=WELLFOUND_JOBS_URL,
    pages_label="Max Batches",
    note="No URL needed. Uses your logged-in Wellfound jobs feed and its saved filters.",
    accent="#93c5fd",
    order=20,
)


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




class WellfoundApplyBot(PlatformBot):
    """Applies to native Wellfound jobs from the user's logged-in feed."""

    spec = SPEC
    post_click_wait_ms = 500
    jd_selectors = JD_SNIPPET_SELECTORS
    salary_selectors = (
        "[data-test*='salary']",
        "[data-test*='compensation']",
        "[class*='salary']",
        "[class*='compensation']",
    )
    location_selectors = ("[data-test*='location']", "[class*='location']")

    def open_listing(self, page: Page, stats: RunStats) -> bool:
        return self._open_feed(page, stats) and self.check_page(page, stats)

    def extract_cards(self, page: Page) -> list[JobCard]:
        return self.extract_cards_from_current_feed(page)

    def load_more(self, page: Page, cards: list[JobCard]) -> bool:
        return self._load_more_jobs(page, {card.job_id for card in cards})

    def inspect_apply(self, page: Page) -> tuple[ApplyKind, Locator | None]:
        return self._inspect_apply_button(page)

    def complete_application(
        self, page: Page, card: JobCard, job_meta: dict[str, Any]
    ) -> ApplyResult:
        return ApplyResult.from_note(*self._handle_apply_modal(page, card, job_meta))

    def is_login_page(self, page: Page) -> bool:
        return is_wellfound_login_redirect(page)

    def detect_limit(self, page: Page) -> str:
        return self._detect_max_active_applications(page)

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
                link_text = link.inner_text(timeout=1_000).strip()
                if not link_text:
                    continue
                # The whole card is one link, so later lines are location, salary, and badges.
                title = link_text.splitlines()[0].strip()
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
                fields = scan_fields(active_modal)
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
                        click_input_or_label(target_loc)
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
                fill_field(modal, field, decision)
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
            return False, qa_log, "NOT_OPENED:Wellfound application modal did not open."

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

        self.emit(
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
                    rescanned = scan_fields(modal)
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
