"""Tests for Wellfound support: store migration, Gemini prompts/notes, Wellfound bot, and multi-platform API."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from playwright.sync_api import sync_playwright

from src.bot_common import RunStats, SafetyPacing
from src.gemini_ai import (
    HiringNote,
    ParsedResume,
    ScreeningDecision,
    answer_screening_question,
    generate_hiring_note,
)
from src.server import STATIC_DIR, WebAppContext, make_handler
from src.store import (
    JobStore,
    build_paths,
    read_env_settings,
    save_env_settings,
)
from src.wellfound_bot import (
    WELLFOUND_JOBS_URL,
    WellfoundApplyBot,
    is_wellfound_external_url,
)
from tests.test_app import _InProcessHttpClient


class MultiPlatformStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_legacy_schema_migration_is_idempotent_and_preserves_rows(self) -> None:
        db_path = self.root / "state" / "app.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            """
            CREATE TABLE applications (
                job_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                company TEXT NOT NULL,
                url TEXT NOT NULL,
                location TEXT DEFAULT '',
                salary TEXT DEFAULT '',
                status TEXT NOT NULL,
                detail TEXT DEFAULT '',
                qa_json TEXT DEFAULT '[]',
                search_url TEXT DEFAULT '',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            INSERT INTO applications (job_id, title, company, url, status, detail)
            VALUES ('12345', 'Legacy Dev', 'OldCo', 'https://www.naukri.com/12345', 'APPLIED', 'Legacy row')
            """
        )
        conn.commit()
        conn.close()

        # First open migrates; second open is a no-op
        with JobStore(db_path) as store:
            rows = store.list_jobs()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["platform"], "naukri")
            self.assertEqual(rows[0]["job_id"], "12345")
            self.assertEqual(rows[0]["title"], "Legacy Dev")

            # Same job_id on wellfound must NOT collide with naukri
            store.record(
                platform="wellfound",
                job_id="12345",
                title="WF Dev",
                company="StartupCo",
                url="https://wellfound.com/jobs/12345",
                status="APPLIED",
            )

        with JobStore(db_path) as store:
            self.assertTrue(store.should_skip("12345", platform="naukri"))
            self.assertTrue(store.should_skip("12345", platform="wellfound"))
            self.assertEqual(store.count_applied_last_24h(platform="naukri"), 1)
            self.assertEqual(store.count_applied_last_24h(platform="wellfound"), 1)
            self.assertEqual(store.count_applied_last_24h(), 2)

            nk_only = store.list_jobs(platform="naukri")
            wf_only = store.list_jobs(platform="wellfound")
            self.assertEqual([r["title"] for r in nk_only], ["Legacy Dev"])
            self.assertEqual([r["title"] for r in wf_only], ["WF Dev"])

            self.assertEqual(store.get_counts(platform="wellfound")["APPLIED"], 1)
            self.assertEqual(store.get_counts(platform="wellfound")["TOTAL"], 1)
            self.assertEqual(store.clear_jobs(platform="wellfound"), 1)
            self.assertEqual(store.count_applied_last_24h(platform="naukri"), 1)
            self.assertEqual(store.count_applied_last_24h(platform="wellfound"), 0)

    def test_independent_auth_paths_and_headless_settings(self) -> None:
        paths = build_paths(self.root)
        self.assertEqual(paths.auth_file.name, "auth.json")
        self.assertEqual(paths.wellfound_auth_file.name, "wellfound_auth.json")
        self.assertNotEqual(paths.auth_file, paths.wellfound_auth_file)
        self.assertEqual(paths.auth_file_for("naukri"), paths.auth_file)
        self.assertEqual(paths.auth_file_for("wellfound"), paths.wellfound_auth_file)

        clean = {
            k: v
            for k, v in os.environ.items()
            if k not in {"GEMINI_API_KEY", "GEMINI_MODEL", "HEADLESS", "NAUKRI_HEADLESS", "WELLFOUND_HEADLESS"}
        }
        with patch.dict(os.environ, clean, clear=True):
            # Legacy HEADLESS only sets naukri_headless, not wellfound_headless
            save_env_settings({"HEADLESS": True}, project_root=self.root)
            loaded = read_env_settings(self.root)
            self.assertTrue(loaded.headless)
            self.assertTrue(loaded.naukri_headless)
            self.assertFalse(loaded.wellfound_headless)

            save_env_settings({"WELLFOUND_HEADLESS": True, "NAUKRI_HEADLESS": False}, project_root=self.root)
            loaded2 = read_env_settings(self.root)
            self.assertFalse(loaded2.headless)
            self.assertFalse(loaded2.naukri_headless)
            self.assertTrue(loaded2.wellfound_headless)


class WellfoundGeminiTests(unittest.TestCase):
    def test_screening_prompt_keeps_raw_text_and_matches_currency_market(self) -> None:
        resume = ParsedResume(
            full_name="Ashutosh",
            location="Bengaluru, India",
            total_experience_years=3.0,
            skills=["Python", "React"],
            summary="Full stack engineer",
            raw_text="UNIQUE_RAW_TEXT_TOKEN_12345 built distributed APIs in Python",
        )
        fake_client = MagicMock()
        fake_client.models.generate_content.return_value = SimpleNamespace(
            parsed=ScreeningDecision(
                answer="$120,000",
                selected_options=[],
                source="guess",
                reasoning="Matched USD remote listing range.",
            ),
            text="",
        )

        decision = answer_screening_question(
            question="What is your expected annual salary?",
            options=None,
            field_type="text",
            platform="wellfound",
            resume=resume,
            job_meta={"salary": "$100k - $130k", "location": "Remote (US/Global)"},
            client=fake_client,
        )
        self.assertEqual(decision.answer, "$120,000")
        prompt_sent = fake_client.models.generate_content.call_args.kwargs["contents"]
        self.assertIn("UNIQUE_RAW_TEXT_TOKEN_12345", prompt_sent)
        self.assertIn("Wellfound", prompt_sent)
        self.assertIn("MATCH THE CURRENCY", prompt_sent)
        self.assertIn("$100k - $130k", prompt_sent)

    def test_generate_hiring_note_structured_and_fallback(self) -> None:
        resume = ParsedResume(
            full_name="Ashutosh",
            skills=["Python", "TypeScript"],
            raw_text="Shipped real-time SaaS dashboards with React and FastAPI.",
        )
        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = [
            RuntimeError("404 NOT_FOUND: model not found"),
            SimpleNamespace(
                parsed=HiringNote(
                    note="I have 3 years shipping React and FastAPI apps and would love to help scale Acme's product."
                ),
                text="",
            ),
        ]

        import src.gemini_ai as mod

        prev = mod._cached_working_model
        mod._cached_working_model = None
        try:
            note = generate_hiring_note(
                resume=resume,
                job_meta={"title": "Full Stack Engineer", "company": "Acme"},
                prompt_label="Write a note to the hiring manager *",
                client=fake_client,
            )
            self.assertIn("React and FastAPI", note)
            self.assertEqual(fake_client.models.generate_content.call_count, 2)
        finally:
            mod._cached_working_model = prev


class WellfoundBotFixtureTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_external_url_helper(self) -> None:
        self.assertFalse(is_wellfound_external_url("https://wellfound.com/jobs/101-dev"))
        self.assertFalse(is_wellfound_external_url("https://app.wellfound.com/jobs"))
        self.assertTrue(is_wellfound_external_url("https://boards.greenhouse.io/acme/123"))

    def test_feed_load_more_optional_note_required_note_external_and_already_applied(self) -> None:
        feed_html = """<!doctype html><html><body>
          <div id="feed">
            <div data-test="JobListing" data-job-id="101">
              <a data-test="JobTitle" href="/jobs/101-optional-note">Optional Note Engineer</a>
              <span data-test="StartupName">Alpha Labs</span>
              <span data-test="location">Remote</span>
              <span data-test="salary">$100k - $120k</span>
            </div>
            <div data-test="JobListing" data-job-id="102">
              <a data-test="JobTitle" href="/jobs/102-already">Already Applied Engineer</a>
              <span data-test="StartupName">Beta Co</span>
            </div>
            <div data-test="JobListing" data-job-id="103">
              <a data-test="JobTitle" href="/jobs/103-external">External ATS Role</a>
              <span data-test="StartupName">Gamma Inc</span>
            </div>
          </div>
          <button id="loadMoreBtn" data-test="load-more">Load more</button>
          <script>
            document.getElementById('loadMoreBtn').addEventListener('click', () => {
              const card = document.createElement('div');
              card.setAttribute('data-test', 'JobListing');
              card.setAttribute('data-job-id', '104');
              card.innerHTML = '<a data-test="JobTitle" href="/jobs/104-required-note">Required Note Engineer</a><span data-test="StartupName">Delta AI</span>';
              document.getElementById('feed').appendChild(card);
              document.getElementById('loadMoreBtn').remove();
            });
          </script>
        </body></html>"""

        job_101 = """<!doctype html><html><body>
          <button id="applyBtn" data-test="ApplyButton">Apply now</button>
          <div id="modalHost"></div>
          <script>
            document.getElementById('applyBtn').addEventListener('click', () => {
              document.getElementById('modalHost').innerHTML = `
                <div role="dialog" data-test="ApplicationModal">
                  <form id="appForm">
                    <label for="years">Years of Python experience *</label>
                    <input id="years" name="years" type="number" required />

                    <fieldset>
                      <legend>Authorized to work remotely? *</legend>
                      <label><input type="radio" name="auth" value="Yes" required /> Yes</label>
                      <label><input type="radio" name="auth" value="No" required /> No</label>
                    </fieldset>

                    <label for="tz">Preferred timezone *</label>
                    <select id="tz" name="tz" required>
                      <option value="">Select timezone</option>
                      <option value="IST">IST</option>
                      <option value="UTC">UTC</option>
                    </select>

                    <fieldset>
                      <legend>Core stack *</legend>
                      <label><input type="checkbox" name="stack" value="Python" /> Python</label>
                      <label><input type="checkbox" name="stack" value="React" /> React</label>
                    </fieldset>

                    <label for="note">Note to hiring manager (optional)</label>
                    <textarea id="note" name="note" placeholder="Write a note (optional)"></textarea>

                    <button type="submit">Send application</button>
                  </form>
                </div>`;
              document.getElementById('appForm').addEventListener('submit', (e) => {
                e.preventDefault();
                window.__noteVal = document.getElementById('note').value;
                document.getElementById('modalHost').innerHTML = '<div data-test="AppliedButton">Application sent!</div>';
              });
            });
          </script>
        </body></html>"""

        job_102 = """<!doctype html><html><body>
          <button data-test="AppliedButton" disabled>Applied</button>
        </body></html>"""

        job_103 = """<!doctype html><html><body>
          <a data-test="ApplyButton" href="https://boards.greenhouse.io/gamma/103">Apply externally</a>
        </body></html>"""

        job_104 = """<!doctype html><html><body>
          <button id="applyBtn" data-test="ApplyButton">Apply now</button>
          <div id="modalHost"></div>
          <script>
            document.getElementById('applyBtn').addEventListener('click', () => {
              document.getElementById('modalHost').innerHTML = `
                <div role="dialog" data-test="ApplicationModal">
                  <form id="appForm">
                    <label for="note">Note to hiring manager *</label>
                    <textarea id="note" name="note" required placeholder="Tell us why you're a great fit"></textarea>
                    <button type="submit">Send application</button>
                  </form>
                </div>`;
              document.getElementById('appForm').addEventListener('submit', (e) => {
                e.preventDefault();
                const val = document.getElementById('note').value.trim();
                if (!val) return;
                document.getElementById('modalHost').innerHTML = '<div data-test="AppliedButton">You have applied to this job</div>';
              });
            });
          </script>
        </body></html>"""

        routes = {
            WELLFOUND_JOBS_URL: feed_html,
            "https://wellfound.com/jobs/101-optional-note": job_101,
            "https://wellfound.com/jobs/102-already": job_102,
            "https://wellfound.com/jobs/103-external": job_103,
            "https://wellfound.com/jobs/104-required-note": job_104,
        }

        store = JobStore(self.root / "wf.db")
        # Naukri applied jobs must NOT consume Wellfound's 24h cap!
        store.record(
            platform="naukri",
            job_id="nk-999",
            title="Naukri Role",
            company="NaukriCo",
            url="https://www.naukri.com/nk-999",
            status="APPLIED",
        )

        resume = ParsedResume(full_name="Ashutosh", skills=["Python", "React"], raw_text="Ashutosh")
        histories_seen: list[int] = []
        note_calls: list[str] = []
        sleep_calls: list[float] = []

        def fake_answer(q, opts, ftype, meta, hist):
            histories_seen.append(len(hist))
            if ftype == "number":
                return ScreeningDecision(answer="3", source="resume", reasoning="3 yrs")
            if ftype == "radio":
                return ScreeningDecision(answer="Yes", selected_options=["Yes"], source="guess", reasoning="Yes")
            if ftype == "select":
                return ScreeningDecision(answer="UTC", selected_options=["UTC"], source="guess", reasoning="UTC")
            if ftype == "checkbox":
                return ScreeningDecision(
                    answer="Python, React",
                    selected_options=["Python", "React"],
                    source="resume",
                    reasoning="Skills match",
                )
            return ScreeningDecision(answer="Yes", source="guess", reasoning="Fallback")

        def fake_note(meta, label):
            note_calls.append(f"{meta['company']}:{label}")
            return "Excited to contribute Python and React expertise to Delta AI."

        bot = WellfoundApplyBot(
            resume=resume,
            store=store,
            auth_file=self.root / "wellfound_auth.json",
            pacing=SafetyPacing(
                min_delay_seconds=0.0,
                max_delay_seconds=0.0,
                max_applications_per_day=2,
                enforce_safety_floor=False,
            ),
            answer_fn=fake_answer,
            note_fn=fake_note,
            sleep_fn=lambda s: sleep_calls.append(s),
        )

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context()

            def handle_route(route):
                u = route.request.url
                if u in routes:
                    route.fulfill(status=200, content_type="text/html", body=routes[u])
                else:
                    route.fulfill(status=200, content_type="text/html", body="<html></html>")

            ctx.route("**/*", handle_route)
            stats = bot.run_with_context(ctx)
            ctx.close()
            browser.close()

        wf_rows = {j["job_id"]: j for j in store.list_jobs(platform="wellfound")}
        store.close()

        self.assertEqual(stats.pages_visited, 2)
        self.assertEqual(stats.applied, 2)
        self.assertEqual(stats.already_applied, 1)
        self.assertEqual(stats.skipped_external, 1)
        self.assertEqual(sleep_calls, [])  # Instant (0s) pacing makes zero delay calls
        self.assertEqual(len(note_calls), 1)  # Called ONLY for required note (job 104)
        self.assertTrue(note_calls[0].startswith("Delta AI:"))
        # Subsequent fields in job 101 saw growing Q&A history
        self.assertEqual(histories_seen, [0, 1, 2, 3])
        self.assertEqual(wf_rows["101"]["status"], "APPLIED")
        self.assertEqual(len(wf_rows["101"]["qa"]), 4)
        self.assertEqual(wf_rows["102"]["status"], "ALREADY_APPLIED")
        self.assertEqual(wf_rows["103"]["status"], "SKIPPED_EXTERNAL")
        self.assertEqual(wf_rows["104"]["status"], "APPLIED")
        self.assertEqual(len(wf_rows["104"]["qa"]), 1)

    def test_waits_for_delayed_apply_button_and_ignores_nav_noise(self) -> None:
        feed_html = """<!doctype html><html><body>
          <div data-test="JobListing" data-job-id="555">
            <a data-test="JobTitle" href="/jobs/555-delayed-role">Delayed Hydration Engineer</a>
            <span data-test="StartupName">SlowSPA Inc</span>
          </div>
        </body></html>"""

        job_555 = """<!doctype html><html><body>
          <nav>
            <button data-test="LearnMoreButton">Learn more</button>
            <a href="/jobs/applications">Applied Jobs</a>
            <button>Applied Jobs</button>
            <button>Apply filters</button>
          </nav>
          <main id="content"><p>Loading job details...</p></main>
          <script>
            setTimeout(() => {
              document.getElementById('content').innerHTML = `
                <button id="realApply" data-test="ApplyButton">Apply now</button>
                <div id="modalHost"></div>
              `;
              document.getElementById('realApply').addEventListener('click', () => {
                document.getElementById('modalHost').innerHTML =
                  '<div data-test="AppliedButton">Application sent!</div>';
              });
            }, 1500);
          </script>
        </body></html>"""

        routes = {
            WELLFOUND_JOBS_URL: feed_html,
            "https://wellfound.com/jobs/555-delayed-role": job_555,
        }

        store = JobStore(self.root / "wf_delayed.db")
        resume = ParsedResume(full_name="Ashutosh", skills=["Python"], raw_text="Ashutosh")
        bot = WellfoundApplyBot(
            resume=resume,
            store=store,
            auth_file=self.root / "wellfound_auth.json",
            pacing=SafetyPacing(min_delay_seconds=0.0, max_delay_seconds=0.0),
            sleep_fn=lambda _: None,
        )

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context()
            ctx.route(
                "**/*",
                lambda route: route.fulfill(
                    status=200,
                    content_type="text/html",
                    body=routes.get(route.request.url, "<html></html>"),
                ),
            )
            stats = bot.run_with_context(ctx)
            ctx.close()
            browser.close()

        wf_rows = {j["job_id"]: j for j in store.list_jobs(platform="wellfound")}
        store.close()

        self.assertEqual(stats.applied, 1)
        self.assertEqual(stats.skipped_unavailable, 0)
        self.assertEqual(wf_rows["555"]["status"], "APPLIED")

    def test_waits_for_delayed_modal_fields_and_submit_button(self) -> None:
        feed_html = """<!doctype html><html><body>
          <div data-test="JobListing" data-job-id="777">
            <a data-test="JobTitle" href="/jobs/777-slow-modal">Slow Modal Engineer</a>
            <span data-test="StartupName">HydrateLabs</span>
          </div>
        </body></html>"""

        job_777 = """<!doctype html><html><body>
          <button id="applyBtn" data-test="ApplyButton">Apply now</button>
          <div id="modalHost"></div>
          <script>
            document.getElementById('applyBtn').addEventListener('click', () => {
              document.getElementById('modalHost').innerHTML =
                '<div role="dialog" data-test="ApplicationModal"><p>Loading application...</p></div>';
              setTimeout(() => {
                const dlg = document.querySelector('[role="dialog"]');
                dlg.innerHTML = `
                  <form id="slowForm">
                    <label for="exp">Years of Python *</label>
                    <input id="exp" name="exp" type="number" required />
                    <button id="submitBtn" type="submit" disabled>Send application</button>
                  </form>`;
                setTimeout(() => {
                  const btn = document.getElementById('submitBtn');
                  if (btn) btn.removeAttribute('disabled');
                }, 800);
                document.getElementById('slowForm').addEventListener('submit', (e) => {
                  e.preventDefault();
                  document.getElementById('modalHost').innerHTML =
                    '<div data-test="AppliedButton">Application sent!</div>';
                });
              }, 1000);
            });
          </script>
        </body></html>"""

        routes = {
            WELLFOUND_JOBS_URL: feed_html,
            "https://wellfound.com/jobs/777-slow-modal": job_777,
        }

        store = JobStore(self.root / "wf_slow_modal.db")
        resume = ParsedResume(full_name="Ashutosh", skills=["Python"], raw_text="Ashutosh")
        bot = WellfoundApplyBot(
            resume=resume,
            store=store,
            auth_file=self.root / "wellfound_auth.json",
            pacing=SafetyPacing(min_delay_seconds=0.0, max_delay_seconds=0.0),
            answer_fn=lambda q, opts, ftype, meta, hist: ScreeningDecision(
                answer="3", source="resume", reasoning="3 yrs"
            ),
            sleep_fn=lambda _: None,
        )

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context()
            ctx.route(
                "**/*",
                lambda route: route.fulfill(
                    status=200,
                    content_type="text/html",
                    body=routes.get(route.request.url, "<html></html>"),
                ),
            )
            stats = bot.run_with_context(ctx)
            ctx.close()
            browser.close()

        wf_rows = {j["job_id"]: j for j in store.list_jobs(platform="wellfound")}
        store.close()

        self.assertEqual(stats.applied, 1)
        self.assertEqual(stats.failed, 0)
        self.assertEqual(wf_rows["777"]["status"], "APPLIED")
        self.assertEqual(len(wf_rows["777"]["qa"]), 1)

    def test_skips_unclickable_send_application_due_to_constraints_and_continues(self) -> None:
        feed_html = """<!doctype html><html><body>
          <div data-test="JobListing" data-job-id="801">
            <a data-test="JobTitle" href="/jobs/801-tz-blocked">TZ Restricted Role</a>
            <span data-test="StartupName">TimeZoneCorp</span>
          </div>
          <div data-test="JobListing" data-job-id="802">
            <a data-test="JobTitle" href="/jobs/802-loc-blocked">Location Restricted Role</a>
            <span data-test="StartupName">GeoLockInc</span>
          </div>
          <div data-test="JobListing" data-job-id="803">
            <a data-test="JobTitle" href="/jobs/803-eligible">Eligible Role</a>
            <span data-test="StartupName">OpenCo</span>
          </div>
        </body></html>"""

        job_801 = """<!doctype html><html><body>
          <button id="applyBtn" data-test="ApplyButton">Apply now</button>
          <div id="modalHost"></div>
          <script>
            document.getElementById('applyBtn').addEventListener('click', () => {
              document.getElementById('modalHost').innerHTML = `
                <div role="dialog" data-test="ApplicationModal">
                  <p>This company does not accept applications outside the PST timezone.</p>
                  <button type="button">Cancel</button>
                  <button type="submit" disabled>Send application</button>
                </div>`;
            });
          </script>
        </body></html>"""

        job_802 = """<!doctype html><html><body>
          <button id="applyBtn" data-test="ApplyButton">Apply now</button>
          <div id="modalHost"></div>
          <script>
            document.getElementById('applyBtn').addEventListener('click', () => {
              document.getElementById('modalHost').innerHTML = `
                <div role="dialog" data-test="ApplicationModal">
                  <form>
                    <p>You must be located in the United States to apply for this position.</p>
                    <label for="note">Note to hiring manager (optional)</label>
                    <textarea id="note" name="note" placeholder="Optional note"></textarea>
                    <button type="button">Cancel</button>
                    <button type="submit" aria-disabled="true">Send application</button>
                  </form>
                </div>`;
            });
          </script>
        </body></html>"""

        job_803 = """<!doctype html><html><body>
          <button id="applyBtn" data-test="ApplyButton">Apply now</button>
          <div id="modalHost"></div>
          <script>
            document.getElementById('applyBtn').addEventListener('click', () => {
              document.getElementById('modalHost').innerHTML = `
                <div role="dialog" data-test="ApplicationModal">
                  <form id="okForm">
                    <button type="submit">Send application</button>
                  </form>
                </div>`;
              document.getElementById('okForm').addEventListener('submit', (e) => {
                e.preventDefault();
                document.getElementById('modalHost').innerHTML =
                  '<div data-test="AppliedButton">Application sent!</div>';
              });
            });
          </script>
        </body></html>"""

        routes = {
            WELLFOUND_JOBS_URL: feed_html,
            "https://wellfound.com/jobs/801-tz-blocked": job_801,
            "https://wellfound.com/jobs/802-loc-blocked": job_802,
            "https://wellfound.com/jobs/803-eligible": job_803,
        }

        store = JobStore(self.root / "wf_constraints.db")
        resume = ParsedResume(full_name="Ashutosh", skills=["Python"], raw_text="Ashutosh")
        bot = WellfoundApplyBot(
            resume=resume,
            store=store,
            auth_file=self.root / "wellfound_auth.json",
            pacing=SafetyPacing(min_delay_seconds=0.0, max_delay_seconds=0.0),
            sleep_fn=lambda _: None,
        )

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context()
            ctx.route(
                "**/*",
                lambda route: route.fulfill(
                    status=200,
                    content_type="text/html",
                    body=routes.get(route.request.url, "<html></html>"),
                ),
            )
            stats = bot.run_with_context(ctx)
            # Second run must skip previously skipped-unavailable constraint jobs without re-opening them
            opened_urls: list[str] = []

            def track_and_fulfill(route):
                opened_urls.append(route.request.url)
                route.fulfill(
                    status=200,
                    content_type="text/html",
                    body=routes.get(route.request.url, "<html></html>"),
                )

            ctx2 = browser.new_context()
            ctx2.route("**/*", track_and_fulfill)
            stats_rerun = bot.run_with_context(ctx2)
            ctx2.close()
            ctx.close()
            browser.close()

        wf_rows = {j["job_id"]: j for j in store.list_jobs(platform="wellfound")}
        self.assertTrue(store.should_skip("801", platform="wellfound"))
        self.assertTrue(store.should_skip("802", platform="wellfound"))
        store.close()

        self.assertEqual(stats.applied, 1)
        self.assertEqual(stats.skipped_unavailable, 2)
        self.assertEqual(stats.failed, 0)
        self.assertEqual(wf_rows["801"]["status"], "SKIPPED_UNAVAILABLE")
        self.assertIn("timezone", wf_rows["801"]["detail"].lower())
        self.assertEqual(wf_rows["802"]["status"], "SKIPPED_UNAVAILABLE")
        self.assertIn("united states", wf_rows["802"]["detail"].lower())
        self.assertEqual(wf_rows["803"]["status"], "APPLIED")
        self.assertEqual(stats_rerun.skipped_seen, 3)
        self.assertEqual(stats_rerun.skipped_unavailable, 0)
        self.assertNotIn("https://wellfound.com/jobs/801-tz-blocked", opened_urls)
        self.assertNotIn("https://wellfound.com/jobs/802-loc-blocked", opened_urls)

    def test_modal_close_or_submit_removal_counts_as_applied_unless_error_shown(self) -> None:
        feed_html = """<!doctype html><html><body>
          <div data-test="JobListing" data-job-id="901">
            <a data-test="JobTitle" href="/jobs/901-modal-closes">Modal Closes Role</a>
            <span data-test="StartupName">QuietClose</span>
          </div>
          <div data-test="JobListing" data-job-id="902">
            <a data-test="JobTitle" href="/jobs/902-btn-removed">Button Removed Role</a>
            <span data-test="StartupName">PostViewCo</span>
          </div>
          <div data-test="JobListing" data-job-id="903">
            <a data-test="JobTitle" href="/jobs/903-modal-error">Modal Error Role</a>
            <span data-test="StartupName">ErrCo</span>
          </div>
          <div data-test="JobListing" data-job-id="904">
            <a data-test="JobTitle" href="/jobs/904-alert-error">Alert Error Role</a>
            <span data-test="StartupName">ToastErrCo</span>
          </div>
        </body></html>"""

        job_901 = """<!doctype html><html><body>
          <button id="applyBtn" data-test="ApplyButton">Apply now</button>
          <div id="modalHost"></div>
          <script>
            document.getElementById('applyBtn').addEventListener('click', () => {
              document.getElementById('modalHost').innerHTML = `
                <div role="dialog" data-test="ApplicationModal">
                  <form id="f"><button type="submit">Send application</button></form>
                </div>`;
              document.getElementById('f').addEventListener('submit', (e) => {
                e.preventDefault();
                document.getElementById('modalHost').innerHTML = '';
              });
            });
          </script>
        </body></html>"""

        job_902 = """<!doctype html><html><body>
          <button id="applyBtn" data-test="ApplyButton">Apply now</button>
          <div id="modalHost"></div>
          <script>
            document.getElementById('applyBtn').addEventListener('click', () => {
              document.getElementById('modalHost').innerHTML = `
                <div role="dialog" data-test="ApplicationModal">
                  <form id="f"><button type="submit">Send application</button></form>
                </div>`;
              document.getElementById('f').addEventListener('submit', (e) => {
                e.preventDefault();
                document.getElementById('modalHost').innerHTML = `
                  <div role="dialog" data-test="ApplicationModal">
                    <p>You can keep browsing similar roles.</p>
                    <button type="button">Close</button>
                  </div>`;
              });
            });
          </script>
        </body></html>"""

        job_903 = """<!doctype html><html><body>
          <button id="applyBtn" data-test="ApplyButton">Apply now</button>
          <div id="modalHost"></div>
          <script>
            document.getElementById('applyBtn').addEventListener('click', () => {
              document.getElementById('modalHost').innerHTML = `
                <div role="dialog" data-test="ApplicationModal">
                  <form id="f">
                    <p id="err"></p>
                    <button type="submit">Send application</button>
                  </form>
                </div>`;
              document.getElementById('f').addEventListener('submit', (e) => {
                e.preventDefault();
                document.getElementById('err').textContent = 'Something went wrong. Please try again.';
              });
            });
          </script>
        </body></html>"""

        job_904 = """<!doctype html><html><body>
          <button id="applyBtn" data-test="ApplyButton">Apply now</button>
          <div id="alertHost"></div>
          <div id="modalHost"></div>
          <script>
            document.getElementById('applyBtn').addEventListener('click', () => {
              document.getElementById('modalHost').innerHTML = `
                <div role="dialog" data-test="ApplicationModal">
                  <form id="f"><button type="submit">Send application</button></form>
                </div>`;
              document.getElementById('f').addEventListener('submit', (e) => {
                e.preventDefault();
                document.getElementById('modalHost').innerHTML = '';
                document.getElementById('alertHost').innerHTML =
                  '<div role="alert">Unable to apply right now.</div>';
              });
            });
          </script>
        </body></html>"""

        routes = {
            WELLFOUND_JOBS_URL: feed_html,
            "https://wellfound.com/jobs/901-modal-closes": job_901,
            "https://wellfound.com/jobs/902-btn-removed": job_902,
            "https://wellfound.com/jobs/903-modal-error": job_903,
            "https://wellfound.com/jobs/904-alert-error": job_904,
        }

        store = JobStore(self.root / "wf_implicit_confirm.db")
        resume = ParsedResume(full_name="Ashutosh", skills=["Python"], raw_text="Ashutosh")
        bot = WellfoundApplyBot(
            resume=resume,
            store=store,
            auth_file=self.root / "wellfound_auth.json",
            pacing=SafetyPacing(min_delay_seconds=0.0, max_delay_seconds=0.0),
            sleep_fn=lambda _: None,
        )

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context()
            ctx.route(
                "**/*",
                lambda route: route.fulfill(
                    status=200,
                    content_type="text/html",
                    body=routes.get(route.request.url, "<html></html>"),
                ),
            )
            stats = bot.run_with_context(ctx)
            ctx.close()
            browser.close()

        wf_rows = {j["job_id"]: j for j in store.list_jobs(platform="wellfound")}
        store.close()

        self.assertEqual(stats.applied, 2)
        self.assertEqual(stats.failed, 2)
        self.assertEqual(wf_rows["901"]["status"], "APPLIED")
        self.assertEqual(wf_rows["902"]["status"], "APPLIED")
        self.assertEqual(wf_rows["903"]["status"], "FAILED")
        self.assertIn("something went wrong", wf_rows["903"]["detail"].lower())
        self.assertEqual(wf_rows["904"]["status"], "FAILED")
        self.assertIn("unable to apply", wf_rows["904"]["detail"].lower())

    def test_selects_relocate_option_and_suggested_location_for_location_prompt(self) -> None:
        feed_html = """<!doctype html><html><body>
          <div data-test="JobListing" data-job-id="951">
            <a data-test="JobTitle" href="/jobs/951-relocate-custom">Navi Mumbai Backend</a>
            <span data-test="StartupName">CustomDropCo</span>
          </div>
          <div data-test="JobListing" data-job-id="952">
            <a data-test="JobTitle" href="/jobs/952-relocate-native">Bengaluru AI Dev</a>
            <span data-test="StartupName">NativeSelectCo</span>
          </div>
          <div data-test="JobListing" data-job-id="953">
            <a data-test="JobTitle" href="/jobs/953-react-select">HSR Layout AI Dev</a>
            <span data-test="StartupName">ReactSelectCo</span>
          </div>
        </body></html>"""

        # Matches live Wellfound markup: offscreen radio input with dotted id + portaled custom dropdown
        job_951 = """<!doctype html><html><head><meta charset="utf-8"></head><body>
          <button id="applyBtn" data-test="ApplyButton">Apply now</button>
          <div id="modalHost"></div>
          <div id="portalHost"></div>
          <script>
            document.getElementById('applyBtn').addEventListener('click', () => {
              document.getElementById('modalHost').innerHTML = `
                <div role="dialog" data-test="ApplicationModal">
                  <form id="locForm">
                    <p>This job does not support the locations on your profile.</p>
                    <p>Update your location preferences</p>
                    <div style="overflow:hidden;position:relative;">
                      <input type="radio" name="qualification.location.action" value="living_in"
                        id="form-input--qualification.location.action--living_in"
                        style="position:fixed;left:-9999px;top:-9999px;" />
                      <label for="form-input--qualification.location.action--living_in">I am currently in…</label>

                      <input type="radio" name="qualification.location.action" value="relocate_to"
                        id="form-input--qualification.location.action--relocate_to"
                        style="position:fixed;left:-9999px;top:-9999px;" />
                      <label for="form-input--qualification.location.action--relocate_to">I can relocate to…</label>
                    </div>
                    <div id="pickerHost"></div>
                    <button id="sendBtn" type="submit" disabled>Send application</button>
                  </form>
                </div>`;

              const reloc = document.getElementById('form-input--qualification.location.action--relocate_to');
              reloc.addEventListener('change', () => {
                document.getElementById('pickerHost').innerHTML =
                  '<div role="combobox" id="locCombo">Please select a location</div>';
                document.getElementById('locCombo').addEventListener('click', () => {
                  document.getElementById('portalHost').innerHTML = `
                    <div role="listbox">
                      <div role="option" id="opt-0">Navi Mumbai</div>
                      <div role="option" id="opt-1">Mumbai</div>
                    </div>`;
                  document.getElementById('opt-0').addEventListener('click', () => {
                    window.__pickedLoc = 'Navi Mumbai';
                    document.getElementById('locCombo').textContent = 'Navi Mumbai';
                    document.getElementById('portalHost').innerHTML = '';
                    document.getElementById('sendBtn').removeAttribute('disabled');
                  });
                });
              });

              document.getElementById('locForm').addEventListener('submit', (e) => {
                e.preventDefault();
                if (reloc.checked && window.__pickedLoc === 'Navi Mumbai') {
                  document.getElementById('modalHost').innerHTML = '';
                }
              });
            });
          </script>
        </body></html>"""

        # Native <select> variant revealed after choosing relocate_to
        job_952 = """<!doctype html><html><head><meta charset="utf-8"></head><body>
          <button id="applyBtn" data-test="ApplyButton">Apply now</button>
          <div id="modalHost"></div>
          <script>
            document.getElementById('applyBtn').addEventListener('click', () => {
              document.getElementById('modalHost').innerHTML = `
                <div role="dialog" data-test="ApplicationModal">
                  <form id="locForm">
                    <p>This job does not support the locations on your profile.</p>
                    <label>
                      <input type="radio" name="qualification.location.action" value="living_in" />
                      I am currently in…
                    </label>
                    <label>
                      <input type="radio" name="qualification.location.action" value="relocate_to" id="reloc2" />
                      I can relocate to…
                    </label>
                    <select id="locSel" style="display:none;">
                      <option value="">Please select a location</option>
                      <option value="bengaluru">Bengaluru</option>
                      <option value="india">India</option>
                    </select>
                    <button id="sendBtn" type="submit" disabled>Send application</button>
                  </form>
                </div>`;

              const reloc = document.getElementById('reloc2');
              const sel = document.getElementById('locSel');
              reloc.addEventListener('change', () => {
                sel.style.display = 'block';
              });
              sel.addEventListener('change', () => {
                if (sel.value === 'bengaluru') {
                  document.getElementById('sendBtn').removeAttribute('disabled');
                }
              });
              document.getElementById('locForm').addEventListener('submit', (e) => {
                e.preventDefault();
                if (reloc.checked && sel.value === 'bengaluru') {
                  document.getElementById('modalHost').innerHTML = '';
                }
              });
            });
          </script>
        </body></html>"""

        # React Select combobox <input type="text"> already visible with no label/placeholder
        # and opening via mousedown on .select__control with aria-controls listbox
        job_953 = """<!doctype html><html><head><meta charset="utf-8"></head><body>
          <button id="applyBtn" data-test="ApplyButton">Apply now</button>
          <div id="modalHost"></div>
          <div id="menuPortal"></div>
          <script>
            document.getElementById('applyBtn').addEventListener('click', () => {
              document.getElementById('modalHost').innerHTML = `
                <div role="dialog" data-test="ApplicationModal">
                  <form id="locForm">
                    <p>This job does not support the locations on your profile.</p>
                    <p>Update your location preferences</p>
                    <label>
                      <input type="radio" name="qualification.location.action" value="living_in"
                        id="form-input--qualification.location.action--living_in" />
                      I am currently in…
                    </label>
                    <label>
                      <input type="radio" name="qualification.location.action" value="relocate_to"
                        id="form-input--qualification.location.action--relocate_to" />
                      I can relocate to…
                    </label>
                    <div class="select__control" id="rsCtrl">
                      <div class="select__placeholder" id="rsPh" style="pointer-events:none;">Please select a location</div>
                      <input id="react-select-2-input" type="text" role="combobox"
                        aria-autocomplete="list" aria-controls="react-select-2-listbox" />
                    </div>
                    <button id="sendBtn" type="submit" disabled>Send application</button>
                  </form>
                </div>`;

              const reloc = document.getElementById('form-input--qualification.location.action--relocate_to');
              const ctrl = document.getElementById('rsCtrl');
              const inp = document.getElementById('react-select-2-input');
              window.__openToggles = 0;
              window.__menuOpen = false;
              ctrl.addEventListener('mousedown', () => {
                window.__openToggles += 1;
                window.__menuOpen = !window.__menuOpen;
                if (!window.__menuOpen) {
                  document.getElementById('menuPortal').innerHTML = '';
                  return;
                }
                document.getElementById('menuPortal').innerHTML = `
                  <div id="react-select-2-listbox">
                    <div class="css-abc-option" id="rsOpt0">HSR Layout</div>
                    <div class="css-abc-option" id="rsOpt1">Bengaluru</div>
                  </div>`;
                document.getElementById('rsOpt0').addEventListener('click', () => {
                  window.__pickedRS = 'HSR Layout';
                  document.getElementById('rsPh').textContent = 'HSR Layout';
                  document.getElementById('menuPortal').innerHTML = '';
                  window.__menuOpen = false;
                  if (reloc.checked) {
                    document.getElementById('sendBtn').removeAttribute('disabled');
                  }
                });
              });
              document.getElementById('locForm').addEventListener('submit', (e) => {
                e.preventDefault();
                if (reloc.checked && window.__pickedRS === 'HSR Layout' && !inp.value && window.__openToggles === 1) {
                  document.getElementById('modalHost').innerHTML = '';
                }
              });
            });
          </script>
        </body></html>"""

        routes = {
            WELLFOUND_JOBS_URL: feed_html,
            "https://wellfound.com/jobs/951-relocate-custom": job_951,
            "https://wellfound.com/jobs/952-relocate-native": job_952,
            "https://wellfound.com/jobs/953-react-select": job_953,
        }

        answer_calls: list[str] = []

        def fail_if_called(q, opts, ftype, meta, hist):
            answer_calls.append(q)
            return ScreeningDecision(answer="unexpected", source="guess", reasoning="should not be called")

        store = JobStore(self.root / "wf_relocate.db")
        resume = ParsedResume(full_name="Ashutosh", skills=["Python"], raw_text="Ashutosh")
        bot = WellfoundApplyBot(
            resume=resume,
            store=store,
            auth_file=self.root / "wellfound_auth.json",
            pacing=SafetyPacing(min_delay_seconds=0.0, max_delay_seconds=0.0),
            answer_fn=fail_if_called,
            sleep_fn=lambda _: None,
        )

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context()
            ctx.route(
                "**/*",
                lambda route: route.fulfill(
                    status=200,
                    content_type="text/html",
                    body=routes.get(route.request.url, "<html></html>"),
                ),
            )
            stats = bot.run_with_context(ctx)
            ctx.close()
            browser.close()

        wf_rows = {j["job_id"]: j for j in store.list_jobs(platform="wellfound")}
        store.close()

        self.assertEqual(answer_calls, [])
        self.assertEqual(stats.applied, 3)
        self.assertEqual(stats.failed, 0)
        self.assertEqual(wf_rows["951"]["status"], "APPLIED")
        self.assertEqual([q["answer"] for q in wf_rows["951"]["qa"]], ["I can relocate to…", "Navi Mumbai"])
        self.assertEqual(wf_rows["952"]["status"], "APPLIED")
        self.assertEqual([q["answer"] for q in wf_rows["952"]["qa"]], ["I can relocate to…", "Bengaluru"])
        self.assertEqual(wf_rows["953"]["status"], "APPLIED")
        self.assertEqual([q["answer"] for q in wf_rows["953"]["qa"]], ["I can relocate to…", "HSR Layout"])

    def test_stops_automatically_on_max_active_applications_limit(self) -> None:
        feed_html = """<!doctype html><html><head><meta charset="utf-8"></head><body>
          <div data-test="JobListing" data-job-id="961">
            <a data-test="JobTitle" href="/jobs/961-limit-after-submit">Limit After Submit</a>
            <span data-test="StartupName">CapCo</span>
          </div>
          <div data-test="JobListing" data-job-id="962">
            <a data-test="JobTitle" href="/jobs/962-should-not-open">Should Not Open</a>
            <span data-test="StartupName">NextCo</span>
          </div>
        </body></html>"""

        job_961 = """<!doctype html><html><head><meta charset="utf-8"></head><body>
          <button id="applyBtn" data-test="ApplyButton">Apply now</button>
          <div id="modalHost"></div>
          <script>
            document.getElementById('applyBtn').addEventListener('click', () => {
              document.getElementById('modalHost').innerHTML = `
                <div role="dialog" data-test="ApplicationModal">
                  <form id="f"><button type="submit">Send application</button></form>
                </div>`;
              document.getElementById('f').addEventListener('submit', (e) => {
                e.preventDefault();
                const msg = document.createElement('p');
                msg.textContent = "You've reached the maximum number of active applications.";
                document.getElementById('f').appendChild(msg);
              });
            });
          </script>
        </body></html>"""

        job_962_pre = """<!doctype html><html><head><meta charset="utf-8"></head><body>
          <button id="applyBtn" data-test="ApplyButton">Apply now</button>
          <div id="modalHost"></div>
          <script>
            document.getElementById('applyBtn').addEventListener('click', () => {
              document.getElementById('modalHost').innerHTML = `
                <div role="dialog" data-test="ApplicationModal">
                  <p>You have reached the maximum number of active applications. Withdraw one to apply.</p>
                  <button type="submit" disabled>Send application</button>
                </div>`;
            });
          </script>
        </body></html>"""

        opened_urls: list[str] = []
        routes = {
            WELLFOUND_JOBS_URL: feed_html,
            "https://wellfound.com/jobs/961-limit-after-submit": job_961,
            "https://wellfound.com/jobs/962-should-not-open": job_962_pre,
        }

        store = JobStore(self.root / "wf_active_limit.db")
        resume = ParsedResume(full_name="Ashutosh", skills=["Python"], raw_text="Ashutosh")
        bot = WellfoundApplyBot(
            resume=resume,
            store=store,
            auth_file=self.root / "wellfound_auth.json",
            pacing=SafetyPacing(min_delay_seconds=0.0, max_delay_seconds=0.0),
            sleep_fn=lambda _: None,
        )

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)

            # Case 1: Limit appears after clicking Send application
            ctx1 = browser.new_context()
            ctx1.route(
                "**/*",
                lambda route: (
                    opened_urls.append(route.request.url),
                    route.fulfill(
                        status=200,
                        content_type="text/html; charset=utf-8",
                        body=routes.get(route.request.url, "<html></html>"),
                    ),
                ),
            )
            stats1 = bot.run_with_context(ctx1)
            ctx1.close()

            # Case 2: Limit appears inside modal before submit with disabled button
            feed_only_962 = """<!doctype html><html><head><meta charset="utf-8"></head><body>
              <div data-test="JobListing" data-job-id="962">
                <a data-test="JobTitle" href="/jobs/962-should-not-open">Disabled Limit</a>
                <span data-test="StartupName">NextCo</span>
              </div>
            </body></html>"""
            ctx2 = browser.new_context()
            ctx2.route(
                "**/*",
                lambda route: route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body=feed_only_962 if route.request.url == WELLFOUND_JOBS_URL else routes.get(route.request.url, "<html></html>"),
                ),
            )
            stats2 = bot.run_with_context(ctx2)
            ctx2.close()
            browser.close()

        wf_rows = store.list_jobs(platform="wellfound")
        store.close()

        self.assertFalse(stats1.blocked)
        self.assertTrue(stats1.session_valid)
        self.assertEqual(stats1.applied, 0)
        self.assertEqual(stats1.failed, 0)
        self.assertEqual(stats1.skipped_unavailable, 0)
        self.assertIn("maximum number of active applications", stats1.stopped_reason.lower())
        self.assertNotIn("https://wellfound.com/jobs/962-should-not-open", opened_urls)

        self.assertFalse(stats2.blocked)
        self.assertTrue(stats2.session_valid)
        self.assertEqual(stats2.skipped_unavailable, 0)
        self.assertIn("maximum number of active applications", stats2.stopped_reason.lower())
        self.assertEqual(wf_rows, [])

    def test_multi_field_required_form_does_not_skip_location_questions_and_retries_missing_required(self) -> None:
        feed_html = """<!doctype html><html><head><meta charset="utf-8"></head><body>
          <div data-test="JobListing" data-job-id="971">
            <a data-test="JobTitle" href="/jobs/971-multi-required">Multi Required Role</a>
            <span data-test="StartupName">AgencyCo</span>
          </div>
        </body></html>"""

        job_971 = """<!doctype html><html><head><meta charset="utf-8"></head><body>
          <button id="applyBtn" data-test="ApplyButton">Apply now</button>
          <div id="modalHost"></div>
          <script>
            document.getElementById('applyBtn').addEventListener('click', () => {
              document.getElementById('modalHost').innerHTML = `
                <div role="dialog" data-test="ApplicationModal">
                  <form id="mfForm" novalidate>
                    <label for="lastName">Last Name*</label>
                    <input id="lastName" name="lastName" type="text" required />

                    <label for="relocSel">Are you willing to relocate for this role?*</label>
                    <select id="relocSel" name="relocSel" required>
                      <option value="">Select an option</option>
                      <option value="yes">Yes</option>
                      <option value="no">No</option>
                    </select>

                    <label for="prefLoc">Preferred office location*</label>
                    <input id="prefLoc" name="prefLoc" type="text" required />

                    <div id="lateHost"></div>
                    <button type="submit">Send application</button>
                  </form>
                </div>`;
              let submitCount = 0;
              document.getElementById('mfForm').addEventListener('submit', (e) => {
                e.preventDefault();
                submitCount += 1;
                const last = document.getElementById('lastName').value.trim();
                const reloc = document.getElementById('relocSel').value.trim();
                const pref = document.getElementById('prefLoc').value.trim();
                if (!last || !reloc || !pref) {
                  return;
                }
                if (submitCount === 1) {
                  // Reveal a required field that was missing on the first submit
                  document.getElementById('lateHost').innerHTML =
                    '<label for="startDate">Earliest start date*</label><input id="startDate" name="startDate" type="text" required aria-invalid="true" />';
                  return;
                }
                const start = (document.getElementById('startDate') || { value: '' }).value.trim();
                if (start) {
                  document.getElementById('modalHost').innerHTML = '';
                }
              });
            });
          </script>
        </body></html>"""

        routes = {
            WELLFOUND_JOBS_URL: feed_html,
            "https://wellfound.com/jobs/971-multi-required": job_971,
        }

        asked: list[str] = []

        def fake_answer(q, opts, ftype, meta, hist):
            asked.append(q)
            ql = q.lower()
            if "last name" in ql:
                return ScreeningDecision(answer="Kumar", source="guess", reasoning="name")
            if "relocate" in ql:
                return ScreeningDecision(answer="Yes", selected_options=["Yes"], source="guess", reasoning="yes")
            if "preferred office location" in ql:
                return ScreeningDecision(answer="Bengaluru", source="guess", reasoning="city")
            if "start date" in ql:
                return ScreeningDecision(answer="Immediately", source="guess", reasoning="ready")
            return ScreeningDecision(answer="Yes", source="guess", reasoning="default")

        store = JobStore(self.root / "wf_multi_req.db")
        resume = ParsedResume(full_name="Ashutosh", skills=["Python"], raw_text="Ashutosh")
        bot = WellfoundApplyBot(
            resume=resume,
            store=store,
            auth_file=self.root / "wellfound_auth.json",
            pacing=SafetyPacing(min_delay_seconds=0.0, max_delay_seconds=0.0),
            answer_fn=fake_answer,
            sleep_fn=lambda _: None,
        )

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context()
            ctx.route(
                "**/*",
                lambda route: route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body=routes.get(route.request.url, "<html></html>"),
                ),
            )
            stats = bot.run_with_context(ctx)
            ctx.close()
            browser.close()

        wf_rows = {j["job_id"]: j for j in store.list_jobs(platform="wellfound")}
        store.close()

        self.assertEqual(stats.applied, 1)
        self.assertEqual(stats.failed, 0)
        self.assertEqual(wf_rows["971"]["status"], "APPLIED")
        self.assertEqual(
            asked,
            [
                "Last Name*",
                "Are you willing to relocate for this role?*",
                "Preferred office location*",
                "Earliest start date*",
            ],
        )
        answers = {q["question"]: q["answer"] for q in wf_rows["971"]["qa"]}
        self.assertNotIn("I can relocate to (location)", answers)
        self.assertEqual(answers["Are you willing to relocate for this role?*"], "Yes")
        self.assertEqual(answers["Earliest start date*"], "Immediately")

    def test_session_expired_and_captcha_block_and_daily_cap(self) -> None:
        store = JobStore(self.root / "wf_guard.db")
        resume = ParsedResume(full_name="Ashutosh", skills=["Python"], raw_text="Ashutosh")

        bot = WellfoundApplyBot(
            resume=resume,
            store=store,
            auth_file=self.root / "wellfound_auth.json",
            pacing=SafetyPacing(min_delay_seconds=0.0, max_delay_seconds=0.0, max_applications_per_day=1),
            sleep_fn=lambda _: None,
        )

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)

            # 1. Session expired redirect to /login
            ctx_login = browser.new_context()
            ctx_login.route(
                "**/*",
                lambda route: route.fulfill(
                    status=200,
                    content_type="text/html",
                    body="<html><body><form action='/login'><input type='password'/><button>Log in</button></form></body></html>",
                )
                if "/login" in route.request.url
                else route.fulfill(
                    status=200,
                    content_type="text/html",
                    body="<html><body><script>window.location.href='https://wellfound.com/login';</script></body></html>",
                ),
            )
            stats_login = bot.run_with_context(ctx_login)
            ctx_login.close()
            self.assertFalse(stats_login.session_valid)
            self.assertIn("expired", stats_login.stopped_reason.lower())

            # 2. DataDome / CAPTCHA block stops immediately
            ctx_block = browser.new_context()
            ctx_block.route(
                "**/*",
                lambda route: route.fulfill(
                    status=200,
                    content_type="text/html",
                    body="<html><head><title>Verification</title></head><body>Please verify you are a human (datadome)</body></html>",
                ),
            )
            stats_block = bot.run_with_context(ctx_block)
            ctx_block.close()
            self.assertTrue(stats_block.blocked)
            self.assertIn("protection screen", stats_block.stopped_reason.lower())

            # 3. Daily cap stops before opening job tab
            store.record(
                platform="wellfound",
                job_id="already-today",
                title="Done",
                company="Co",
                url="https://wellfound.com/jobs/already-today",
                status="APPLIED",
            )
            ctx_cap = browser.new_context()
            ctx_cap.route(
                "**/*",
                lambda route: route.fulfill(
                    status=200,
                    content_type="text/html",
                    body="""<html><body>
                      <div data-test="JobListing" data-job-id="cap-2">
                        <a data-test="JobTitle" href="/jobs/cap-2">Should Skip</a>
                        <span data-test="StartupName">CapCo</span>
                      </div>
                    </body></html>""",
                ),
            )
            stats_cap = bot.run_with_context(ctx_cap)
            ctx_cap.close()
            self.assertEqual(stats_cap.applied, 0)
            self.assertIn("daily safety cap", stats_cap.stopped_reason.lower())

            browser.close()
        store.close()


class MultiPlatformServerApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "state").mkdir(parents=True, exist_ok=True)
        (self.root / ".env").write_text(
            "GEMINI_API_KEY=AIzaSyTestSecretKey9876\nNAUKRI_HEADLESS=false\nWELLFOUND_HEADLESS=false\n",
            encoding="utf-8",
        )
        self.ctx = WebAppContext(project_root=self.root)
        self.client = _InProcessHttpClient(make_handler(self.ctx, static_dir=STATIC_DIR))

    def tearDown(self) -> None:
        self.ctx.shutdown()
        self._tmp.cleanup()

    def test_state_filters_and_per_platform_login_routes(self) -> None:
        with JobStore(self.root / "state" / "app.db") as store:
            store.record(
                platform="naukri",
                job_id="1",
                title="NK Dev",
                company="NKCo",
                url="https://www.naukri.com/1",
                status="APPLIED",
            )
            store.record(
                platform="wellfound",
                job_id="1",
                title="WF Dev",
                company="WFCo",
                url="https://wellfound.com/jobs/1",
                status="APPLIED",
            )

        status, _, payload = self.client.request("GET", "/api/state", params={"platform": "wellfound"})
        self.assertEqual(status, 200)
        assert payload is not None
        self.assertIn("naukri", payload)
        self.assertIn("wellfound", payload)
        self.assertEqual(payload["applied_24h"], 2)
        self.assertEqual(payload["applied_24h_by_platform"], {"naukri": 1, "wellfound": 1})
        self.assertEqual(len(payload["jobs"]), 1)
        self.assertEqual(payload["jobs"][0]["platform"], "wellfound")
        self.assertEqual(payload["counts"]["TOTAL"], 1)

        with patch.object(self.ctx.login_managers["wellfound"], "start_login", return_value=(True, "WF opened")):
            st, _, res = self.client.request("POST", "/api/wellfound/login/start", json_body={})
            self.assertEqual(st, 200)
            assert res is not None
            self.assertTrue(res["ok"])
            self.assertIn("wellfound", res)

        # Missing auth returns missing_platforms listing exact missing sites
        st_miss, _, res_miss = self.client.request(
            "POST",
            "/api/run/start",
            json_body={"mode": "both", "naukri_url": "https://www.naukri.com/python-jobs"},
        )
        self.assertEqual(st_miss, 400)
        assert res_miss is not None
        self.assertEqual(res_miss["missing_platforms"], ["naukri", "wellfound"])

        # Independent headless settings update
        put_st, _, put_res = self.client.request(
            "PUT",
            "/api/settings",
            json_body={"wellfound_headless": True},
        )
        self.assertEqual(put_st, 200)
        assert put_res is not None
        self.assertFalse(put_res["env"]["naukri_headless"])
        self.assertTrue(put_res["env"]["wellfound_headless"])

    def test_both_mode_runs_sequentially_and_handles_daily_cap_vs_block(self) -> None:
        (self.root / "state" / "auth.json").write_text('{"cookies": []}', encoding="utf-8")
        (self.root / "state" / "wellfound_auth.json").write_text('{"cookies": []}', encoding="utf-8")
        (self.root / "state" / "resume.json").write_text(
            json.dumps({"parsed": {"full_name": "Ashutosh", "skills": ["Python"]}}),
            encoding="utf-8",
        )

        call_order: list[str] = []

        def fake_naukri_init(**kwargs):
            m = MagicMock()
            def _run():
                call_order.append("naukri")
                return RunStats(applied=2, stopped_reason="Reached daily safety cap (2/2 in 24h).")
            m.run.side_effect = _run
            m._kwargs = kwargs
            return m

        def fake_wf_init(**kwargs):
            m = MagicMock()
            def _run():
                call_order.append("wellfound")
                return RunStats(applied=3, stopped_reason="Finished Wellfound feed.")
            m.run.side_effect = _run
            m._kwargs = kwargs
            return m

        with (
            patch("src.server.NaukriApplyBot", side_effect=fake_naukri_init) as nk_cls,
            patch("src.server.WellfoundApplyBot", side_effect=fake_wf_init) as wf_cls,
        ):
            st, _, data = self.client.request(
                "POST",
                "/api/run/start",
                json_body={
                    "mode": "both",
                    "naukri_url": "https://www.naukri.com/python-jobs",
                    "naukri": {"min_delay_seconds": 2, "max_delay_seconds": 4, "max_pages": 3, "headless": False},
                    "wellfound": {"min_delay_seconds": 0, "max_delay_seconds": 0, "max_pages": 5, "headless": True},
                },
            )
            self.assertEqual(st, 200)
            assert self.ctx.runner._thread is not None
            self.ctx.runner._thread.join(timeout=5.0)

            self.assertEqual(call_order, ["naukri", "wellfound"])
            self.assertEqual(nk_cls.call_args.kwargs["pacing"].max_pages, 3)
            self.assertFalse(nk_cls.call_args.kwargs["pacing"].headless)
            self.assertEqual(wf_cls.call_args.kwargs["pacing"].max_pages, 5)
            self.assertTrue(wf_cls.call_args.kwargs["pacing"].headless)

        run_state = self.ctx.runner.get_status()
        self.assertEqual(run_state["stats"]["applied"], 5)
        self.assertIn("Naukri: Applied 2", run_state["message"])
        self.assertIn("Wellfound: Applied 3", run_state["message"])

        # Hard block on Naukri skips Wellfound in both mode
        call_order.clear()
        with (
            patch("src.server.NaukriApplyBot") as nk_cls2,
            patch("src.server.WellfoundApplyBot") as wf_cls2,
        ):
            nk_cls2.return_value.run.side_effect = lambda: (
                call_order.append("naukri")
                or RunStats(blocked=True, stopped_reason="Naukri showed a protection screen.")
            )
            st2, _, _ = self.client.request(
                "POST",
                "/api/run/start",
                json_body={"mode": "both", "naukri_url": "https://www.naukri.com/python-jobs"},
            )
            self.assertEqual(st2, 200)
            assert self.ctx.runner._thread is not None
            self.ctx.runner._thread.join(timeout=5.0)
            self.assertEqual(call_order, ["naukri"])
            wf_cls2.assert_not_called()
        self.assertEqual(self.ctx.runner.get_status()["phase"], "error")
        self.assertIn("Skipped", self.ctx.runner.get_status()["message"])


if __name__ == "__main__":
    unittest.main()
