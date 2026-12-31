"""Tests that captured pages keep their structure and lose personal data."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from playwright.sync_api import sync_playwright

from src.capture import capture_page, personal_terms

TOKEN = "eyJhbGciOiJIUzI1NiJ9" * 4

PAGE = f"""<!doctype html><html><head><title>Hi Priya</title><meta name="csrf" content="{TOKEN}">
<script>window.user = {{"email": "priya@example.com"}}</script></head><body>
<nav>Welcome, Priya Sharma <a href="/in/priya-sharma-123?t={TOKEN}">Profile</a></nav>
<div class="job-card" data-job-id="4123456789" data-token="{TOKEN}" data-member="urn:li:member:998877">
  <a class="job-title" href="/jobs/view/4123456789">Python Developer</a> <span>Priyanka Labs</span>
  <a href="/internship/detail/work-from-home-software-development-internship-at-acme1797000001">Detail</a>
  <div class="wrapper" style="display:contents"><b>Inside</b></div></div>
<form action="/apply?user=priya"><label for="mail">Email address</label>
  <input id="mail" type="email" value="priya@example.com"><input type="hidden" name="csrf" value="{TOKEN}">
  <label>Phone <input name="phone" type="tel" value="+91 98765 43210"></label>
  <textarea name="cover">I am Priya and I live in Pune</textarea>
  <div role="textbox" contenteditable="true" class="editor">Secret draft</div>
  <label><input type="radio" name="relocate" value="yes" checked> Yes</label>
  <p>Call +91 98765 43210</p><button class="submit-btn" style="display:none">Submit</button></form>
<div id="host"></div><iframe srcdoc="<button class='in-frame'>Continue</button><p>priya@example.com</p>"></iframe>
<script>document.getElementById('host').attachShadow({{mode: 'open'}}).innerHTML = '<button class="in-shadow">Easy Apply</button>';</script>
</body></html>"""


class CaptureTests(unittest.TestCase):
    def test_keeps_structure_and_removes_personal_data(self) -> None:
        terms = personal_terms(
            {"full_name": "Priya Sharma", "email": "priya@example.com", "phone": "+91 98765 43210"}, [""]
        )
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page()
            page.set_content(PAGE)
            page.wait_for_timeout(300)
            html = capture_page(page, terms)
            browser.close()

        for secret in ("Priya ", "Sharma", "priya", "example.com", "98765", TOKEN[:40], "998877",
                       "Secret draft", "live in Pune", "<script"):
            self.assertNotIn(secret, html)
        for kept in (
            'class="job-card"', 'data-job-id="4123456789"', 'href="/jobs/view/4123456789"',
            "Python Developer", "Priyanka Labs", 'for="mail"', 'name="relocate"', 'value="yes"',
            "/internship/detail/work-from-home-software-development-internship-at-acme1797000001",
            '<div class="wrapper"><b>Inside</b>', 'data-cap-checked="1"', "in-shadow", "Easy Apply", "in-frame", "Continue",
        ):
            self.assertIn(kept, html)
        self.assertRegex(html, r'id="mail"[^>]*data-cap-filled="1"')
        self.assertRegex(html, r'class="submit-btn"[^>]*data-cap-hidden="1"')


if __name__ == "__main__":
    unittest.main()
