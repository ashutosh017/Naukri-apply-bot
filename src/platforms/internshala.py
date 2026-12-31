"""Internshala bot. Applies in the popup that opens from a card on the search results page."""

from __future__ import annotations

from typing import Any
from urllib.parse import urljoin

from playwright.sync_api import Locator, Page

from src.bot_common import JobCard, RunStats, first_text
from src.platform_bot import ApplyKind, ApplyResult, PlatformBot, first_visible
from src.platforms.spec import PlatformSpec

BASE_URL = "https://internshala.com"

SPEC = PlatformSpec(
    id="internshala",
    label="Internshala",
    hosts=("internshala.com",),
    login_url=f"{BASE_URL}/",  # Sign-in is a popup on the home page.
    logged_in_check=lambda url: "/student/" in (url or "") and "/registration" not in (url or ""),
    url_placeholder=f"{BASE_URL}/internships/...",
    pages_label="Max Batches",
    note="Sends the resume saved in your Internshala profile.",
    accent="#67e8f9",
    order=40,
)

# Only cards that can be applied to on Internshala itself carry the `easy_apply` class.
CARD = "#internship_list_container .individual_internship.easy_apply[internshipid]"
TITLE = ".job-title-href"
COMPANY = ".company-name"
POPUP = "#easy_apply_modal"
SUBMIT = "#submit"
CONFIRMED = (
    ".application_submitted:has-text('Application submitted'), "
    ".success_toast:has-text('Application submitted')"
)
FORM_ERROR = "#error_modal, #employer_blocked_error_modal, .error_toast"
SIGNED_OUT = "button.login-cta, #modal_password"

# Questions sit above the answer box without being linked to it as a label.
_LABEL_QUESTIONS_JS = """(form) => {
  for (const block of form.querySelectorAll('.additional_question')) {
    const question = block.querySelector('.assessment_question');
    if (!question) continue;
    const text = question.textContent.replace(/\\s+/g, ' ').trim();
    const inputs = block.querySelectorAll('textarea, select, input:not([type=radio]):not([type=checkbox])');
    for (const input of inputs) input.dataset.botQuestion = text;
  }
}"""


class Bot(PlatformBot):
    spec = SPEC
    not_found_status = "FAILED"
    ready_timeout_ms = 30_000  # Later cards only load after scrolling down to them.

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._found_at: dict[str, str] = {}  # job id -> results page it was seen on
        self._click_title: set[str] = set()

    def open_listing(self, page: Page, stats: RunStats) -> bool:
        return self.open_listing_page(page, stats)

    def extract_cards(self, page: Page) -> list[JobCard]:
        cards: list[JobCard] = []
        for item in page.locator(CARD).filter(visible=True).all():
            link = item.locator(TITLE).first
            if not link.count():
                continue
            job_id = item.get_attribute("internshipid") or ""
            self._found_at.setdefault(job_id, page.url)
            cards.append(
                JobCard(
                    job_id=job_id,
                    title=link.inner_text().strip(),
                    company=first_text(item, (COMPANY,), default="Unknown company"),
                    experience="",
                    salary=first_text(item, (".stipend",)),
                    location=first_text(item, (".locations",)),
                    job_url=urljoin(BASE_URL, link.get_attribute("href") or ""),
                )
            )
        return cards

    def load_more(self, page: Page, cards: list[JobCard]) -> bool:
        _scroll_down(page)
        return self.wait_for_new_cards(page, cards)

    def job_page_url(self, card: JobCard) -> str:
        return self._found_at.get(card.job_id, self.search_url)

    def inspect_apply(self, page: Page) -> tuple[ApplyKind, Locator | None]:
        assert self.current_job is not None
        job_id = self.current_job.job_id
        card = first_visible(page, f"{CARD}[internshipid='{job_id}']")
        if card is None:
            _scroll_down(page)
            return "MISSING", None
        # Clicking the card opens the popup. The title is also a link, so it is the second choice.
        return "INTERNAL", card.locator(TITLE if job_id in self._click_title else COMPANY).first

    def complete_application(
        self, page: Page, card: JobCard, job_meta: dict[str, Any]
    ) -> ApplyResult:
        popup = f"{POPUP}[data-internship_id='{card.job_id}']"
        self.poll(page, lambda: first_visible(page, f"{popup} {SUBMIT}"), 8_000)
        job_meta["jd_excerpt"] = first_text(page, (f"{popup} .job_summary",))[:2000]
        result = self.complete_form(
            page,
            card,
            job_meta,
            form=f"{popup} #form-container",
            advance=SUBMIT,
            confirmed=CONFIRMED,
            error=FORM_ERROR,
            open_timeout_ms=1_000,
        )
        if result.status == "NOT_OPENED":
            self._click_title.add(card.job_id)
        return result

    def prepare_form(self, form: Locator) -> None:
        form.evaluate(_LABEL_QUESTIONS_JS)

    def is_login_page(self, page: Page) -> bool:
        return "/login" in page.url or first_visible(page, SIGNED_OUT) is not None


def _scroll_down(page: Page) -> None:
    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
