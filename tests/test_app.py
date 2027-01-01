"""Comprehensive tests for store, gemini_ai, naukri_bot, and HTTP server."""

from __future__ import annotations

import base64
import http.client
import io
import json
import os
import re
import socket
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import urlencode

from src.bot_common import RunStats
from src.gemini_ai import (
    ParsedResume,
    ScreeningDecision,
    answer_screening_question,
    parse_resume_input,
)
from src.naukri_bot import (
    MIN_SAFE_DELAY_FLOOR,
    JobCard,
    NaukriApplyBot,
    SafetyPacing,
    is_external_url,
    normalize_naukri_url,
)
from src.server import (
    FRONTEND_NOT_BUILT,
    MAX_RESUME_BYTES,
    STATIC_DIR,
    WebAppContext,
    make_handler,
)
from src.store import (
    JobStore,
    clear_resume_cache,
    load_resume_cache,
    mask_secret,
    read_env_settings,
    save_env_settings,
    save_resume_cache,
)


def _make_docx_bytes(text: str) -> bytes:
    buf = io.BytesIO()
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body>"
        "</w:document>"
    )
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", doc_xml)
    return buf.getvalue()


class _DummyServer:
    server_name = "127.0.0.1"
    server_port = 8000


class _InProcessHttpClient:
    def __init__(self, handler_cls: type) -> None:
        self.handler_cls = handler_cls

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> tuple[int, str, dict[str, Any] | None]:
        target = f"{path}?{urlencode(params)}" if params else path
        body_bytes = b""
        headers = ["Host: 127.0.0.1:8000", "Connection: close"]
        if json_body is not None:
            body_bytes = json.dumps(json_body).encode("utf-8")
            headers.append("Content-Type: application/json")
            headers.append(f"Content-Length: {len(body_bytes)}")

        raw_req = (
            f"{method} {target} HTTP/1.1\r\n" + "\r\n".join(headers) + "\r\n\r\n"
        ).encode("utf-8") + body_bytes

        client_sock, server_sock = socket.socketpair()
        errors: list[BaseException] = []

        def _serve() -> None:
            try:
                self.handler_cls(server_sock, ("127.0.0.1", 0), _DummyServer())
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                try:
                    server_sock.close()
                except OSError:
                    pass

        thread = threading.Thread(target=_serve, daemon=True)
        thread.start()
        try:
            client_sock.sendall(raw_req)
            resp = http.client.HTTPResponse(client_sock)
            resp.begin()
            raw_body = resp.read().decode("utf-8")
            status = resp.status
        finally:
            client_sock.close()
            thread.join(timeout=5.0)

        if errors:
            raise errors[0]

        parsed = json.loads(raw_body) if raw_body.startswith("{") else None
        return status, raw_body, parsed


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_job_store_skip_rules_qa_and_24h_count(self) -> None:
        with JobStore(self.root / "state" / "app.db") as store:
            store.record(
                job_id="j1",
                title="Full Stack Dev",
                company="Acme",
                url="https://www.naukri.com/j1",
                status="APPLIED",
                detail="Applied (1 Q&A)",
                qa=[{"question": "Notice period?", "answer": "15 Days", "source": "guess"}],
            )
            store.record(
                job_id="j2",
                title="Backend Dev",
                company="ExtCo",
                url="https://www.naukri.com/j2",
                status="SKIPPED_EXTERNAL",
                detail="Company site",
            )
            store.record(
                job_id="j3",
                title="Retryable Dev",
                company="ErrCo",
                url="https://www.naukri.com/j3",
                status="FAILED",
                detail="Timeout",
            )

            self.assertTrue(store.should_skip("j1"))
            self.assertTrue(store.should_skip("j2"))
            self.assertFalse(store.should_skip("j3"))
            self.assertEqual(store.count_applied_last_24h(), 1)

            applied = store.list_jobs(status="APPLIED")
            self.assertEqual(len(applied), 1)
            self.assertEqual(applied[0]["qa"][0]["answer"], "15 Days")

            counts = store.get_counts()
            self.assertEqual(counts["TOTAL"], 3)
            self.assertEqual(store.clear_jobs("FAILED"), 1)
            self.assertFalse(store.should_skip("j3"))

    def test_guesses_are_collected_cleaned_and_survive_clearing_history(self) -> None:
        def guess(question: str, answer: str, source: str = "guess") -> dict[str, str]:
            return {"question": question, "answer": answer, "source": source}

        greeting = (
            "Hi Ashutosh, thank you for showing interest. Kindly answer all the recruiter's "
            "questions to successfully apply for the job."
        )
        first = [
            guess("Notice Period *", "30 days"),
            guess("Years of Python?", "3", source="resume"),
            guess(greeting, "Okay"),
            guess(f"{greeting}\nPreferred location?", "Noida"),
            guess("customQuestionAnswers[413432][jobListingQuestionOptionId]", "Yes"),
            guess("text", "Yes"),
            guess("I can relocate to (location)", "Worli"),
        ]
        db_path = self.root / "guesses.db"
        job = {"title": "Dev", "company": "Co", "url": "https://x.test", "status": "APPLIED"}
        with JobStore(db_path) as store:
            store.record(job_id="1", qa=first, **job)
            # Simulate a database from before guesses were collected.
            store._conn.execute("DROP TABLE guessed_questions")
            store._conn.commit()

        with JobStore(db_path) as store:
            store.record(
                job_id="2", platform="wellfound", qa=[guess("notice period?", "15 days")], **job
            )
            store.clear_jobs()
        with JobStore(db_path) as store:
            guesses = store.list_guesses([])
            self.assertEqual(
                [(g["question"], g["answer"], g["platform"], g["times_asked"]) for g in guesses],
                [
                    ("notice period?", "15 days", "wellfound", 2),
                    ("Preferred location?", "Noida", "naukri", 1),
                ],
            )
            hidden = store.list_guesses([{"question": "Notice period", "answer": "60 days"}])
            self.assertEqual([g["question"] for g in hidden], ["Preferred location?"])

    def test_env_settings_and_resume_cache(self) -> None:
        clean = {k: v for k, v in os.environ.items() if k not in {"GEMINI_API_KEY", "GEMINI_MODEL", "HEADLESS"}}
        with patch.dict(os.environ, clean, clear=True):
            save_env_settings(
                {"GEMINI_API_KEY": "AIzaSySecret123456", "HEADLESS": False},
                project_root=self.root,
            )
            # Blank secret keeps existing key
            env = save_env_settings({"GEMINI_API_KEY": "", "GEMINI_MODEL": "gemini-3.5-flash-lite"}, project_root=self.root)
            self.assertEqual(env.gemini_api_key, "AIzaSySecret123456")
            self.assertEqual(mask_secret(env.gemini_api_key), "AIza••••3456")
            self.assertFalse(env.headless)
            loaded = read_env_settings(self.root)
            self.assertEqual(loaded.gemini_model, "gemini-3.5-flash-lite")

        save_resume_cache({"full_name": "Ashutosh", "skills": ["Python"]}, filename="cv.pdf", project_root=self.root)
        cached = load_resume_cache(self.root)
        assert cached is not None
        self.assertEqual(cached["parsed"]["full_name"], "Ashutosh")
        clear_resume_cache(self.root)
        self.assertIsNone(load_resume_cache(self.root))


class GeminiAITests(unittest.TestCase):
    def test_parse_resume_docx_and_pdf_and_fallback(self) -> None:
        expected = ParsedResume(
            full_name="Ashutosh",
            current_role="Full Stack Developer",
            total_experience_years=2.0,
            skills=["Python", "React", "FastAPI"],
            summary="Full stack engineer with 2 years of experience.",
            raw_text="Ashutosh Full Stack Developer Python React",
        )

        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = [
            RuntimeError("404 NOT_FOUND: model not found"),
            SimpleNamespace(parsed=expected, text=expected.model_dump_json()),
        ]

        import src.gemini_ai as mod

        prev = mod._cached_working_model
        mod._cached_working_model = None
        try:
            parsed_docx = parse_resume_input(
                file_bytes=_make_docx_bytes("Ashutosh Python React Developer 2 years"),
                filename="resume.docx",
                client=fake_client,
            )
            self.assertEqual(parsed_docx.full_name, "Ashutosh")
            self.assertEqual(fake_client.models.generate_content.call_count, 2)

            fake_client.models.generate_content.side_effect = None
            fake_client.models.generate_content.return_value = SimpleNamespace(
                parsed=expected, text=expected.model_dump_json()
            )
            parsed_pdf = parse_resume_input(
                file_bytes=b"%PDF-1.4 mock pdf bytes",
                filename="resume.pdf",
                mime_type="application/pdf",
                client=fake_client,
            )
            self.assertEqual(parsed_pdf.total_experience_years, 2.0)
        finally:
            mod._cached_working_model = prev

    def test_answer_screening_question_resume_guess_and_field_types(self) -> None:
        resume = ParsedResume(
            full_name="Ashutosh",
            total_experience_years=2.0,
            skills=["Python", "TypeScript", "React"],
            summary="Full stack developer with 2 years experience.",
            raw_text="Ashutosh, 2 years Python TypeScript React",
        )

        # Numeric field strips text units
        fake_client = MagicMock()
        fake_client.models.generate_content.return_value = SimpleNamespace(
            parsed=ScreeningDecision(
                answer="2 years",
                selected_options=[],
                source="resume",
                reasoning="Resume mentions 2 years experience.",
            ),
            text="",
        )
        num_dec = answer_screening_question(
            question="Years of Python experience?",
            options=None,
            field_type="number",
            resume=resume,
            client=fake_client,
        )
        self.assertEqual(num_dec.answer, "2")
        self.assertEqual(num_dec.source, "resume")

        # A plain text box drops the unit only when the question already names that unit
        for question, answer, expected in (
            ("Please enter your notice period in days", "15 Days", "15"),
            ("How many years of Python experience do you have?", "2 years", "2"),
            ("Please enter your notice period in days", "2 months", "2 months"),
            ("What is your notice period?", "15 Days", "15 Days"),
        ):
            fake_client.models.generate_content.return_value = SimpleNamespace(
                parsed=ScreeningDecision(answer=answer, source="guess"), text=""
            )
            text_dec = answer_screening_question(
                question=question, options=None, field_type="text", resume=resume, client=fake_client
            )
            self.assertEqual(text_dec.answer, expected, question)

        # Out-of-resume radio option matches verbatim and marks guess
        fake_client.models.generate_content.return_value = SimpleNamespace(
            parsed=ScreeningDecision(
                answer="15 days",
                selected_options=["15 days"],
                source="guess",
                reasoning="Reasonable notice period guess.",
            ),
            text="",
        )
        radio_dec = answer_screening_question(
            question="What is your notice period?",
            options=["Immediate", "15 Days", "30 Days"],
            field_type="radio",
            resume=resume,
            client=fake_client,
        )
        self.assertEqual(radio_dec.answer, "15 Days")
        self.assertEqual(radio_dec.selected_options, ["15 Days"])
        self.assertEqual(radio_dec.source, "guess")

        # Checkbox multi-select
        fake_client.models.generate_content.return_value = SimpleNamespace(
            parsed=ScreeningDecision(
                answer="Python, React",
                selected_options=["python", "react"],
                source="resume",
                reasoning="Both listed in skills.",
            ),
            text="",
        )
        cb_dec = answer_screening_question(
            question="Select skills you know",
            options=["Python", "Java", "React"],
            field_type="checkbox",
            resume=resume,
            client=fake_client,
        )
        self.assertEqual(cb_dec.selected_options, ["Python", "React"])


class NaukriBotTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_url_validation_and_safety_floor(self) -> None:
        self.assertEqual(
            normalize_naukri_url("www.naukri.com/python-jobs?k=python"),
            "https://www.naukri.com/python-jobs?k=python",
        )
        self.assertEqual(
            normalize_naukri_url("[jobs](https://www.naukri.com/remote-jobs)"),
            "https://www.naukri.com/remote-jobs",
        )
        with self.assertRaises(ValueError):
            normalize_naukri_url("https://www.indeed.com/jobs?q=python")

        self.assertTrue(is_external_url("https://boards.greenhouse.io/company/123"))
        self.assertFalse(is_external_url("https://www.naukri.com/job-listings-123"))

        self.assertEqual(MIN_SAFE_DELAY_FLOOR, 2.0)
        pacing = SafetyPacing(min_delay_seconds=0.2, max_delay_seconds=1.0, enforce_safety_floor=True).normalized()
        self.assertEqual(pacing.min_delay_seconds, MIN_SAFE_DELAY_FLOOR)
        self.assertEqual(pacing.max_delay_seconds, MIN_SAFE_DELAY_FLOOR)

        fast_pacing = SafetyPacing(min_delay_seconds=3.0, max_delay_seconds=5.0, enforce_safety_floor=True).normalized()
        self.assertEqual(fast_pacing.min_delay_seconds, 3.0)
        self.assertEqual(fast_pacing.max_delay_seconds, 5.0)

        unlimited = SafetyPacing(max_applications_per_day=0, max_pages=0).normalized()
        self.assertEqual(unlimited.max_applications_per_day, 0)
        self.assertEqual(unlimited.max_pages, 0)

        large = SafetyPacing(max_applications_per_day=500, max_pages=200).normalized()
        self.assertEqual(large.max_applications_per_day, 500)
        self.assertEqual(large.max_pages, 200)

    def test_bot_paginates_skips_external_and_answers_sidepanel(self) -> None:
        store = JobStore(self.root / "app.db")
        store.record(
            job_id="seen-1",
            title="Already Done",
            company="OldCo",
            url="https://www.naukri.com/seen-1",
            status="APPLIED",
        )

        resume = ParsedResume(full_name="Ashutosh", skills=["Python"], raw_text="Ashutosh Python")
        answers_called: list[str] = []

        def fake_answer(q: str, opts: list[str] | None, ftype: str, meta: dict, hist: list) -> ScreeningDecision:
            answers_called.append(q)
            return ScreeningDecision(
                answer="15 Days" if opts else "2",
                selected_options=["15 Days"] if opts else [],
                source="guess" if opts else "resume",
                reasoning="Test answer",
            )

        bot = NaukriApplyBot(
            search_url="https://www.naukri.com/python-jobs",
            resume=resume,
            store=store,
            auth_file=self.root / "auth.json",
            pacing=SafetyPacing(min_delay_seconds=0.0, max_delay_seconds=0.0, enforce_safety_floor=False),
            answer_fn=fake_answer,
            sleep_fn=lambda _: None,
        )

        page1_cards = [
            JobCard("seen-1", "Already Done", "OldCo", "", "", "", "https://www.naukri.com/seen-1"),
            JobCard("ext-1", "External Role", "ExtCo", "", "", "", "https://www.naukri.com/ext-1"),
            JobCard("ext-popup", "Popup Role", "PopCo", "", "", "", "https://www.naukri.com/ext-popup"),
        ]
        page2_cards = [
            JobCard("int-1", "Internal Role", "GoodCo", "2 Yrs", "8 LPA", "Remote", "https://www.naukri.com/int-1"),
        ]

        mock_context = MagicMock()
        search_page = MagicMock()
        ext_page = MagicMock()
        ext_page.url = "https://www.naukri.com/ext-1"
        popup_job_page = MagicMock()
        popup_job_page.url = "https://www.naukri.com/ext-popup"
        new_external_tab = MagicMock()
        new_external_tab.url = "https://company.careers/apply"
        int_page = MagicMock()
        int_page.url = "https://www.naukri.com/int-1"

        mock_context.new_page.side_effect = [search_page, ext_page, popup_job_page, int_page]

        # Simulate context.pages before vs after Apply clicks (ext_page skips before click)
        pages_sequence = [
            [search_page, popup_job_page],  # before click on popup_job_page
            [search_page, popup_job_page, new_external_tab],  # after click on popup_job_page
            [search_page, int_page],  # before click on int_page
            [search_page, int_page],  # after click on int_page (no popup)
        ]
        type(mock_context).pages = property(lambda _self: pages_sequence.pop(0) if pages_sequence else [search_page])

        with (
            patch.object(bot, "validate_session", return_value=True),
            patch.object(bot, "_open_search_url", return_value=True),
            patch.object(bot, "extract_cards_from_current_page", side_effect=[page1_cards, page2_cards]),
            patch.object(bot, "_advance_to_next_page", side_effect=[True, False]),
            patch.object(
                bot,
                "_inspect_apply_button",
                side_effect=[
                    ("EXTERNAL", MagicMock()),
                    ("INTERNAL", MagicMock()),
                    ("INTERNAL", MagicMock()),
                ],
            ),
            patch.object(
                bot,
                "_handle_apply_drawer",
                return_value=(
                    True,
                    [{"question": "Notice period?", "answer": "15 Days", "source": "guess"}],
                    None,
                ),
            ),
        ):
            stats = bot.run_with_context(mock_context)

        self.assertEqual(stats.pages_visited, 2)
        self.assertEqual(stats.skipped_seen, 1)
        self.assertEqual(stats.skipped_external, 2)
        self.assertEqual(stats.applied, 1)
        new_external_tab.close.assert_called_once()

        rows = {r["job_id"]: r for r in store.list_jobs()}
        self.assertEqual(rows["ext-1"]["status"], "SKIPPED_EXTERNAL")
        self.assertEqual(rows["ext-popup"]["status"], "SKIPPED_EXTERNAL")
        self.assertEqual(rows["int-1"]["status"], "APPLIED")
        self.assertEqual(rows["int-1"]["qa"][0]["answer"], "15 Days")
        store.close()

    def test_bot_stops_on_waf_block_and_daily_cap(self) -> None:
        store = JobStore(self.root / "app_cap.db")
        store.record(
            job_id="today-1",
            title="Already Applied Today",
            company="Co",
            url="https://www.naukri.com/today-1",
            status="APPLIED",
        )
        resume = ParsedResume(full_name="Ashutosh", skills=["Python"], raw_text="Ashutosh")
        bot = NaukriApplyBot(
            search_url="https://www.naukri.com/python-jobs",
            resume=resume,
            store=store,
            auth_file=self.root / "auth.json",
            pacing=SafetyPacing(
                min_delay_seconds=0.0,
                max_delay_seconds=0.0,
                max_applications_per_day=1,
                enforce_safety_floor=False,
            ),
            sleep_fn=lambda _: None,
        )
        mock_context = MagicMock()
        mock_context.new_page.return_value = MagicMock()
        with (
            patch.object(bot, "validate_session", return_value=True),
            patch.object(bot, "_open_search_url", return_value=True),
            patch.object(
                bot,
                "extract_cards_from_current_page",
                return_value=[JobCard("new-1", "Dev", "Co", "", "", "", "https://www.naukri.com/new-1")],
            ),
        ):
            stats = bot.run_with_context(mock_context)
        self.assertIn("daily safety cap", stats.stopped_reason.lower())
        self.assertEqual(stats.applied, 0)

        # Now test immediate WAF block halt
        blocked_page = MagicMock()
        blocked_page.title.return_value = "Access Denied"
        blocked_page.locator.return_value.inner_text.return_value = "Access Denied"
        waf_stats = RunStats()
        self.assertFalse(bot.validate_session(blocked_page, waf_stats))
        self.assertTrue(waf_stats.blocked)
        store.close()

    def test_bot_handles_direct_apply_and_no_question_sidepanel(self) -> None:
        from playwright.sync_api import sync_playwright

        search_url = "https://www.naukri.com/full-stack-developer-jobs?k=full%20stack%20developer"
        search_html = """<!doctype html><html><body>
          <article class="jobTuple" data-job-id="141226021391">
            <a class="title" href="/job-listings-it-full-stack-141226021391">IT Full Stack Developer</a>
            <a class="comp-name">Orient Exchange</a>
          </article>
          <article class="jobTuple" data-job-id="141226021392">
            <a class="title" href="/job-listings-backend-dev-141226021392">Backend Developer</a>
            <a class="comp-name">InPlace Co</a>
          </article>
          <article class="jobTuple" data-job-id="141226021393">
            <a class="title" href="/job-listings-sidepanel-noq-141226021393">Sidepanel Direct Role</a>
            <a class="comp-name">NoQ Sidepanel Co</a>
          </article>
          <article class="jobTuple" data-job-id="141226021394">
            <a class="title" href="/job-listings-sidepanel-slow-141226021394">Slow Sidepanel Direct</a>
            <a class="comp-name">SlowSidepanel Co</a>
          </article>
          <article class="jobTuple" data-job-id="141226021395">
            <a class="title" href="/job-listings-sidepanel-qa-141226021395">Radio QA Role</a>
            <a class="comp-name">QACo</a>
          </article>
          <article class="jobTuple" data-job-id="141226021396">
            <a class="title" href="/job-listings-sidepanel-chips-141226021396">Chips QA Role</a>
            <a class="comp-name">ChipsCo</a>
          </article>
          <article class="jobTuple" data-job-id="141226021397">
            <a class="title" href="/job-listings-already-applied-141226021397">Already Applied Role</a>
            <a class="comp-name">DoneCo</a>
          </article>
          <article class="jobTuple" data-job-id="141226021398">
            <a class="title" href="/job-listings-sidepanel-stay-confirm-141226021398">Stay Open Confirm Role</a>
            <a class="comp-name">StayConfirmCo</a>
          </article>
          <article class="jobTuple" data-job-id="141226021399">
            <a class="title" href="/job-listings-genuinely-broken-141226021399">Broken Apply Role</a>
            <a class="comp-name">BrokenCo</a>
          </article>
        </body></html>"""

        acp_html = """<!doctype html><html><head><title>Apply Confirmation</title></head><body>
          <div class="acp-container"><div class="acp-header-container"><div class="header-content">
            <div class="applied-job-content">
              <div class="job-title-text">Applied to "<span class="job-title">IT Full Stack Developer</span>"</div>
            </div>
          </div></div></div>
        </body></html>"""

        routes = {
            "https://www.naukri.com/mnjuser/homepage": "<html><body>Homepage</body></html>",
            search_url: search_html,
            "https://www.naukri.com/job-listings-it-full-stack-141226021391": """<!doctype html><html><body>
              <div class="styles_jhc__apply-button-container__5Bqnb">
                <button id="apply-button" class="styles_apply-button__uJI3A apply-button">Apply</button>
              </div>
              <script>
                document.getElementById('apply-button').addEventListener('click', () => {
                  setTimeout(() => {
                    window.location.href = 'https://www.naukri.com/myapply/showAcp?jquery=1&file=141226021391&multiApplyResp=%7B%22141226021391%22%3A200%7D';
                  }, 300);
                });
              </script></body></html>""",
            "https://www.naukri.com/job-listings-backend-dev-141226021392": """<!doctype html><html><body>
              <div class="styles_jhc__apply-button-container__5Bqnb">
                <button id="apply-button" class="styles_apply-button__uJI3A apply-button">Apply</button>
              </div>
              <script>
                document.getElementById('apply-button').addEventListener('click', () => {
                  setTimeout(() => {
                    document.querySelector('.styles_jhc__apply-button-container__5Bqnb').innerHTML =
                      '<span id="already-applied" class="styles_already-applied__4KDhw already-applied">Applied</span>';
                  }, 300);
                });
              </script></body></html>""",
            "https://www.naukri.com/job-listings-sidepanel-noq-141226021393": """<!doctype html><html><body>
              <style>.d-none{display:none;}.visibility-hidden{visibility:hidden;}.chatbot_rightHide{transform:translateX(100%);}</style>
              <div class="styles_jhc__apply-button-container__5Bqnb">
                <button id="apply-button" class="styles_apply-button__uJI3A apply-button">Apply</button>
              </div>
              <div id="chatbot-container">
                <div id="Drawer" class="chatbot_Drawer chatbot_Hidden" style="display:none;width:472px;height:600px;">
                  <div class="chatbot_MessageContainer"><ul class="list" id="chatList"></ul>
                    <div class="d-none chatbot_SendMessageContainer"><div class="textArea" contenteditable="true"></div></div>
                  </div>
                  <div class="sendMsgbtn_container visibility-hidden"><div class="send disabled"><div class="sendMsg">Save</div></div></div>
                </div>
              </div>
              <script>
                document.getElementById('apply-button').addEventListener('click', () => {
                  setTimeout(() => {
                    const d = document.getElementById('Drawer');
                    d.style.display = 'block';
                    d.classList.remove('chatbot_Hidden');
                    d.classList.add('chatbot_right');
                    document.getElementById('chatList').innerHTML =
                      '<li class="chatbot_ListItem botItem"><div class="botMsg"><span>Thank you for applying. Processing your application...</span></div></li>';
                    setTimeout(() => {
                      d.classList.remove('chatbot_right');
                      d.classList.add('chatbot_rightHide');
                      document.querySelector('.styles_jhc__apply-button-container__5Bqnb').innerHTML =
                        '<span id="already-applied" class="styles_already-applied__4KDhw already-applied">Applied</span>';
                    }, 1500);
                  }, 250);
                });
              </script></body></html>""",
            "https://www.naukri.com/job-listings-sidepanel-slow-141226021394": """<!doctype html><html><body>
              <div class="styles_jhc__apply-button-container__5Bqnb">
                <button id="apply-button" class="styles_apply-button__uJI3A apply-button">Apply</button>
              </div>
              <div id="chatbot-container"></div>
              <script>
                document.getElementById('apply-button').addEventListener('click', () => {
                  setTimeout(() => {
                    document.getElementById('chatbot-container').innerHTML =
                      '<div class="chatbot_Drawer chatbot_right" style="width:472px;height:600px;"><div class="chatbot_MessageContainer"><ul class="list"><li class="botItem loader"><div class="botMsg"><span>Loading</span></div></li></ul></div></div>';
                    setTimeout(() => {
                      window.location.href = 'https://www.naukri.com/myapply/showAcp?jquery=1&file=141226021394&multiApplyResp=%7B%22141226021394%22%3A200%7D';
                    }, 1600);
                  }, 300);
                });
              </script></body></html>""",
            "https://www.naukri.com/job-listings-sidepanel-qa-141226021395": """<!doctype html><html><body>
              <style>
                .singleselect-radiobutton-container [type=radio]:checked,
                .singleselect-radiobutton-container [type=radio]:not(:checked){position:absolute;left:-9999px;opacity:0;}
                .ssrc__radio-btn-container{padding:10px 10px 10px 160px;border:1px solid #ccc;position:relative;}
                .ssrc__label{display:inline-block;}
                .send.disabled{opacity:0.3;pointer-events:none;}
              </style>
              <div class="styles_jhc__apply-button-container__5Bqnb">
                <button id="apply-button" class="styles_apply-button__uJI3A apply-button">Apply</button>
              </div>
              <div id="chatbot-container"></div>
              <script>
                document.getElementById('apply-button').addEventListener('click', () => {
                  setTimeout(() => {
                    document.getElementById('chatbot-container').innerHTML = `
                      <div class="chatbot_Drawer chatbot_right" style="width:472px;height:600px;">
                        <div class="chatbot_MessageContainer">
                          <ul class="list"><li class="chatbot_ListItem botItem"><div class="botMsg"><span>What is your notice period?</span></div></li></ul>
                          <div class="singleselect-radiobutton singleselect-radiobutton-container">
                            <div class="ssrc__radio-btn-container">
                              <input type="radio" id="Immediate" name="radio-button" value="Immediate">
                              <label for="Immediate" class="ssrc__label">Immediate</label>
                            </div>
                            <div class="ssrc__radio-btn-container">
                              <input type="radio" id="15 Days" name="radio-button" value="15 Days">
                              <label for="15 Days" class="ssrc__label">15 Days</label>
                            </div>
                          </div>
                        </div>
                        <div class="sendMsgbtn_container">
                          <div id="sendMsg_1" class="send disabled"><div class="sendMsg" tabindex="0">Save</div></div>
                        </div>
                      </div>`;
                    document.querySelectorAll('input[type=radio]').forEach(r => {
                      r.addEventListener('change', () => document.getElementById('sendMsg_1').classList.remove('disabled'));
                    });
                    document.querySelector('.sendMsg').addEventListener('click', () => {
                      if (document.getElementById('sendMsg_1').classList.contains('disabled')) return;
                      window.location.href = 'https://www.naukri.com/myapply/showAcp?jquery=1&file=141226021395&multiApplyResp=%7B%22141226021395%22%3A200%7D';
                    });
                  }, 250);
                });
              </script></body></html>""",
            "https://www.naukri.com/job-listings-sidepanel-chips-141226021396": """<!doctype html><html><body>
              <style>.d-none{display:none;}.visibility-hidden{visibility:hidden;}</style>
              <div class="styles_jhc__apply-button-container__5Bqnb">
                <button id="apply-button" class="styles_apply-button__uJI3A apply-button">Apply</button>
              </div>
              <div id="chatbot-container"></div>
              <script>
                document.getElementById('apply-button').addEventListener('click', () => {
                  setTimeout(() => {
                    document.getElementById('chatbot-container').innerHTML = `
                      <div class="chatbot_Drawer chatbot_right" style="width:472px;height:600px;">
                        <div class="chatbot_MessageContainer">
                          <ul class="list"><li class="chatbot_ListItem botItem"><div class="botMsg"><span>Are you willing to relocate to Bengaluru?</span></div></li></ul>
                          <div class="chatbot_Chips chatbot_ChipsInRow">
                            <div id="chip_yes" class="chatbot_Chip chipInRow chipItem"><span>Yes</span></div>
                            <div id="chip_no" class="chatbot_Chip chipInRow chipItem"><span>No</span></div>
                          </div>
                          <div class="d-none chatbot_SendMessageContainer"><div class="textArea" contenteditable="true"></div></div>
                        </div>
                        <div class="sendMsgbtn_container visibility-hidden"><div class="send disabled"><div class="sendMsg">Save</div></div></div>
                      </div>`;
                    document.getElementById('chip_yes').addEventListener('click', () => {
                      window.location.href = 'https://www.naukri.com/myapply/showAcp?jquery=1&file=141226021396&multiApplyResp=%7B%22141226021396%22%3A200%7D';
                    });
                  }, 250);
                });
              </script></body></html>""",
            "https://www.naukri.com/job-listings-already-applied-141226021397": """<!doctype html><html><body>
              <div class="styles_jhc__apply-button-container__5Bqnb">
                <span id="already-applied" class="styles_already-applied__4KDhw already-applied">Applied</span>
              </div></body></html>""",
            "https://www.naukri.com/job-listings-sidepanel-stay-confirm-141226021398": """<!doctype html><html><body>
              <div class="styles_jhc__apply-button-container__5Bqnb">
                <button id="apply-button" class="styles_apply-button__uJI3A apply-button">Apply</button>
              </div>
              <div id="chatbot-container"></div>
              <script>
                document.getElementById('apply-button').addEventListener('click', () => {
                  setTimeout(() => {
                    document.getElementById('chatbot-container').innerHTML = `
                      <div class="chatbot_Drawer chatbot_right" style="width:472px;height:600px;">
                        <div class="chatbot_MessageContainer">
                          <ul class="list" id="list8"><li class="chatbot_ListItem botItem"><div class="botMsg"><span>Years of Python experience?</span></div></li></ul>
                          <div class="chatbot_SendMessageContainer"><div id="userInput_8" class="textArea" contenteditable="true"></div></div>
                        </div>
                        <div class="sendMsgbtn_container"><div id="sendMsg_8" class="send"><div class="sendMsg">Save</div></div></div>
                      </div>`;
                    document.querySelector('#sendMsg_8 .sendMsg').addEventListener('click', () => {
                      const val = document.getElementById('userInput_8').innerText.trim();
                      if (!val) return;
                      document.getElementById('list8').innerHTML +=
                        '<li class="chatbot_ListItem userItem"><div class="userMsg">' + val + '</div></li>' +
                        '<li class="chatbot_ListItem botItem"><div class="botMsg"><span>You have applied to this job.</span></div></li>';
                      document.querySelector('.chatbot_SendMessageContainer').style.display = 'none';
                      document.querySelector('.sendMsgbtn_container').style.display = 'none';
                    });
                  }, 200);
                });
              </script></body></html>""",
            "https://www.naukri.com/job-listings-genuinely-broken-141226021399": """<!doctype html><html><body>
              <div class="styles_jhc__apply-button-container__5Bqnb">
                <button id="apply-button" class="styles_apply-button__uJI3A apply-button">Apply</button>
              </div></body></html>""",
        }

        store = JobStore(self.root / "playwright_apply.db")
        resume = ParsedResume(full_name="Ashutosh", skills=["Python", "React"], raw_text="Ashutosh")

        def fake_answer(q: str, opts: list[str] | None, ftype: str, meta: dict, hist: list) -> ScreeningDecision:
            if opts and "Yes" in opts:
                choice = "Yes"
            elif opts:
                choice = opts[-1]
            else:
                choice = "2"
            return ScreeningDecision(
                answer=choice,
                selected_options=[choice] if opts else [],
                source="guess",
                reasoning="Test answer",
            )

        bot = NaukriApplyBot(
            search_url=search_url,
            resume=resume,
            store=store,
            auth_file=self.root / "auth.json",
            pacing=SafetyPacing(min_delay_seconds=0.0, max_delay_seconds=0.0, enforce_safety_floor=False),
            answer_fn=fake_answer,
            sleep_fn=lambda _: None,
        )

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context()

            def handle_route(route):
                u = route.request.url
                if u in routes:
                    route.fulfill(status=200, content_type="text/html", body=routes[u])
                elif "/myapply/showAcp" in u:
                    route.fulfill(status=200, content_type="text/html", body=acp_html)
                else:
                    route.fulfill(status=200, content_type="text/html", body="<html></html>")

            ctx.route("**/*", handle_route)
            stats = bot.run_with_context(ctx)
            ctx.close()
            browser.close()

        rows = {j["job_id"]: j for j in store.list_jobs()}
        store.close()

        self.assertEqual(rows["141226021391"]["status"], "APPLIED")
        self.assertEqual(rows["141226021391"]["qa"], [])
        self.assertEqual(rows["141226021392"]["status"], "APPLIED")
        self.assertEqual(rows["141226021392"]["qa"], [])
        self.assertEqual(rows["141226021393"]["status"], "APPLIED")
        self.assertEqual(rows["141226021393"]["qa"], [])
        self.assertEqual(rows["141226021394"]["status"], "APPLIED")
        self.assertEqual(rows["141226021394"]["qa"], [])
        self.assertEqual(rows["141226021395"]["status"], "APPLIED")
        self.assertEqual(len(rows["141226021395"]["qa"]), 1)
        self.assertEqual(rows["141226021396"]["status"], "APPLIED")
        self.assertEqual(len(rows["141226021396"]["qa"]), 1)
        self.assertEqual(rows["141226021397"]["status"], "ALREADY_APPLIED")
        self.assertEqual(rows["141226021398"]["status"], "APPLIED")
        self.assertEqual(len(rows["141226021398"]["qa"]), 1)
        self.assertEqual(rows["141226021399"]["status"], "FAILED")
        self.assertEqual(stats.applied, 7)
        self.assertEqual(stats.already_applied, 1)
        self.assertEqual(stats.failed, 1)


class ServerApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "state").mkdir(parents=True, exist_ok=True)
        (self.root / ".env").write_text(
            "GEMINI_API_KEY=AIzaSyTestSecretKey9876\nAI_PROVIDER_QA=gemini\nAI_PROVIDER_NOTE=gemini\nHEADLESS=false\n",
            encoding="utf-8",
        )
        self.ctx = WebAppContext(project_root=self.root)
        self.client = _InProcessHttpClient(make_handler(self.ctx, static_dir=STATIC_DIR))

    def tearDown(self) -> None:
        self.ctx.shutdown()
        self._tmp.cleanup()

    @unittest.skipUnless((STATIC_DIR / "index.html").is_file(), FRONTEND_NOT_BUILT)
    def test_built_web_page_is_served_with_its_script_and_styles(self) -> None:
        status, page, _ = self.client.request("GET", "/")
        self.assertEqual(status, 200)
        assets = re.findall(r'(?:src|href)="(/assets/[^"]+\.(?:js|css))"', page)
        self.assertEqual({Path(route).suffix for route in assets}, {".js", ".css"})
        for route in assets:
            status, body, _ = self.client.request("GET", route)
            self.assertEqual(status, 200)
            self.assertGreater(len(body), 50)

    def test_missing_build_says_how_to_build_the_web_page(self) -> None:
        client = _InProcessHttpClient(make_handler(self.ctx, static_dir=self.root / "no-build"))
        status, _, payload = client.request("GET", "/")
        self.assertEqual(status, 404)
        assert payload is not None
        self.assertEqual(payload["error"], FRONTEND_NOT_BUILT)

    def test_state_masking_and_path_traversal(self) -> None:
        bad_status, _, _ = self.client.request("GET", "/../.env")
        self.assertEqual(bad_status, 404)

        status, raw, payload = self.client.request("GET", "/api/state")
        self.assertEqual(status, 200)
        assert payload is not None
        self.assertTrue(payload["env"]["gemini_configured"])
        self.assertEqual(payload["env"]["gemini_masked"], "AIza••••9876")
        self.assertNotIn("AIzaSyTestSecretKey9876", raw)

    def test_resume_parse_and_run_endpoints(self) -> None:
        fake_parsed = ParsedResume(
            full_name="Ashutosh",
            skills=["Python", "React"],
            summary="Full stack dev",
            raw_text="Ashutosh resume text",
        )
        b64_txt = base64.b64encode(b"Ashutosh resume text").decode("ascii")

        with patch("src.server.gemini_ai.parse_resume_input", return_value=fake_parsed):
            status, _, data = self.client.request(
                "POST",
                "/api/resume/parse",
                json_body={"filename": "cv.txt", "content_base64": b64_txt},
            )
        self.assertEqual(status, 200)
        assert data is not None
        self.assertEqual(data["resume"]["parsed"]["full_name"], "Ashutosh")

        # Missing auth.json returns clear 400 error on /api/run/start
        bad_status, _, bad_data = self.client.request(
            "POST",
            "/api/run/start",
            json_body={
                "platforms": ["naukri"],
                "config": {"naukri": {"search_url": "https://www.naukri.com/python-jobs"}},
            },
        )
        self.assertEqual(bad_status, 400)
        assert bad_data is not None
        self.assertIn("Naukri session", bad_data["error"])

    def test_guess_is_reused_only_after_it_is_saved(self) -> None:
        with JobStore(self.ctx.paths.db_file) as store:
            store.record(
                job_id="1",
                title="Dev",
                company="Co",
                url="https://x.test",
                status="APPLIED",
                qa=[
                    {"question": "Notice period in days?", "answer": "30", "source": "guess"},
                    {"question": "Why this role?", "answer": "Growth", "source": "guess"},
                ],
            )

        def state() -> tuple[dict[str, str], list[dict[str, str]]]:
            _, _, data = self.client.request("GET", "/api/state")
            assert data is not None
            return {g["question"]: g["key"] for g in data["guesses"]}, data["saved_answers"]

        def review(action: str, **body: str) -> int:
            return self.client.request("POST", f"/api/guesses/{action}", json_body=body)[0]

        keys, saved = state()
        self.assertEqual(set(keys), {"Notice period in days?", "Why this role?"})
        self.assertEqual(saved, [])

        notice_key = keys["Notice period in days?"]
        self.assertEqual(review("save", key="unknown", question="Q", answer="A"), 404)
        self.assertEqual(review("save", key=notice_key, question="Notice period", answer=" "), 400)
        self.assertEqual(review("save", key=notice_key, question="Notice", answer="60 days"), 200)
        self.assertEqual(review("dismiss", key=keys["Why this role?"]), 200)
        self.assertEqual(state(), ({}, [{"question": "Notice", "answer": "60 days"}]))

        # Deleting the saved answer brings its guess back, but not the dismissed one.
        self.client.request("PUT", "/api/answers", json_body={"answers": []})
        self.assertEqual(state(), ({"Notice period in days?": notice_key}, []))

    def test_resume_size_limit_applies_to_the_file_not_its_base64(self) -> None:
        def upload(size: int) -> tuple[int, dict[str, Any] | None]:
            content = base64.b64encode(b"x" * size).decode("ascii")
            status, _, data = self.client.request(
                "POST",
                "/api/resume/parse",
                json_body={"filename": "cv.pdf", "content_base64": content},
            )
            return status, data

        fake_parsed = ParsedResume(full_name="Ashutosh")
        with patch(
            "src.server.gemini_ai.parse_resume_input", return_value=fake_parsed
        ) as mock_parse:
            status, _ = upload(MAX_RESUME_BYTES)
            self.assertEqual(status, 200)
            self.assertEqual(len(mock_parse.call_args.kwargs["file_bytes"]), MAX_RESUME_BYTES)

            status, data = upload(MAX_RESUME_BYTES + 1)
            self.assertEqual(status, 400)
            assert data is not None
            self.assertIn("10 MB", data["error"])
            mock_parse.assert_called_once()

    def test_headless_setting_is_saved_and_used_by_runs(self) -> None:
        # Toggle headless via settings endpoint without erasing API key
        put_status, _, put_data = self.client.request(
            "PUT",
            "/api/settings",
            json_body={"headless": {"naukri": True}},
        )
        self.assertEqual(put_status, 200)
        assert put_data is not None
        self.assertTrue(put_data["headless"]["naukri"])
        self.assertTrue(put_data["env"]["gemini_configured"])

        _, _, state_data = self.client.request("GET", "/api/state")
        assert state_data is not None
        headless = {p["id"]: p["headless"] for p in state_data["platforms"]}
        self.assertTrue(headless["naukri"])
        self.assertFalse(headless["wellfound"])

        # Passing string "false" for headless must resolve to False, not truthy string
        (self.root / "state" / "auth.json").write_text('{"cookies": []}', encoding="utf-8")
        mock_bot_instance = MagicMock()
        mock_bot_instance.run.return_value = RunStats(stopped_reason="Done")
        with (
            patch("src.runner.load_resume_cache", return_value={"parsed": {"full_name": "Ashutosh"}}),
            patch("src.platforms.naukri.Bot", return_value=mock_bot_instance) as mock_bot_cls,
        ):
            start_status, _, _ = self.client.request(
                "POST",
                "/api/run/start",
                json_body={
                    "platforms": ["naukri"],
                    "config": {
                        "naukri": {
                            "search_url": "https://www.naukri.com/python-jobs",
                            "headless": "false",
                        }
                    },
                },
            )
            self.assertEqual(start_status, 200)
            assert self.ctx.runner._thread is not None
            self.ctx.runner._thread.join(timeout=5)
            mock_bot_cls.assert_called_once()
            self.assertFalse(mock_bot_cls.call_args.kwargs["pacing"].headless)


if __name__ == "__main__":
    unittest.main()
