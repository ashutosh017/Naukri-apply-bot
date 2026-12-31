"""Behaviour every platform bot must have, run against that platform's own markup.

Subclass `PlatformContract` with `unittest.TestCase` in `tests/test_platform_contract.py` and fill
in the snippets using the site's real markup. The contract wraps them in pages that load slowly,
ignore clicks, expire, or show bot checks.

Snippet markers the contract listens for:
    data-c-apply   on the element that opens the application form
    data-c-submit  on the element that submits the form
    data-c-form    on the form container (errors are inserted here)

`__JOB_ID__` in a snippet is replaced with the id of the job being shown.
"""

from __future__ import annotations

import json
import tempfile
import threading
from pathlib import Path
from typing import Any

from playwright.sync_api import Route, sync_playwright

from src.bot_common import RunStats, SafetyPacing
from src.gemini_ai import ScreeningDecision
from src.platforms import get_bot_class, get_platform
from src.store import JobStore

BOT_CHECK_HTML = (
    "<html><head><title>Just a moment...</title></head>"
    "<body><p>Verify you are human by completing the action below.</p></body></html>"
)

_JOB_PAGE = """<!doctype html><html><head><title>Job</title></head><body>
<main><div id="c-description">%(description)s</div><div id="c-apply"></div><div id="c-form"></div></main>
<script>
  const cfg = %(cfg)s;
  const applySlot = document.getElementById('c-apply');
  const formSlot = document.getElementById('c-form');
  let clicks = 0;
  if (cfg.control) setTimeout(() => { applySlot.innerHTML = cfg.control; }, cfg.controlDelay);
  document.addEventListener('click', (event) => {
    if (event.target.closest('[data-c-apply]')) {
      event.preventDefault();
      clicks += 1;
      if (clicks <= cfg.ignoredClicks) return;
      setTimeout(() => { formSlot.innerHTML = cfg.form; }, cfg.formDelay);
    } else if (event.target.closest('[data-c-submit]')) {
      event.preventDefault();
      if (cfg.submitError) {
        document.querySelector('[data-c-form]').innerHTML = '<p ' + cfg.errorAttrs + '>' + cfg.submitError + '</p>';
      } else {
        formSlot.innerHTML = '';
        applySlot.innerHTML = cfg.applied;
      }
    }
  });
</script></body></html>"""


class PlatformContract:
    """Mixin. Everything in this block is what a new platform has to provide."""

    platform_id: str
    search_url: str = ""  # Leave empty for feed-based platforms.
    apply_html: str  # Native Apply button, with data-c-apply.
    # Control shown when the job is applied to on the company's site. "" if there is no such page.
    external_html: str
    applied_html: str  # What the page shows once applied.
    error_attrs: str = 'role="alert"'  # Attributes of the site's own error message.
    shows_already_applied: bool = True  # False if the site hides jobs you already applied to.
    form_html: str  # One-question application form, with data-c-form and data-c-submit.
    login_html: str  # The site's sign-in page.

    def job_url(self, job_id: str) -> str:
        raise NotImplementedError

    def listing_routes(self, pages: list[list[str]]) -> dict[str, str]:
        """Return url -> html for a listing with these job ids on each page or scroll batch."""
        raise NotImplementedError

    def job_routes(self, jobs: dict[str, str]) -> dict[str, str]:
        return {self.job_url(j): html.replace("__JOB_ID__", j) for j, html in jobs.items()}

    def choose_answer(self, question: str, options: list[str] | None) -> str:
        """Stands in for Gemini. Override in a test to check what was asked."""
        return options[0] if options else "2"

    # ------------------------------------------------------------------ Harness

    @classmethod
    def setUpClass(cls) -> None:
        cls._playwright = sync_playwright().start()
        cls._browser = cls._playwright.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._browser.close()
        cls._playwright.stop()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = JobStore(Path(self._tmp.name) / "contract.db")
        self.spec = get_platform(self.platform_id)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def job_page(
        self,
        control: str = "",
        *,
        description: str = "Build web apps.",
        control_delay: int = 0,
        ignored_clicks: int = 0,
        form_delay: int = 0,
        submit_error: str = "",
    ) -> str:
        cfg = {
            "control": control,
            "controlDelay": control_delay,
            "ignoredClicks": ignored_clicks,
            "form": self.form_html,
            "formDelay": form_delay,
            "submitError": submit_error,
            "errorAttrs": self.error_attrs,
            "applied": self.applied_html,
        }
        return _JOB_PAGE % {
            "description": description,
            "cfg": json.dumps(cfg).replace("</", "<\\/"),
        }

    def run_bot(
        self,
        routes: dict[str, str],
        *,
        fallback: str = "<html><body>OK</body></html>",
        stop_on_first_job: bool = False,
    ) -> RunStats:
        stop_event = threading.Event()

        def on_status(fields: dict[str, Any]) -> None:
            if stop_on_first_job and fields.get("current_job"):
                stop_event.set()

        def answer(question: str, options: list[str] | None, *_: Any) -> ScreeningDecision:
            choice = self.choose_answer(question, options)
            return ScreeningDecision(
                answer=choice, selected_options=[choice] if options else [], source="resume"
            )

        bot = get_bot_class(self.platform_id)(
            search_url=self.search_url,
            resume={"full_name": "Test User"},
            store=self.store,
            auth_file=Path(self._tmp.name) / "auth.json",
            pacing=SafetyPacing(),  # 0s pacing: readiness waits must work without it.
            answer_fn=answer,
            note_fn=lambda *_: "Note",
            stop_event=stop_event,
            status_callback=on_status,
        )
        bot.ready_timeout_ms = 4_500

        def handle(route: Route) -> None:
            body = routes.get(route.request.url, fallback)
            route.fulfill(status=200, content_type="text/html", body=body)

        context = self._browser.new_context()
        context.route("**/*", handle)
        try:
            return bot.run_with_context(context)
        finally:
            context.close()

    def login_redirect(self) -> str:
        return f"<script>location.replace({json.dumps(self.spec.login_url)})</script>"

    def statuses(self) -> dict[str, str]:
        return {job["job_id"]: job["status"] for job in self.store.list_jobs()}

    # ------------------------------------------------------------------ Contract

    def test_each_job_gets_the_right_result_however_slowly_it_loads(self) -> None:
        long_text = "We build anti-bot tools such as captcha and DataDome integrations. " * 40
        jobs = {
            "1000001": (self.job_page(self.apply_html, control_delay=3_000), "APPLIED"),
            "1000002": (self.job_page(self.apply_html, form_delay=2_000), "APPLIED"),
            "1000003": (self.job_page(self.apply_html, ignored_clicks=1), "APPLIED"),
            "1000004": (self.job_page(self.apply_html, description=long_text), "APPLIED"),
            "1000005": (self.job_page(self.external_html, control_delay=1_500), "SKIPPED_EXTERNAL"),
            "1000006": (self.job_page(self.applied_html, control_delay=1_500), "ALREADY_APPLIED"),
            "1000007": (self.job_page(), get_bot_class(self.platform_id).not_found_status),
            "1000008": (
                self.job_page(self.apply_html, submit_error="Something went wrong."),
                "FAILED",
            ),
        }
        if not self.external_html:
            del jobs["1000005"]
        if not self.shows_already_applied:
            del jobs["1000006"]
        routes = self.listing_routes([list(jobs)])
        routes.update(self.job_routes({job_id: html for job_id, (html, _) in jobs.items()}))

        stats = self.run_bot(routes)
        self.assertEqual(self.statuses(), {job_id: status for job_id, (_, status) in jobs.items()})
        self.assertEqual(stats.applied, 4)
        self.assertFalse(stats.blocked, stats.stopped_reason)
        for job in self.store.list_jobs(status="APPLIED"):
            self.assertTrue(job["title"].startswith("Engineer"), job["title"])
            self.assertEqual(job["company"], "Acme")
            self.assertEqual(len(job["qa"]), 1, job["job_id"])

        # Only failed jobs may be tried again.
        failed = sum(status == "FAILED" for _, status in jobs.values())
        again = self.run_bot(routes)
        self.assertEqual(
            (again.applied, again.skipped_seen, again.failed), (0, len(jobs) - failed, failed)
        )

    def test_visits_every_page(self) -> None:
        pages = [["2000001", "2000002"], ["2000003"]]
        routes = self.listing_routes(pages)
        routes.update(self.job_routes({j: self.job_page(self.applied_html) for p in pages for j in p}))
        self.run_bot(routes)
        self.assertEqual(set(self.statuses()), {"2000001", "2000002", "2000003"})

    def test_expired_session_is_reported_and_records_nothing(self) -> None:
        login = {self.spec.login_url: self.login_html}
        stats = self.run_bot(login, fallback=self.login_redirect())
        self.assertFalse(stats.session_valid, stats.stopped_reason)

        # It can also expire after the listing has loaded.
        routes = {**self.listing_routes([["3000001"]]), **login}
        routes[self.job_url("3000001")] = self.login_redirect()
        stats = self.run_bot(routes)
        self.assertFalse(stats.session_valid, stats.stopped_reason)
        self.assertEqual(self.statuses(), {})

    def test_bot_check_stops_the_platform_and_records_nothing(self) -> None:
        stats = self.run_bot({}, fallback=BOT_CHECK_HTML)
        self.assertTrue(stats.blocked, stats.stopped_reason)

        routes = self.listing_routes([["4000001", "4000002"]])
        routes[self.job_url("4000001")] = BOT_CHECK_HTML
        stats = self.run_bot(routes)
        self.assertTrue(stats.blocked, stats.stopped_reason)
        self.assertEqual(self.statuses(), {})

    def test_stop_ends_the_run_without_recording_the_open_job(self) -> None:
        routes = self.listing_routes([["5000001", "5000002"]])
        routes.update(self.job_routes({j: self.job_page(self.apply_html) for j in ("5000001", "5000002")}))
        stats = self.run_bot(routes, stop_on_first_job=True)
        self.assertEqual(stats.stopped_reason, "Stopped by user.")
        self.assertEqual(self.statuses(), {})
