"""Playwright Naukri.com auto-apply engine, anti-block pacing, and login manager."""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import urljoin

from playwright.sync_api import Locator, Page, TimeoutError as PlaywrightTimeoutError

from src.bot_common import (
    MIN_SAFE_DELAY_FLOOR,  # noqa: F401  (re-exported)
    JobCard,
    RunStats,
    SafetyPacing,  # noqa: F401  (re-exported)
    detect_access_block,
    first_text as _first_text,
    is_element_actionable,
)
from src.gemini_ai import ScreeningDecision
from src.platform_bot import ApplyKind, ApplyResult, PlatformBot
from src.platforms.spec import PlatformSpec

logger = logging.getLogger(__name__)

NAUKRI_BASE_URL = "https://www.naukri.com"
NAUKRI_HOMEPAGE_URL = "https://www.naukri.com/mnjuser/homepage"
NAUKRI_LOGIN_URL = "https://www.naukri.com/nlogin/login"

SPEC = PlatformSpec(
    id="naukri",
    label="Naukri",
    hosts=("naukri.com",),
    login_url=NAUKRI_LOGIN_URL,
    logged_in_check=lambda url: "mnjuser" in (url or "").lower(),
    url_placeholder="https://www.naukri.com/full-stack-developer-jobs?k=...",
    accent="#86efac",
    order=10,
    auth_filename="auth.json",
    headless_env_fallback="HEADLESS",
)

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

_JOB_ID_FROM_URL_RE = re.compile(r"-(\d{6,})(?:\?|$|/)")


def normalize_naukri_url(raw_url: str) -> str:
    """Validate and normalize a Naukri search/listing URL."""
    return SPEC.resolve_listing_url(raw_url)


def extract_job_id_from_url(job_url: str) -> str:
    match = _JOB_ID_FROM_URL_RE.search(job_url)
    if match:
        return match.group(1)
    return re.sub(r"[^a-zA-Z0-9]", "", job_url)[-16:] or "job"


def is_external_url(url: str) -> bool:
    return SPEC.is_external_url(url)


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


class NaukriApplyBot(PlatformBot):
    """Applies to all eligible internal Naukri jobs from a search URL."""

    spec = SPEC
    load_timeout_ms = 0  # The readiness poll is enough here; `load` waits on slow trackers.
    post_click_wait_ms = 1_500
    jd_selectors = JD_SNIPPET_SELECTORS

    def open_listing(self, page: Page, stats: RunStats) -> bool:
        if not self.validate_session(page, stats):
            return False
        self.emit(phase="loading_search", message="Opening search URL...")
        return self._open_search_url(page, stats)

    def extract_cards(self, page: Page) -> list[JobCard]:
        return self.extract_cards_from_current_page(page)

    def load_more(self, page: Page, cards: list[JobCard]) -> bool:
        before = self._listing_fingerprint(page)
        if not self._advance_to_next_page(page):
            return False
        # The SPA can keep showing the old page for a while after Next is clicked.
        for _ in range(25):
            if self.stop_event.is_set() or self._listing_fingerprint(page) != before:
                break
            page.wait_for_timeout(400)
        return True

    def inspect_apply(self, page: Page) -> tuple[ApplyKind, Locator | None]:
        return self._inspect_apply_button(page)

    def complete_application(
        self, page: Page, card: JobCard, job_meta: dict[str, Any]
    ) -> ApplyResult:
        return ApplyResult.from_note(*self._handle_apply_drawer(page, card, job_meta))

    def is_login_page(self, page: Page) -> bool:
        return is_login_redirect(page)

    def before_job(self, listing_page: Page, card: JobCard) -> None:
        self._scroll_to_job_card(listing_page, card)

    def _listing_fingerprint(self, page: Page) -> Any:
        try:
            return page.evaluate(
                """(selector) => Array.from(document.querySelectorAll(selector))
                    .map((el) => el.getAttribute('data-job-id') || el.querySelector('a')?.href || '')
                    .join('|')""",
                CARD_CONTAINER_SELECTOR,
            )
        except Exception:  # noqa: BLE001
            return None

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
        return is_element_actionable(loc)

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
                    field_loc.press_sequentially(decision.answer, delay=0)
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
                field_loc.press_sequentially(" ", delay=0)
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
                    if turn == 0:
                        return False, qa_log, "NOT_OPENED:Apply was clicked but nothing opened."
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

            self.emit(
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
