"""ExampleJobs apply bot.

Copy to `src/platforms/<id>.py` and replace every selector with one from the captured pages.
`tests/test_platform_contract.py` runs this template as it is, so keep it working.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urljoin

from playwright.sync_api import Locator, Page

from src.bot_common import JobCard, RunStats, first_text
from src.platform_bot import ApplyKind, ApplyResult, PlatformBot, first_visible
from src.platforms.spec import PlatformSpec

BASE_URL = "https://www.examplejobs.com"

SPEC = PlatformSpec(
    id="examplejobs",  # Never change it later: history, sessions and settings are stored under it.
    label="ExampleJobs",
    hosts=("examplejobs.com",),  # Every other host counts as an external company site.
    login_url=f"{BASE_URL}/login",
    logged_in_check=lambda url: "/dashboard" in (url or ""),
    url_placeholder=f"{BASE_URL}/search?q=python",
    # feed_url=f"{BASE_URL}/feed",  # Set this instead if no search link is needed.
    accent="#c4b5fd",
    order=100,
)

# Prefer ids, data-* attributes, roles and visible text. Avoid generated class names.
CARD = "[data-job-id]"
CARD_LINK = "a.job-title"
NEXT_PAGE = "a[rel='next'], button:text-is('Load more')"
APPLIED = "[data-status='applied']"
CLOSED = "[data-status='closed']"
EXTERNAL = "a:has-text('Apply on company site')"
APPLY = "button:text-is('Apply')"
FORM = "[role='dialog']"
ADVANCE = "button:text-is('Next'), button:text-is('Submit')"
CONFIRMED = "[data-status='applied']"
FORM_ERROR = "[role='alert']"
LOGIN_FORM = "form#login"

_JOB_ID_RE = re.compile(r"/jobs/(\d+)")


class Bot(PlatformBot):
    spec = SPEC
    not_found_status = "FAILED"  # Retry these jobs until the selectors are proven on the live site.
    jd_selectors = (".job-description", "main")

    def open_listing(self, page: Page, stats: RunStats) -> bool:
        return self.open_listing_page(page, stats)

    def extract_cards(self, page: Page) -> list[JobCard]:
        cards: list[JobCard] = []
        for item in page.locator(CARD).all():
            link = item.locator(CARD_LINK).first
            if not link.count():
                continue  # Placeholder card that has not loaded yet.
            href = link.get_attribute("href") or ""
            match = _JOB_ID_RE.search(href)
            if not match:
                continue
            cards.append(
                JobCard(
                    job_id=match.group(1),
                    title=link.inner_text().strip().splitlines()[0],
                    company=first_text(item, (".company",), default="Unknown company"),
                    experience="",
                    salary=first_text(item, (".salary",)),
                    location=first_text(item, (".location",)),
                    job_url=urljoin(BASE_URL, href),
                )
            )
        return cards

    def load_more(self, page: Page, cards: list[JobCard]) -> bool:
        button = first_visible(page, NEXT_PAGE)
        if button is None:
            return False
        button.click()
        return self.wait_for_new_cards(page, cards)

    def inspect_apply(self, page: Page) -> tuple[ApplyKind, Locator | None]:
        # Most specific first. MISSING means "still loading", so only return CLOSED on real text.
        if first_visible(page, APPLIED):
            return "ALREADY_APPLIED", None
        if first_visible(page, CLOSED):
            return "UNAVAILABLE", None
        if first_visible(page, EXTERNAL):
            return "EXTERNAL", None
        button = first_visible(page, APPLY)
        return ("INTERNAL", button) if button else ("MISSING", None)

    def complete_application(
        self, page: Page, card: JobCard, job_meta: dict[str, Any]
    ) -> ApplyResult:
        return self.complete_form(
            page,
            card,
            job_meta,
            form=FORM,
            advance=ADVANCE,
            confirmed=CONFIRMED,
            error=FORM_ERROR,
        )

    def is_login_page(self, page: Page) -> bool:
        return "/login" in page.url or first_visible(page, LOGIN_FORM) is not None
