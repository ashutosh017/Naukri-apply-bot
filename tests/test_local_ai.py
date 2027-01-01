"""Tests for local 4-bit quantized LLM integration and per-task AI provider selection."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pydantic import BaseModel

from src import local_llm
from src.store import (
    DEFAULT_LOCAL_LLM_MODEL,
    DEFAULT_LOCAL_LLM_URL,
    read_env_settings,
    save_env_settings,
)


class _SampleOutput(BaseModel):
    answer: str
    score: int


class EnvSettingsLocalAiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._env_patch = mock.patch.dict(os.environ, {}, clear=False)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        for key in (
            "GEMINI_API_KEY",
            "GEMINI_MODEL",
            "LOCAL_LLM_URL",
            "LOCAL_LLM_MODEL",
            "AI_PROVIDER_RESUME",
            "AI_PROVIDER_QA",
            "AI_PROVIDER_NOTE",
            "HEADLESS",
        ):
            os.environ.pop(key, None)

    def test_defaults_when_new_keys_are_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env").write_text(
                "GEMINI_API_KEY=test-key\nGEMINI_MODEL=gemini-2.5-flash\nHEADLESS=true\n",
                encoding="utf-8",
            )
            env = read_env_settings(root)
            self.assertEqual(env.gemini_api_key, "test-key")
            self.assertEqual(env.gemini_model, "gemini-2.5-flash")
            self.assertEqual(env.local_llm_url, DEFAULT_LOCAL_LLM_URL)
            self.assertEqual(env.local_llm_model, DEFAULT_LOCAL_LLM_MODEL)
            self.assertEqual(
                env.ai_providers,
                {"resume": "gemini", "qa": "local", "note": "local"},
            )

    def test_save_and_roundtrip_local_llm_and_providers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            saved = save_env_settings(
                {
                    "LOCAL_LLM_URL": " http://127.0.0.1:9090/v1/ ",
                    "LOCAL_LLM_MODEL": "/models/custom-4bit",
                    "AI_PROVIDER_RESUME": "local",
                    "AI_PROVIDER_QA": "GEMINI",
                    "AI_PROVIDER_NOTE": "local",
                },
                project_root=root,
            )
            self.assertEqual(saved.local_llm_url, "http://127.0.0.1:9090/v1")
            self.assertEqual(saved.local_llm_model, "/models/custom-4bit")
            self.assertEqual(
                saved.ai_providers,
                {"resume": "local", "qa": "gemini", "note": "local"},
            )

            reloaded = read_env_settings(root)
            self.assertEqual(reloaded.local_llm_url, "http://127.0.0.1:9090/v1")
            self.assertEqual(reloaded.local_llm_model, "/models/custom-4bit")
            self.assertEqual(reloaded.ai_providers, saved.ai_providers)

    def test_save_rejects_invalid_provider(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                save_env_settings({"AI_PROVIDER_QA": "openai"}, project_root=Path(tmp))


class LocalLlmClientTests(unittest.TestCase):
    def test_extracts_clean_fenced_and_prose_wrapped_json(self) -> None:
        cases = [
            '{"answer": "Yes", "score": 5}',
            '```json\n{"answer": "Yes", "score": 5}\n```',
            'Sure! Here is the result:\n```\n{"answer": "Yes", "score": 5}\n```\nHope this helps.',
            'Leading text {"answer": "Yes {braces}", "score": 5} trailing text',
        ]
        for raw in cases:
            with self.subTest(raw=raw):
                extracted = local_llm.extract_json_object(raw)
                parsed = _SampleOutput.model_validate_json(extracted)
                self.assertEqual(parsed.answer, "Yes" if "braces" not in raw else "Yes {braces}")
                self.assertEqual(parsed.score, 5)

    def test_retries_once_on_malformed_json_and_succeeds(self) -> None:
        calls: list[dict[str, object]] = []
        replies = [
            "not valid json at all",
            '```json\n{"answer": "Fixed", "score": 9}\n```',
        ]

        def fake_transport(url: str, payload: dict[str, object], timeout: float) -> dict[str, object]:
            self.assertEqual(url, "http://127.0.0.1:8080/v1/chat/completions")
            self.assertEqual(timeout, 60.0)
            calls.append(payload)
            return {"choices": [{"message": {"content": replies[len(calls) - 1]}}]}

        result = local_llm.generate_structured(
            "Return sample output",
            _SampleOutput,
            base_url="http://127.0.0.1:8080/v1/",
            model="/Users/ashutosh/Llama-3.1-8B-4bit",
            transport=fake_transport,
        )
        self.assertEqual(result.answer, "Fixed")
        self.assertEqual(result.score, 9)
        self.assertEqual(len(calls), 2)

    def test_fails_explicitly_after_retry_if_json_stays_invalid(self) -> None:
        calls = 0

        def fake_transport(url: str, payload: dict[str, object], timeout: float) -> dict[str, object]:
            nonlocal calls
            calls += 1
            return {"choices": [{"message": {"content": '{"answer": "Missing score"}'}}]}

        with self.assertRaises(ValueError) as ctx:
            local_llm.generate_structured(
                "Return sample output",
                _SampleOutput,
                base_url="http://127.0.0.1:8080/v1",
                model="local-model",
                transport=fake_transport,
            )
        self.assertEqual(calls, 2)
        self.assertIn("invalid", str(ctx.exception).lower())

    def test_timeout_or_connection_error_raises_explicit_runtime_error(self) -> None:
        def timeout_transport(url: str, payload: dict[str, object], timeout: float) -> dict[str, object]:
            raise TimeoutError("timed out")

        with self.assertRaises(RuntimeError) as ctx:
            local_llm.generate_structured(
                "Prompt",
                _SampleOutput,
                base_url="http://127.0.0.1:8080/v1",
                model="local-model",
                transport=timeout_transport,
            )
        self.assertIn("timed out", str(ctx.exception).lower())

    def test_health_check_caches_and_can_be_invalidated(self) -> None:
        local_llm.invalidate_health_cache()
        hits = 0

        def fake_get(url: str, timeout: float) -> dict[str, object]:
            nonlocal hits
            hits += 1
            self.assertEqual(url, "http://127.0.0.1:8080/v1/models")
            self.assertLessEqual(timeout, 5.0)
            return {"data": [{"id": "llama"}]}

        with mock.patch.object(local_llm, "_http_get_json", side_effect=fake_get):
            ok1, err1 = local_llm.check_local_health("http://127.0.0.1:8080/v1")
            ok2, err2 = local_llm.check_local_health("http://127.0.0.1:8080/v1")
            self.assertTrue(ok1 and ok2)
            self.assertEqual(err1, "")
            self.assertEqual(err2, "")
            self.assertEqual(hits, 1)

            local_llm.invalidate_health_cache()
            ok3, _ = local_llm.check_local_health("http://127.0.0.1:8080/v1")
            self.assertTrue(ok3)
            self.assertEqual(hits, 2)

            ok4, _ = local_llm.check_local_health("http://127.0.0.1:8080/v1", use_cache=False)
            self.assertTrue(ok4)
            self.assertEqual(hits, 3)

    def test_pdf_text_extraction_raises_clear_error_on_empty_pdf(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            local_llm.extract_pdf_text(b"not a real pdf")
        self.assertIn("gemini", str(ctx.exception).lower())


class AiRouterTests(unittest.TestCase):
    def test_screening_qa_routes_to_local_without_calling_gemini_and_normalizes(self) -> None:
        from src import ai_router, gemini_ai

        resume = {"full_name": "Ada", "raw_text": "Python engineer, 4 years experience"}
        calls: list[dict[str, object]] = []

        def fake_transport(url: str, payload: dict[str, object], timeout: float) -> dict[str, object]:
            calls.append(payload)
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "answer": "15 days",
                                    "selected_options": [],
                                    "source": "guess",
                                    "reasoning": "Standard notice period.",
                                }
                            )
                        }
                    }
                ]
            }

        with mock.patch.object(
            gemini_ai, "answer_screening_question", side_effect=AssertionError("Gemini must not be called")
        ):
            decision = ai_router.answer_screening_question(
                provider="local",
                question="What is your notice period in days?",
                options=None,
                field_type="text",
                resume=resume,
                local_url="http://127.0.0.1:8080/v1",
                local_model="llama-4bit",
                transport=fake_transport,
            )

        self.assertEqual(len(calls), 1)
        self.assertEqual(decision.answer, "15")  # unit stripped just like Gemini
        self.assertEqual(decision.source, "guess")

    def test_local_failure_does_not_fall_back_to_gemini(self) -> None:
        from src import ai_router, gemini_ai

        def failing_transport(url: str, payload: dict[str, object], timeout: float) -> dict[str, object]:
            raise ConnectionRefusedError("connection refused")

        with mock.patch.object(
            gemini_ai, "generate_hiring_note", side_effect=AssertionError("Must not fall back to Gemini")
        ):
            with self.assertRaises(RuntimeError):
                ai_router.generate_hiring_note(
                    provider="local",
                    resume={"full_name": "Ada"},
                    job_meta={"title": "Backend Engineer", "company": "Acme"},
                    local_url="http://127.0.0.1:8080/v1",
                    local_model="llama-4bit",
                    transport=failing_transport,
                )

    def test_parse_resume_local_extracts_pdf_text_and_skips_gemini(self) -> None:
        from src import ai_router, gemini_ai

        def fake_transport(url: str, payload: dict[str, object], timeout: float) -> dict[str, object]:
            messages = payload["messages"]
            assert isinstance(messages, list)
            user_content = str(messages[1]["content"])
            self.assertIn("Ada Lovelace", user_content)
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "full_name": "Ada Lovelace",
                                    "skills": ["Python"],
                                    "total_experience_years": 5.0,
                                    "raw_text": "",
                                }
                            )
                        }
                    }
                ]
            }

        with (
            mock.patch.object(local_llm, "extract_pdf_text", return_value="Ada Lovelace\nPython\n5 years"),
            mock.patch.object(
                gemini_ai, "parse_resume_input", side_effect=AssertionError("Gemini must not be called")
            ),
        ):
            parsed = ai_router.parse_resume_input(
                provider="local",
                file_bytes=b"%PDF-1.4 fake",
                filename="resume.pdf",
                mime_type="application/pdf",
                local_url="http://127.0.0.1:8080/v1",
                local_model="llama-4bit",
                transport=fake_transport,
            )

        self.assertEqual(parsed.full_name, "Ada Lovelace")
        self.assertIn("Ada Lovelace", parsed.raw_text)

    def test_parse_resume_gemini_preserves_native_pdf_handling(self) -> None:
        from src import ai_router, gemini_ai
        from src.gemini_ai import ParsedResume

        fake = ParsedResume(full_name="Katherine Johnson")
        with (
            mock.patch.object(local_llm, "extract_pdf_text", side_effect=AssertionError("Should not extract locally")),
            mock.patch.object(gemini_ai, "parse_resume_input", return_value=fake) as gemini_mock,
        ):
            parsed = ai_router.parse_resume_input(
                provider="gemini",
                file_bytes=b"%PDF-1.4 native",
                filename="cv.pdf",
                mime_type="application/pdf",
                api_key="key-123",
                gemini_model="gemini-2.5-flash",
            )
        self.assertEqual(parsed.full_name, "Katherine Johnson")
        gemini_mock.assert_called_once_with(
            text=None,
            file_bytes=b"%PDF-1.4 native",
            filename="cv.pdf",
            mime_type="application/pdf",
            api_key="key-123",
            model="gemini-2.5-flash",
        )

    def test_check_providers_ready_allows_local_only_without_gemini_key(self) -> None:
        from src import ai_router
        from src.store import EnvSettings

        env = EnvSettings(
            gemini_api_key="",
            local_llm_url="http://127.0.0.1:8080/v1",
            ai_provider_resume="gemini",
            ai_provider_qa="local",
            ai_provider_note="local",
        )
        with mock.patch.object(local_llm, "check_local_health", return_value=(True, "")) as health_mock:
            ok, msg = ai_router.check_providers_ready(env, ("qa", "note"), use_cache=False)
            self.assertTrue(ok)
            self.assertEqual(msg, "")
            health_mock.assert_called_once_with("http://127.0.0.1:8080/v1", use_cache=False)

        with mock.patch.object(local_llm, "check_local_health", return_value=(False, "Server down")):
            ok, msg = ai_router.check_providers_ready(env, ("qa", "note"), use_cache=False)
            self.assertFalse(ok)
            self.assertIn("Server down", msg)

        # Resume task uses Gemini, so missing key blocks it.
        ok, msg = ai_router.check_providers_ready(env, ("resume",), use_cache=False)
        self.assertFalse(ok)
        self.assertIn("Gemini", msg)


class ServerLocalAiTests(unittest.TestCase):
    def setUp(self) -> None:
        from src.server import WebAppContext, make_handler
        from tests.test_app import _InProcessHttpClient

        self._env_patch = mock.patch.dict(os.environ, {}, clear=False)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        for key in (
            "GEMINI_API_KEY",
            "GEMINI_MODEL",
            "LOCAL_LLM_URL",
            "LOCAL_LLM_MODEL",
            "AI_PROVIDER_RESUME",
            "AI_PROVIDER_QA",
            "AI_PROVIDER_NOTE",
        ):
            os.environ.pop(key, None)

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ctx = WebAppContext(project_root=self.root)
        self.addCleanup(self.ctx.shutdown)
        self.client = _InProcessHttpClient(make_handler(self.ctx, static_dir=self.root / "dist"))
        local_llm.invalidate_health_cache()

    def test_state_and_partial_settings_update(self) -> None:
        with mock.patch.object(local_llm, "check_local_health", return_value=(True, "")):
            status, _, payload = self.client.request("GET", "/api/state")
        self.assertEqual(status, 200)
        assert payload is not None
        env = payload["env"]
        self.assertEqual(env["local_llm_url"], DEFAULT_LOCAL_LLM_URL)
        self.assertEqual(env["local_llm_model"], DEFAULT_LOCAL_LLM_MODEL)
        self.assertTrue(env["local_llm_online"])
        self.assertEqual(env["ai_providers"], {"resume": "gemini", "qa": "local", "note": "local"})

        # Partial update of only one provider
        with (
            mock.patch.object(local_llm, "check_local_health", return_value=(False, "offline")),
            mock.patch.object(local_llm, "invalidate_health_cache") as invalidate_mock,
        ):
            status, _, updated = self.client.request(
                "PUT",
                "/api/settings",
                json_body={"ai_providers": {"resume": "local"}},
            )
            invalidate_mock.assert_not_called()
        self.assertEqual(status, 200)
        assert updated is not None
        self.assertEqual(
            updated["env"]["ai_providers"],
            {"resume": "local", "qa": "local", "note": "local"},
        )
        self.assertFalse(updated["env"]["local_llm_online"])
        self.assertEqual(updated["env"]["local_llm_error"], "offline")

        # Updating local_llm_url invalidates cache
        with (
            mock.patch.object(local_llm, "check_local_health", return_value=(True, "")),
            mock.patch.object(local_llm, "invalidate_health_cache") as invalidate_mock,
        ):
            status, _, updated = self.client.request(
                "PUT",
                "/api/settings",
                json_body={"local_llm_url": "http://127.0.0.1:9001/v1/"},
            )
            invalidate_mock.assert_called_once()
        self.assertEqual(status, 200)
        assert updated is not None
        self.assertEqual(updated["env"]["local_llm_url"], "http://127.0.0.1:9001/v1")

        # Reject invalid provider with 400
        status, _, err = self.client.request(
            "PUT",
            "/api/settings",
            json_body={"ai_providers": {"qa": "bogus"}},
        )
        self.assertEqual(status, 400)
        assert err is not None
        self.assertIn("invalid", err["error"].lower())

    def test_resume_parse_local_requires_no_gemini_key(self) -> None:
        from src.gemini_ai import ParsedResume

        # Default is gemini, so missing key returns 400.
        status, _, err = self.client.request(
            "POST", "/api/resume/parse", json_body={"text": "Hello"}
        )
        self.assertEqual(status, 400)
        assert err is not None
        self.assertIn("gemini", err["error"].lower())

        # Switch resume parsing to local.
        save_env_settings({"AI_PROVIDER_RESUME": "local"}, project_root=self.root)
        # Unreachable local server fails upfront with 502 via uncached health check.
        with mock.patch.object(local_llm, "check_local_health", return_value=(False, "Local server down")) as hmock:
            status, _, err = self.client.request(
                "POST", "/api/resume/parse", json_body={"text": "Grace Hopper"}
            )
        self.assertEqual(status, 502)
        assert err is not None
        self.assertIn("down", err["error"].lower())
        hmock.assert_called_once_with(DEFAULT_LOCAL_LLM_URL, use_cache=False)

        fake_resume = ParsedResume(full_name="Grace Hopper", skills=["COBOL"])
        with (
            mock.patch.object(local_llm, "check_local_health", return_value=(True, "")),
            mock.patch("src.ai_router.parse_resume_input", return_value=fake_resume),
        ):
            status, _, res = self.client.request(
                "POST", "/api/resume/parse", json_body={"text": "Grace Hopper"}
            )
        self.assertEqual(status, 200)
        assert res is not None
        self.assertEqual(res["message"], "Resume parsed with local LLM.")
        self.assertEqual(res["resume"]["parsed"]["full_name"], "Grace Hopper")

    def test_start_run_preflight_blocks_and_allows_appropriately(self) -> None:
        body = {
            "platforms": ["naukri"],
            "config": {"naukri": {"search_url": "https://www.naukri.com/python-jobs"}},
        }

        # Default qa=local, note=local: unreachable local server blocks immediately.
        with mock.patch.object(local_llm, "check_local_health", return_value=(False, "Local server offline")):
            status, _, res = self.client.request("POST", "/api/run/start", json_body=body)
        self.assertEqual(status, 400)
        assert res is not None
        self.assertIn("offline", res["error"].lower())
        self.assertNotIn("missing_platforms", res)

        # When local server is online, missing GEMINI_API_KEY does NOT block the run;
        # pre-flight passes and proceeds to session check.
        with mock.patch.object(local_llm, "check_local_health", return_value=(True, "")):
            status, _, res = self.client.request("POST", "/api/run/start", json_body=body)
        self.assertEqual(status, 400)
        assert res is not None
        self.assertEqual(res.get("missing_platforms"), ["naukri"])

        # Switch qa to gemini without GEMINI_API_KEY -> blocked immediately.
        save_env_settings({"AI_PROVIDER_QA": "gemini"}, project_root=self.root)
        with mock.patch.object(local_llm, "check_local_health", return_value=(True, "")):
            status, _, res = self.client.request("POST", "/api/run/start", json_body=body)
        self.assertEqual(status, 400)
        assert res is not None
        self.assertIn("gemini api key", res["error"].lower())
        self.assertNotIn("missing_platforms", res)


if __name__ == "__main__":
    unittest.main()
