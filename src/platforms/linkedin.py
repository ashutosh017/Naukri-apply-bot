"""LinkedIn Easy Apply bot, for the job results page at /jobs/search-results/."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from playwright.sync_api import Locator, Page

from src.bot_common import JobCard, RunStats
from src.platform_bot import ApplyKind, ApplyResult, PlatformBot, first_visible
from src.platforms.spec import PlatformSpec

BASE_URL = "https://www.linkedin.com"

SPEC = PlatformSpec(
    id="linkedin",
    label="LinkedIn",
    hosts=("linkedin.com",),
    login_url=f"{BASE_URL}/login",
    logged_in_check=lambda url: "/feed" in (url or ""),
    url_placeholder=f"{BASE_URL}/jobs/search-results/?keywords=...",
    note="Turn on LinkedIn's Easy Apply filter before copying the link. Other jobs are skipped.",
    accent="#7dd3fc",
    order=30,
)

# Class names on LinkedIn are generated and change often, so none are used here.
CARD_KEY = "job-card-component-ref-"
NEXT_PAGE = "[data-testid='pagination-controls-next-button-visible']"
EASY_APPLY = "button[aria-label^='Easy Apply']"
EXTERNAL = "a[aria-label='Apply on company website']"
SUBMITTED = ":text-is('Application submitted'), :text('Your application was sent')"
CLOSED = ":text('No longer accepting applications')"
FORM = "dialog[data-testid='dialog'], [role='dialog']"
ADVANCE = ", ".join(
    f"button:text-is('{text}'), button:has(:text-is('{text}'))"
    for text in ("Next", "Review", "Submit application", "Continue applying")
)
FOLLOW_COMPANY = "input[type='checkbox'][aria-label^='Follow ']"
LOGIN_PATHS = ("/login", "/uas/login", "/authwall", "/signup", "/checkpoint")

_LIMIT_RE = re.compile(
    r"[^.\n]*(?:reached|exceeded)[^.\n]{0,40}easy apply[^.\n]{0,40}limit[^.\n]*"
    r"|[^.\n]*we limit daily submissions[^.\n]*",
    re.IGNORECASE,
)

_READ_CARDS_JS = """(prefix) => {
  const text = (el) => (el ? el.textContent : '').replace(/\\s+/g, ' ').trim();
  return Array.from(document.querySelectorAll(`[role="button"][componentkey^="${prefix}"]`), (card) => {
    const lines = Array.from(card.querySelectorAll('p'));
    const dismiss = card.querySelector('button[aria-label^="Dismiss "]');
    // The title is in the page twice, once for screen readers.
    const label = dismiss ? dismiss.getAttribute('aria-label') : '';
    const title = label.replace(/^Dismiss /, '').replace(/ job$/, '')
      || text(lines[0] && (lines[0].querySelector('[aria-hidden]') || lines[0]));
    const pay = lines.slice(3).map(text).find((line) => /\\/(hr|hour|month|mo|yr|year)\\b/i.test(line));
    return {
      id: card.getAttribute('componentkey').slice(prefix.length),
      title, company: text(lines[1]), location: text(lines[2]), salary: pay || '',
    };
  });
}"""


class Bot(PlatformBot):
    spec = SPEC
    not_found_status = "FAILED"
    jd_selectors = ("[data-testid='expandable-text-box']", "main")

    def open_listing(self, page: Page, stats: RunStats) -> bool:
        return self.open_listing_page(page, stats)

    def extract_cards(self, page: Page) -> list[JobCard]:
        return [
            JobCard(
                job_id=card["id"],
                title=card["title"],
                company=card["company"] or "Unknown company",
                experience="",
                salary=card["salary"],
                location=card["location"],
                job_url=f"{BASE_URL}/jobs/view/{card['id']}/",
            )
            for card in page.evaluate(_READ_CARDS_JS, CARD_KEY)
            if card["id"].isdigit() and card["title"]
        ]

    def load_more(self, page: Page, cards: list[JobCard]) -> bool:
        button = first_visible(page, NEXT_PAGE)
        if button is None:
            return False
        button.click()
        return self.wait_for_new_cards(page, cards)

    def job_page_url(self, card: JobCard) -> str:
        """The search page with this job selected, which is the layout the selectors are from."""
        parts = urlsplit(self.search_url)
        query = [(k, v) for k, v in parse_qsl(parts.query) if k != "currentJobId"]
        return urlunsplit(parts._replace(query=urlencode([*query, ("currentJobId", card.job_id)])))

    def inspect_apply(self, page: Page) -> tuple[ApplyKind, Locator | None]:
        # The page can show another job first. Never act until this job's own title is there.
        assert self.current_job is not None
        if not first_visible(page, f"a[href*='/jobs/view/{self.current_job.job_id}/']"):
            return "MISSING", None
        if first_visible(page, SUBMITTED):
            return "ALREADY_APPLIED", None
        if first_visible(page, EXTERNAL):
            return "EXTERNAL", None
        button = first_visible(page, EASY_APPLY)
        if button:
            return "INTERNAL", button
        return ("UNAVAILABLE", None) if first_visible(page, CLOSED) else ("MISSING", None)

    def complete_application(
        self, page: Page, card: JobCard, job_meta: dict[str, Any]
    ) -> ApplyResult:
        return self.complete_form(
            page, card, job_meta, form=FORM, advance=ADVANCE, confirmed=SUBMITTED
        )

    def prepare_form(self, form: Locator) -> None:
        # Ticked by default on the last step; applying should not also follow every company.
        form.locator(FOLLOW_COMPANY).evaluate_all(
            """(boxes) => boxes.forEach((box) => {
              if (box.checked) box.click();
              box.setAttribute('data-bot-ignore', '');
            })"""
        )
        # Resume choices are not a question. If none is selected, use the newest, which is first.
        form.evaluate(
            """(form) => {
              const files = Array.from(form.querySelectorAll('input[type=radio]')).filter(
                (radio) => /\\.(pdf|docx?)$/i.test(radio.getAttribute('aria-label') || ''));
              if (files.length && !files.some((radio) => radio.checked)) files[0].click();
            }"""
        )

    def is_login_page(self, page: Page) -> bool:
        if urlsplit(page.url).path.startswith(LOGIN_PATHS):
            return True
        return first_visible(page, "input[type='password']") is not None

    def detect_limit(self, page: Page) -> str:
        try:
            match = _LIMIT_RE.search(page.locator("body").inner_text(timeout=2_000))
        except Exception:  # noqa: BLE001
            return ""
        return match.group(0).strip() if match else ""
