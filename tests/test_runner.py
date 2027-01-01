"""Tests for multi-platform runs, saved answers, and platform discovery."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import gemini_ai
from src.bot_common import RunStats
from src.gemini_ai import ScreeningDecision
from src.platforms import all_platforms, get_bot_class
from src.platforms.spec import PlatformSpec
from src.runner import ApplyRunner
from src.store import load_saved_answers, save_saved_answers

NAUKRI_URL = "https://www.naukri.com/python-jobs"


class RunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        state = self.root / "state"
        state.mkdir()
        (self.root / ".env").write_text(
            "GEMINI_API_KEY=test-key\nAI_PROVIDER_QA=gemini\nAI_PROVIDER_NOTE=gemini\n"
            "NAUKRI_HEADLESS=false\nWELLFOUND_HEADLESS=false\n",
            encoding="utf-8",
        )
        (state / "resume.json").write_text(
            json.dumps({"parsed": {"full_name": "Ashutosh"}}), encoding="utf-8"
        )
        for spec in all_platforms():
            (state / spec.auth_file_name).write_text('{"cookies": []}', encoding="utf-8")
        self.runner = ApplyRunner(self.root)
        self.calls: list[str] = []
        self.kwargs: dict[str, dict[str, Any]] = {}

    def tearDown(self) -> None:
        self.runner.shutdown()
        self._tmp.cleanup()

    def _bot(self, platform: str, run: Callable[[], RunStats]) -> Any:
        def build(**kwargs: Any) -> MagicMock:
            self.kwargs[platform] = kwargs

            def _run() -> RunStats:
                self.calls.append(platform)
                return run()

            return MagicMock(run=_run)

        return patch(f"src.platforms.{platform}.Bot", side_effect=build)

    def _run(
        self,
        naukri: Callable[[], RunStats],
        wellfound: Callable[[], RunStats],
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        config = config or {}
        config.setdefault("naukri", {})["search_url"] = NAUKRI_URL
        with self._bot("naukri", naukri), self._bot("wellfound", wellfound):
            started = self.runner.start_run(platforms=["wellfound", "naukri"], config=config)
            self.assertTrue(started.ok, started.message)
            assert self.runner._thread is not None
            self.runner._thread.join(timeout=5)
        status = self.runner.get_status()
        self.assertFalse(status["running"])
        return status

    def _outcomes(self, status: dict[str, Any]) -> dict[str, str]:
        return {r["platform"]: r["outcome"] for r in status["results"]}

    def test_runs_in_order_with_each_platforms_own_settings(self) -> None:
        status = self._run(
            lambda: RunStats(applied=2, stopped_reason="Reached daily safety cap."),
            lambda: RunStats(applied=3),
            {
                "naukri": {"min_delay_seconds": 2, "max_delay_seconds": 4, "max_pages": 3},
                "wellfound": {"max_pages": 5, "headless": True},
            },
        )
        self.assertEqual(self.calls, ["naukri", "wellfound"])
        self.assertEqual(self._outcomes(status), {"naukri": "completed", "wellfound": "completed"})
        self.assertEqual(status["phase"], "completed")
        self.assertEqual(status["stats"]["applied"], 5)

        naukri, wellfound = self.kwargs["naukri"]["pacing"], self.kwargs["wellfound"]["pacing"]
        self.assertEqual((naukri.max_delay_seconds, naukri.max_pages, naukri.headless), (4, 3, False))
        self.assertEqual((wellfound.max_delay_seconds, wellfound.max_pages, wellfound.headless), (0, 5, True))

    def test_expired_blocked_or_crashed_platform_is_skipped_and_reported(self) -> None:
        def crash() -> RunStats:
            raise RuntimeError("boom")

        cases: dict[str, Callable[[], RunStats]] = {
            "session_expired": lambda: RunStats(session_valid=False, stopped_reason="Expired."),
            "blocked": lambda: RunStats(blocked=True, stopped_reason="Captcha."),
            "error": crash,
        }
        for outcome, first in cases.items():
            with self.subTest(outcome):
                self.calls.clear()
                status = self._run(first, lambda: RunStats(applied=1))
                self.assertEqual(self.calls, ["naukri", "wellfound"])
                self.assertEqual(self._outcomes(status), {"naukri": outcome, "wellfound": "completed"})
                self.assertEqual(status["phase"], "completed")
                self.assertIn("Naukri did not finish", status["message"])

    def test_stop_ends_the_whole_run(self) -> None:
        def stop() -> RunStats:
            self.runner.stop_run()
            self.runner._on_status("naukri", {"phase": "applying", "message": "late update"})
            self.assertEqual(self.runner.get_status()["phase"], "stopping")
            return RunStats(stopped_reason="Stopped by user.")

        status = self._run(stop, lambda: RunStats())
        self.assertEqual(self.calls, ["naukri"])
        self.assertEqual(self._outcomes(status), {"naukri": "stopped", "wellfound": "not_run"})
        self.assertEqual(status["phase"], "stopped")

    def test_nothing_starts_until_every_selected_platform_is_ready(self) -> None:
        config = {"naukri": {"search_url": NAUKRI_URL}}
        self.assertIn("at least one", self.runner.start_run(platforms=[]).message)
        self.assertIn("Naukri", self.runner.start_run(platforms=["naukri"]).message)
        self.assertFalse(self.runner.start_run(platforms=["nope"]).ok)
        bad = {"naukri": {"search_url": NAUKRI_URL, "max_pages": "many"}}
        self.assertIn("pacing", self.runner.start_run(platforms=["naukri"], config=bad).message)

        (self.root / "state" / "wellfound_auth.json").unlink()
        result = self.runner.start_run(platforms=["naukri", "wellfound"], config=config)
        self.assertFalse(result.ok)
        self.assertEqual(result.missing_platforms, ("wellfound",))
        self.assertFalse(self.runner.get_status()["running"])

    def test_saved_answers_reach_the_bot(self) -> None:
        save_saved_answers([{"question": "Notice period", "answer": "30 days"}], project_root=self.root)
        self._run(lambda: RunStats(), lambda: RunStats())
        for platform in ("naukri", "wellfound"):
            self.assertEqual(
                self.kwargs[platform]["saved_answers"],
                [{"question": "Notice period", "answer": "30 days"}],
            )


class SavedAnswersTests(unittest.TestCase):
    def test_blank_rows_are_dropped_and_repeats_keep_the_last_answer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(load_saved_answers(root), [])
            save_saved_answers(
                [
                    {"question": "Notice period", "answer": "15 days"},
                    {"question": "Current CTC", "answer": " "},
                    {"question": "notice  period", "answer": "30 days"},
                ],
                project_root=root,
            )
            self.assertEqual(
                load_saved_answers(root), [{"question": "notice period", "answer": "30 days"}]
            )
            with self.assertRaises(ValueError):
                save_saved_answers("nope", project_root=root)

    def test_prompt_puts_saved_answers_before_resume_and_guesses(self) -> None:
        client = MagicMock()
        client.models.generate_content.return_value = SimpleNamespace(
            parsed=ScreeningDecision(answer="30", source="saved"), text=None
        )
        decision = gemini_ai.answer_screening_question(
            question="How soon can you join (days)?",
            options=None,
            field_type="number",
            resume={"full_name": "Ashutosh"},
            saved_answers=[{"question": "Notice period", "answer": "30 days"}],
            client=client,
            model="test-model",
        )
        self.assertEqual((decision.answer, decision.source), ("30", "saved"))
        prompt = client.models.generate_content.call_args.kwargs["contents"]
        self.assertIn('"answer": "30 days"', prompt)
        self.assertLess(prompt.index("SAVED ANSWERS FIRST"), prompt.index("FROM RESUME"))


class RegistryTests(unittest.TestCase):
    def test_every_platform_module_is_complete(self) -> None:
        specs = all_platforms()
        self.assertEqual(len({s.id for s in specs}), len(specs))
        self.assertEqual(len({s.auth_file_name for s in specs}), len(specs))
        for spec in specs:
            with self.subTest(spec.id):
                self.assertIsInstance(spec, PlatformSpec)
                bot_class = get_bot_class(spec.id)
                self.assertIs(bot_class.spec, spec)
                self.assertFalse(bot_class.__abstractmethods__)
                self.assertFalse(spec.logged_in_check(spec.login_url))
                json.dumps(spec.to_public_dict())


if __name__ == "__main__":
    unittest.main()
