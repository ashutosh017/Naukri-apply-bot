"""Browser smoke tests for the dashboard. All requests stay in the test."""

import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Route, expect, sync_playwright

from src.server import FRONTEND_NOT_BUILT, STATIC_DIR, WebAppContext, build_state_payload


@unittest.skipUnless((STATIC_DIR / "index.html").is_file(), FRONTEND_NOT_BUILT)
class DashboardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        cls.browser = playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            ctx = WebAppContext(Path(root))
            try:
                self.data = build_state_payload(ctx)
            finally:
                ctx.shutdown()
        self.data["counts"]["APPLIED"] = 12
        self.data["logs"] = ["Example log"]
        self.page = self.browser.new_page()
        self.addCleanup(self.page.close)
        self.page.route("**/*", self.handle_request)
        self.page.goto("http://dashboard.test/")
        expect(self.page.locator("#statApplied")).to_have_text("12")

    def handle_request(self, route: Route) -> None:
        url = urlsplit(route.request.url)
        if url.path == "/api/state":
            data = self.data.copy()
            if parse_qs(url.query).get("platform") == ["wellfound"]:
                data["counts"] = {"APPLIED": 3}
            route.fulfill(json=data)
            return
        built_file = STATIC_DIR / (url.path[1:] or "index.html")
        if built_file.is_file():
            route.fulfill(path=built_file)
        else:
            route.abort()

    def test_navigation_preserves_configuration_and_scopes_history_filters(self) -> None:
        search = self.page.get_by_label("Naukri job search URL")
        search.fill("https://www.naukri.com/engineer-jobs")
        self.page.get_by_role("link", name="Job history").click()
        self.page.get_by_label("Filter by platform").select_option("wellfound")
        expect(self.page.locator("#statApplied")).to_have_text("3")
        self.page.get_by_role("link", name="Activity logs").click()
        expect(self.page.locator("#logsOutput")).to_have_text("Example log")
        self.page.get_by_role("link", name="Back to dashboard").click()
        expect(self.page.locator("#statApplied")).to_have_text("12")
        expect(search).to_have_value("https://www.naukri.com/engineer-jobs")

    def test_narrow_layout_and_answer_editor(self) -> None:
        self.page.set_viewport_size({"width": 320, "height": 700})
        self.page.get_by_label("Wellfound", exact=True).check()
        self.assertTrue(self.page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        self.page.get_by_role("button", name="Manage answers").click()
        dialog = self.page.get_by_role("dialog", name="Saved answers")
        dialog.get_by_role("button", name="Add question").click()
        expect(dialog.get_by_label("Question", exact=True).last).to_be_focused()
        self.page.keyboard.press("Escape")
        expect(dialog).not_to_be_visible()
