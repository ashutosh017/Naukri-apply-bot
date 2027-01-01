"""Base class for platform apply bots.

`PlatformBot` owns everything that must behave the same on every site: the browser session,
the listing loop, waiting for pages to be ready, pacing, daily caps, block/limit/session
handling, external-site skips, and recording results. A platform implements only the hooks
marked "Platform hook" below.

Pacing and readiness are separate on purpose. Pacing is the optional gap between jobs and may
be 0s. Readiness waits always run, whatever the pacing.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, ClassVar, Literal, TypeVar

from playwright.sync_api import BrowserContext, Locator, Page, sync_playwright

from src import ai_router, gemini_ai
from src.bot_common import (
    DEFAULT_USER_AGENT,
    DEFAULT_VIEWPORT,
    AnswerFn,
    JobCard,
    NoteFn,
    RunStats,
    SafetyPacing,
    StatusCallback,
    detect_access_block,
    first_text,
    human_delay,
    interruptible_sleep,
    is_element_actionable,
)
from src.form_filler import (
    answer_fields,
    label_fields,
    mark_errors,
    new_messages,
    scan_fields,
)
from src.gemini_ai import ParsedResume
from src.platforms.spec import PlatformSpec
from src.store import DEFAULT_LOCAL_LLM_MODEL, DEFAULT_LOCAL_LLM_URL, JobStore

logger = logging.getLogger(__name__)
_T = TypeVar("_T")

STOPPED_BY_USER = "Stopped by user."

# MISSING means "not rendered yet, keep waiting". UNAVAILABLE means "the page says it is closed".
ApplyKind = Literal["INTERNAL", "EXTERNAL", "ALREADY_APPLIED", "UNAVAILABLE", "MISSING"]

ResultStatus = Literal[
    "APPLIED",
    "ALREADY_APPLIED",
    "SKIPPED_EXTERNAL",
    "SKIPPED_UNAVAILABLE",
    "FAILED",
    # The statuses below are never recorded against the job, so it is retried on the next run.
    "NOT_OPENED",
    "STOPPED",
    "BLOCKED",
    "LIMIT_REACHED",
]

_STAT_FIELD_BY_STATUS = {
    "APPLIED": "applied",
    "ALREADY_APPLIED": "already_applied",
    "SKIPPED_EXTERNAL": "skipped_external",
    "SKIPPED_UNAVAILABLE": "skipped_unavailable",
    "FAILED": "failed",
}


@dataclass(slots=True)
class ApplyResult:
    """Outcome of completing one application after the Apply button was clicked."""

    status: ResultStatus
    detail: str = ""
    qa: list[dict[str, str]] = field(default_factory=list)

    @classmethod
    def from_note(cls, ok: bool, qa: list[dict[str, str]], note: str | None) -> ApplyResult:
        """Convert an `(ok, qa, note)` form-handler result, where note may carry a status prefix."""
        if ok:
            return cls("APPLIED", qa=qa)
        text = (note or "").strip()
        if text == STOPPED_BY_USER:
            return cls("STOPPED", qa=qa)
        if text == "EXTERNAL_REDIRECT":
            return cls("SKIPPED_EXTERNAL", "Redirected to external website during apply flow.", qa)
        for prefix in ("BLOCKED", "LIMIT_REACHED", "SKIPPED_UNAVAILABLE", "NOT_OPENED"):
            if text.startswith(f"{prefix}:"):
                return cls(prefix, text[len(prefix) + 1 :].strip(), qa)  # type: ignore[arg-type]
        return cls("FAILED", text or "Application confirmation not detected.", qa)


class PlatformBot(ABC):
    """Template for a platform bot. See the module docstring for what belongs in a subclass."""

    spec: ClassVar[PlatformSpec]

    # Longest wait for an Apply / Applied / External control to render on a job page.
    ready_timeout_ms: ClassVar[int] = 15_000
    poll_ms: ClassVar[int] = 350
    # Extra wait for the browser `load` event before polling. 0 skips it.
    load_timeout_ms: ClassVar[int] = 12_000
    # Time for popups, redirects, or a form to start appearing after clicking Apply.
    post_click_wait_ms: ClassVar[int] = 1_000

    # Result when no Apply control ever appears. "FAILED" is tried again on the next run;
    # "SKIPPED_UNAVAILABLE" is not, so use it only where the selectors are proven.
    not_found_status: ClassVar[ResultStatus] = "SKIPPED_UNAVAILABLE"

    jd_selectors: ClassVar[tuple[str, ...]] = ("main",)
    salary_selectors: ClassVar[tuple[str, ...]] = ()
    location_selectors: ClassVar[tuple[str, ...]] = ()

    def __init__(
        self,
        *,
        resume: ParsedResume | dict[str, Any],
        store: JobStore,
        auth_file: Path,
        search_url: str = "",
        api_key: str = "",
        gemini_model: str = "",
        ai_providers: dict[str, str] | None = None,
        local_llm_url: str = "",
        local_llm_model: str = "",
        pacing: SafetyPacing | None = None,
        answer_fn: AnswerFn | None = None,
        note_fn: NoteFn | None = None,
        saved_answers: list[dict[str, str]] | None = None,
        stop_event: threading.Event | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        status_callback: StatusCallback | None = None,
    ) -> None:
        self.search_url = self.spec.resolve_listing_url(search_url)
        self.resume = resume if isinstance(resume, dict) else resume.model_dump()
        self.store = store
        self.auth_file = Path(auth_file)
        self.pacing = (pacing or SafetyPacing()).normalized()
        self.stop_event = stop_event or threading.Event()
        self.sleep_fn = sleep_fn
        self.status_callback = status_callback
        self._run_ended = False
        self.current_job: JobCard | None = None

        model = gemini_model.strip() or None
        key = api_key or None
        # Direct callers that omit ai_providers (e.g. legacy tests passing only api_key) keep Gemini.
        providers = ai_providers or {"qa": "gemini", "note": "gemini"}
        qa_provider = providers.get("qa", "gemini")
        note_provider = providers.get("note", "gemini")
        resolved_local_url = local_llm_url or DEFAULT_LOCAL_LLM_URL
        resolved_local_model = local_llm_model or DEFAULT_LOCAL_LLM_MODEL
        self.answer_fn: AnswerFn = answer_fn or (
            lambda q, opts, ftype, meta, hist: ai_router.answer_screening_question(
                provider=qa_provider,
                question=q,
                options=opts,
                field_type=ftype,
                platform=self.spec.id,
                resume=self.resume,
                job_meta=meta,
                qa_history=hist,
                saved_answers=saved_answers,
                api_key=key,
                gemini_model=model,
                local_url=resolved_local_url,
                local_model=resolved_local_model,
            )
        )
        self.note_fn: NoteFn = note_fn or (
            lambda meta, label: ai_router.generate_hiring_note(
                provider=note_provider,
                resume=self.resume,
                job_meta=meta,
                prompt_label=label,
                platform=self.spec.id,
                api_key=key,
                gemini_model=model,
                local_url=resolved_local_url,
                local_model=resolved_local_model,
            )
        )

    # ------------------------------------------------------------------ Platform hooks

    @abstractmethod
    def open_listing(self, page: Page, stats: RunStats) -> bool:
        """Platform hook. Open `self.search_url` and wait for job cards.

        Return False to end the run, after setting `stats.stopped_reason` (and
        `session_valid` / `blocked` where relevant). `check_page` does that for the common cases.
        """

    @abstractmethod
    def extract_cards(self, page: Page) -> list[JobCard]:
        """Platform hook. Return the job cards currently on the listing page.

        `job_id` must be stable between runs: it is what prevents applying twice.
        """

    @abstractmethod
    def load_more(self, page: Page, cards: list[JobCard]) -> bool:
        """Platform hook. Go to the next page or scroll batch. Return False at the end.

        Must wait until the new cards have rendered before returning True.
        """

    @abstractmethod
    def inspect_apply(self, page: Page) -> tuple[ApplyKind, Locator | None]:
        """Platform hook. Classify the job page right now, without waiting.

        Return MISSING while nothing has rendered; the base class polls until it changes.
        """

    @abstractmethod
    def complete_application(
        self, page: Page, card: JobCard, job_meta: dict[str, Any]
    ) -> ApplyResult:
        """Platform hook. Fill and submit the form that opened after clicking Apply.

        Return APPLIED only when the site confirms it. Return NOT_OPENED if no form appeared,
        and the base class will click Apply once more.
        """

    @abstractmethod
    def is_login_page(self, page: Page) -> bool:
        """Platform hook. True when the site is asking the user to sign in."""

    def detect_limit(self, page: Page) -> str:
        """Optional platform hook. Return the site's own "application limit reached" message."""
        return ""

    def before_job(self, listing_page: Page, card: JobCard) -> None:
        """Optional platform hook. Runs on the listing page before each job is opened."""

    def job_page_url(self, card: JobCard) -> str:
        """Optional platform hook. The page to apply from, when it is not `card.job_url`."""
        return card.job_url

    def prepare_form(self, form: Locator) -> None:
        """Optional platform hook. Runs before `complete_form` reads the fields of each step.

        Where the page does not link a question to its input, set `data-bot-question` on the input.
        Set `data-bot-ignore` on inputs that should be left alone.
        """

    # ------------------------------------------------------------------ Helpers for subclasses

    def emit(self, **fields: Any) -> None:
        if self.status_callback is None:
            return
        try:
            self.status_callback({"platform": self.spec.id, **fields})
        except Exception:  # noqa: BLE001
            logger.debug("Status callback failed", exc_info=True)

    def emit_job(self, phase: str, card: JobCard, message: str) -> None:
        self.emit(
            phase=phase,
            current_job={
                "job_id": card.job_id,
                "title": card.title,
                "company": card.company,
                "url": card.job_url,
                "platform": self.spec.id,
            },
            message=message,
        )

    def check_page(self, page: Page, stats: RunStats, *, check_login: bool = True) -> bool:
        """Return False, with stats filled in, when the run on this platform must end now."""
        label = self.spec.label
        if check_login and self.is_login_page(page):
            stats.session_valid = False
            stats.stopped_reason = (
                f"{label} session expired. Click 'Sign in to {label}' to log in again."
            )
            logger.error(stats.stopped_reason)
            return False

        block = detect_access_block(page, platform_label=label)
        if block:
            stats.blocked = True
            stats.stopped_reason = block
            logger.error(block)
            return False

        limit = self.detect_limit(page)
        if limit:
            self._stop_for_limit(stats, limit)
            return False
        return True

    def poll(self, page: Page, check: Callable[[], _T | None], timeout_ms: int) -> _T | None:
        """Call `check` until it returns something truthy. Returns None on timeout or user stop."""
        elapsed = 0
        while not self.stop_event.is_set():
            result = check()
            if result:
                return result
            if elapsed >= timeout_ms:
                return None
            page.wait_for_timeout(self.poll_ms)
            elapsed += self.poll_ms
        return None

    def open_listing_page(self, page: Page, stats: RunStats, *, timeout_ms: int = 20_000) -> bool:
        """Standard `open_listing`: load `self.search_url` and wait until job cards can be read."""
        try:
            page.goto(self.search_url, wait_until="domcontentloaded", timeout=35_000)
        except Exception as exc:  # noqa: BLE001
            stats.stopped_reason = f"Could not open {self.spec.label} jobs: {exc}"
            return False
        # Ends early if the run has to stop. An empty listing is reported by the base class.
        self.poll(
            page, lambda: not self.check_page(page, stats) or self.extract_cards(page), timeout_ms
        )
        if not self.check_page(page, stats):
            return False
        self._wait_for_all_cards(page)
        return True

    def wait_for_new_cards(self, page: Page, cards: list[JobCard], *, timeout_ms: int = 12_000) -> bool:
        """Standard end of `load_more`: wait until the listing shows jobs that are not in `cards`."""
        known = {card.job_id for card in cards}
        found = self.poll(
            page,
            lambda: any(card.job_id not in known for card in self.extract_cards(page)),
            timeout_ms,
        )
        if found:
            self._wait_for_all_cards(page)
        return bool(found)

    def _wait_for_all_cards(self, page: Page) -> None:
        """Lists render in pieces, so wait until the number of cards stops changing."""
        counts: list[int] = []

        def settled() -> bool:
            counts.append(len(self.extract_cards(page)))
            return len(counts) >= 3 and len(set(counts[-3:])) == 1

        self.poll(page, settled, 8_000)

    def complete_form(
        self,
        page: Page,
        card: JobCard,
        job_meta: dict[str, Any],
        *,
        form: str,
        advance: str,
        confirmed: str,
        error: str = "",
        open_timeout_ms: int = 8_000,
        step_timeout_ms: int = 12_000,
        max_steps: int = 12,
    ) -> ApplyResult:
        """Standard `complete_application` for forms with one or more steps.

        Takes selectors: `form` is the form container, `advance` its Next / Review / Submit button,
        `confirmed` something only shown after a successful application, and `error` a message
        meaning the site rejected it. Fields and buttons may render late.
        """
        qa: list[dict[str, str]] = []
        previous = ""
        before_fill = ""
        previous_fields: list[str] = []
        messages: list[str] = []

        def failed(reason: str) -> ApplyResult:
            self._save_failed_form(page, card)
            said = f" The form said: {'; '.join(messages)[:300]}" if messages else ""
            return ApplyResult("FAILED", f"{reason}{said}", qa)

        def form_text() -> str | None:
            container = first_visible(page, form)
            # No Next or Submit button yet means the step is still loading.
            if container is None or first_visible(container, advance) is None:
                return None
            return f"{page.url}\n{container.inner_text(timeout=2_000)}"

        def current_state() -> ApplyResult | str | None:
            interruption = self.interruption(page)
            if interruption:
                return interruption
            if first_visible(page, confirmed):
                return ApplyResult("APPLIED")
            if previous and error:
                message = first_visible(page, error)
                if message:
                    return ApplyResult("FAILED", message.inner_text(timeout=2_000).strip())
            snapshot = form_text()
            return snapshot if snapshot != previous else None

        for step in range(max_steps):
            state = self.poll(page, current_state, step_timeout_ms if step else open_timeout_ms)
            if isinstance(state, ApplyResult):
                state.qa = qa
                return state
            if self.stop_event.is_set():
                return ApplyResult("STOPPED", qa=qa)
            if state is None:
                if step == 0:
                    return ApplyResult("NOT_OPENED", "Application form did not open.")
                # A message shown while typing is already there before the click, so the click
                # changes nothing. Correct those answers; the same message twice ends the attempt.
                state = form_text()
                if state is None or not new_messages(before_fill, state):
                    return failed(f"No confirmation or next step after step {step}.")

            self.emit_job("answering", card, f"Filling step {step + 1} for {card.title}...")
            container = first_visible(page, form)
            if container is None:
                continue
            # The same fields again means the form refused to continue, usually with a message.
            field_ids = label_fields(container)
            messages = []
            if field_ids and field_ids == previous_fields:
                messages = new_messages(before_fill, state)
                logger.info("%s asked for changes: %s", self.spec.label, messages)
                mark_errors(container, messages)
                label_fields(container)
            previous_fields = field_ids
            before_fill = state
            self.prepare_form(container)
            problem = answer_fields(
                container,
                scan_fields(container),
                self.answer_fn,
                job_meta,
                qa,
                stop_event=self.stop_event,
            )
            if problem:
                if not self.stop_event.is_set():
                    self._save_failed_form(page, card)
                return ApplyResult.from_note(False, qa, problem)

            def enabled_button() -> Locator | None:
                button = first_visible(page, form)
                button = first_visible(button, advance) if button else None
                return button if button and is_element_actionable(button) else None

            button = self.poll(page, enabled_button, 5_000)
            if self.stop_event.is_set():
                return ApplyResult("STOPPED", qa=qa)
            if button is None:
                return failed(f"The button on step {step + 1} stayed disabled.")
            # Taken after filling, so that only changes caused by the click count as a new step.
            container = first_visible(page, form)
            if container is not None:
                previous = f"{page.url}\n{container.inner_text(timeout=2_000)}"
            button.click(timeout=10_000)

        return failed(f"Form did not finish within {max_steps} steps.")

    def _save_failed_form(self, page: Page, card: JobCard) -> None:
        """Keep the page a form got stuck on, without personal details, so it can be fixed."""
        from src.capture import capture_page, personal_terms  # Imports the platforms package.

        try:
            folder = self.auth_file.parent / "captures" / self.spec.id
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"failed-{card.job_id}.html"
            path.write_text(capture_page(page, personal_terms(self.resume, [])), encoding="utf-8")
            logger.info("Saved the stuck form to %s", path)
        except Exception:  # noqa: BLE001
            logger.warning("Could not save the stuck form", exc_info=True)

    def interruption(self, page: Page) -> ApplyResult | None:
        """Reasons to abandon an open application form right now."""
        if self.stop_event.is_set():
            return ApplyResult("STOPPED")
        if self.spec.is_external_url(page.url):
            return ApplyResult("SKIPPED_EXTERNAL", "Redirected to an external website.")
        block = detect_access_block(page, platform_label=self.spec.label)
        if block:
            return ApplyResult("BLOCKED", block)
        limit = self.detect_limit(page)
        return ApplyResult("LIMIT_REACHED", limit) if limit else None

    # ------------------------------------------------------------------ Run

    def run(self) -> RunStats:
        label = self.spec.label
        if not self.auth_file.exists():
            msg = f"{label} session not found. Click 'Sign in to {label}' first."
            logger.error(msg)
            self.emit(phase="error", message=msg)
            return RunStats(session_valid=False, stopped_reason=msg)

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
                return self.run_with_context(context)
            finally:
                for closer in (context.close, browser.close):
                    try:
                        closer()
                    except Exception:  # noqa: BLE001
                        pass

    def run_with_context(self, context: BrowserContext) -> RunStats:
        stats = RunStats()
        self._run_ended = False
        listing_page = context.new_page()
        try:
            self.emit(phase="checking_session", message=f"Opening {self.spec.label} jobs...")
            if self.open_listing(listing_page, stats):
                self._crawl(context, listing_page, stats)
        finally:
            _close_quietly(listing_page)

        if not stats.stopped_reason:
            stats.stopped_reason = f"Finished applying to all eligible {self.spec.label} jobs."
        return stats

    def _crawl(self, context: BrowserContext, listing_page: Page, stats: RunStats) -> None:
        label = self.spec.label
        seen_in_run: set[str] = set()
        seen_batches: set[frozenset[str]] = set()
        applied_since_break = 0

        while True:
            if self._stopped(stats):
                return
            stats.pages_visited += 1

            cards = self.extract_cards(listing_page)
            if not cards:
                stats.stopped_reason = (
                    f"No job listings found on {label}."
                    if stats.pages_visited == 1
                    else f"Reached end of {label} jobs."
                )
                logger.info(stats.stopped_reason)
                return

            batch = frozenset(card.job_id for card in cards)
            if batch in seen_batches:
                stats.stopped_reason = f"Reached end of {label} jobs."
                return
            seen_batches.add(batch)

            new_cards = [card for card in cards if card.job_id not in seen_in_run]
            stats.discovered += len(new_cards)
            logger.info("%s batch %d: %d new job(s).", label, stats.pages_visited, len(new_cards))

            for card in new_cards:
                if self._stopped(stats):
                    return
                if card.job_id in seen_in_run:
                    continue
                seen_in_run.add(card.job_id)
                if self.store.should_skip(card.job_id, platform=self.spec.id):
                    stats.skipped_seen += 1
                    continue
                if self._daily_cap_reached(stats):
                    return

                self.before_job(listing_page, card)
                if not self._pace_before_job(stats):
                    return

                applied = self._process_job(context, card, stats)
                if self._run_ended or stats.blocked or not stats.session_valid:
                    return

                if applied and self.pacing.batch_pause_max_seconds > 0:
                    applied_since_break += 1
                    if applied_since_break >= self.pacing.batch_pause_every:
                        applied_since_break = 0
                        if not self._take_breather(stats):
                            return

            if self.pacing.max_pages > 0 and stats.pages_visited >= self.pacing.max_pages:
                stats.stopped_reason = f"Completed {self.pacing.max_pages} {label} page(s)."
                return

            self.emit(
                phase="paginating",
                message=f"Loading more {label} jobs (page {stats.pages_visited + 1})...",
            )
            if not self.load_more(listing_page, cards):
                if not self._stopped(stats) and self.check_page(listing_page, stats):
                    stats.stopped_reason = f"Finished all available {label} jobs."
                return
            if not self.check_page(listing_page, stats):
                return

    # ------------------------------------------------------------------ One job

    def _process_job(self, context: BrowserContext, card: JobCard, stats: RunStats) -> bool:
        """Open one job and apply if it is a native listing. Returns True if applied."""
        self.emit_job("applying", card, f"Opening {card.title} @ {card.company}...")

        if self.spec.is_external_url(card.job_url):
            return self._finish(
                card, stats, ApplyResult("SKIPPED_EXTERNAL", "Job link points to an external site.")
            )

        self.current_job = card
        page = context.new_page()
        try:
            try:
                page.goto(self.job_page_url(card), wait_until="domcontentloaded", timeout=35_000)
            except Exception as exc:  # noqa: BLE001
                return self._finish(
                    card, stats, ApplyResult("FAILED", f"Failed to load job page: {exc}")
                )
            self._wait_for_load(page)

            kind, button = self._wait_until_ready(page, stats)
            if self._run_ended or stats.blocked or not stats.session_valid:
                return False
            if self._stopped(stats):
                return False

            if kind == "EXTERNAL":
                detail = (
                    f"Redirected to external website ({page.url})."
                    if self.spec.is_external_url(page.url)
                    else "Requires applying on an external company website."
                )
                return self._finish(card, stats, ApplyResult("SKIPPED_EXTERNAL", detail))
            if kind == "ALREADY_APPLIED":
                return self._finish(
                    card, stats, ApplyResult(kind, f"Already applied on {self.spec.label}.")
                )
            if kind != "INTERNAL" or button is None:
                detail = (
                    "Listing is closed."
                    if kind == "UNAVAILABLE"
                    else f"Apply button did not appear within {self.ready_timeout_ms // 1000}s."
                )
                status = "SKIPPED_UNAVAILABLE" if kind == "UNAVAILABLE" else self.not_found_status
                return self._finish(card, stats, ApplyResult(status, detail))

            if not card.salary and self.salary_selectors:
                card.salary = first_text(page, self.salary_selectors)
            if not card.location and self.location_selectors:
                card.location = first_text(page, self.location_selectors)
            job_meta = {
                "platform": self.spec.id,
                "job_id": card.job_id,
                "title": card.title,
                "company": card.company,
                "experience": card.experience,
                "salary": card.salary,
                "location": card.location,
                "jd_excerpt": first_text(page, self.jd_selectors)[:2000],
            }

            result = self._click_and_complete(context, page, button, card, job_meta, stats)
            if result is None:
                return False
            if result.status == "NOT_OPENED":
                # The button can render before its click handler is attached.
                kind, button = self.inspect_apply(page)
                if kind == "INTERNAL" and button is not None:
                    logger.info("%s form did not open for %s; retrying.", self.spec.label, card.job_id)
                    result = self._click_and_complete(context, page, button, card, job_meta, stats)
                    if result is None:
                        return False
                elif kind == "ALREADY_APPLIED":
                    # It was not applied before our click, so the site was just slow to confirm.
                    result = ApplyResult("APPLIED", qa=result.qa)
                if result.status == "NOT_OPENED":
                    result = ApplyResult(
                        "FAILED", result.detail or "Application form did not open.", result.qa
                    )
            return self._finish(card, stats, result)
        finally:
            _close_quietly(page)

    def _wait_for_load(self, page: Page) -> None:
        if self.load_timeout_ms <= 0:
            return
        try:
            page.wait_for_load_state("load", timeout=self.load_timeout_ms)
        except Exception:  # noqa: BLE001
            # Slow trackers can hold up `load`; _wait_until_ready decides if the page is usable.
            pass

    def _wait_until_ready(self, page: Page, stats: RunStats) -> tuple[ApplyKind, Locator | None]:
        """Poll until the job page shows a definite state. Never skips a job for loading slowly."""
        elapsed = 0
        while True:
            if self.stop_event.is_set():
                return "MISSING", None
            if self.spec.is_external_url(page.url):
                return "EXTERNAL", None
            if not self.check_page(page, stats):
                return "MISSING", None
            kind, button = self.inspect_apply(page)
            if kind != "MISSING" or elapsed >= self.ready_timeout_ms:
                return kind, button
            page.wait_for_timeout(self.poll_ms)
            elapsed += self.poll_ms

    def _click_and_complete(
        self,
        context: BrowserContext,
        page: Page,
        button: Locator,
        card: JobCard,
        job_meta: dict[str, Any],
        stats: RunStats,
    ) -> ApplyResult | None:
        """Click Apply and run the platform's form handler. None means the run must end."""
        pages_before = set(context.pages)
        try:
            button.click(timeout=10_000)
        except Exception as exc:  # noqa: BLE001
            return ApplyResult("FAILED", f"Could not click Apply button: {exc}")
        page.wait_for_timeout(self.post_click_wait_ms)

        external_url = ""
        for popup in [p for p in context.pages if p not in pages_before]:
            try:
                popup.wait_for_load_state("domcontentloaded", timeout=5_000)
            except Exception:  # noqa: BLE001
                pass
            if self.spec.is_external_url(popup.url):
                external_url = popup.url
            _close_quietly(popup)
        if not external_url and self.spec.is_external_url(page.url):
            external_url = page.url
        if external_url:
            return ApplyResult("SKIPPED_EXTERNAL", f"Apply opened external website ({external_url}).")

        # Application forms can contain email or password-like inputs, so skip the login check.
        if not self.check_page(page, stats, check_login=False):
            return None
        return self.complete_application(page, card, job_meta)

    def _finish(self, card: JobCard, stats: RunStats, result: ApplyResult) -> bool:
        """Record a result and update stats. Returns True if the job was applied to."""
        label = self.spec.label
        if result.status == "STOPPED":
            stats.stopped_reason = STOPPED_BY_USER
            self._run_ended = True
            return False
        if result.status == "BLOCKED":
            stats.blocked = True
            stats.stopped_reason = result.detail or f"{label} blocked the application."
            logger.error(stats.stopped_reason)
            return False
        if result.status == "LIMIT_REACHED":
            self._stop_for_limit(stats, result.detail or "application limit reached")
            return False

        detail = result.detail
        if result.status == "APPLIED" and not detail:
            detail = (
                f"Applied ({len(result.qa)} question(s) answered)" if result.qa else "Applied (1-click)"
            )
        self.store.record(
            platform=self.spec.id,
            job_id=card.job_id,
            title=card.title,
            company=card.company,
            url=card.job_url,
            location=card.location,
            salary=card.salary,
            status=result.status,  # type: ignore[arg-type]
            detail=detail,
            qa=result.qa,
            search_url=self.search_url,
        )
        stat_field = _STAT_FIELD_BY_STATUS[result.status]
        setattr(stats, stat_field, getattr(stats, stat_field) + 1)
        log = logger.warning if result.status == "FAILED" else logger.info
        log("%s %s: %s @ %s -> %s", label, result.status, card.title, card.company, detail)
        return result.status == "APPLIED"

    # ------------------------------------------------------------------ Stop conditions and pacing

    def _stopped(self, stats: RunStats) -> bool:
        if not self.stop_event.is_set():
            return False
        stats.stopped_reason = STOPPED_BY_USER
        return True

    def _stop_for_limit(self, stats: RunStats, message: str) -> None:
        self._run_ended = True
        stats.stopped_reason = f"Stopped {self.spec.label}: {message}"
        logger.warning(stats.stopped_reason)

    def _daily_cap_reached(self, stats: RunStats) -> bool:
        cap = self.pacing.max_applications_per_day
        if cap <= 0:
            return False
        applied = self.store.count_applied_last_24h(platform=self.spec.id)
        if applied < cap:
            return False
        stats.stopped_reason = (
            f"Reached {self.spec.label} daily safety cap ({applied}/{cap} in 24h)."
        )
        logger.info(stats.stopped_reason)
        return True

    def _pace_before_job(self, stats: RunStats) -> bool:
        if self.pacing.max_delay_seconds <= 0:
            return True
        if human_delay(
            self.pacing,
            f"Waiting before next {self.spec.label} job",
            stop_event=self.stop_event,
            sleep_fn=self.sleep_fn,
            emit_fn=self.emit,
        ):
            return True
        stats.stopped_reason = STOPPED_BY_USER
        return False

    def _take_breather(self, stats: RunStats) -> bool:
        if interruptible_sleep(
            random.uniform(
                self.pacing.batch_pause_min_seconds, self.pacing.batch_pause_max_seconds
            ),
            f"Taking a break on {self.spec.label}",
            stop_event=self.stop_event,
            sleep_fn=self.sleep_fn,
            emit_fn=self.emit,
        ):
            return True
        stats.stopped_reason = STOPPED_BY_USER
        return False


def first_visible(root: Page | Locator, selector: str) -> Locator | None:
    """First visible match, including disabled controls. Hidden duplicates are ignored."""
    match = root.locator(selector).filter(visible=True).first
    try:
        return match if match.count() else None
    except Exception:  # noqa: BLE001
        return None


def _close_quietly(page: Page) -> None:
    try:
        page.close()
    except Exception:  # noqa: BLE001
        pass
