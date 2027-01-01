"""Runs the shared platform contract against every registered platform."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import platforms
from src.bot_common import JobCard, RunStats
from src.platforms import get_bot_class, platform_ids
from tests.platform_contract import PlatformContract


class NaukriContractTests(PlatformContract, unittest.TestCase):
    platform_id = "naukri"
    search_url = "https://www.naukri.com/engineer-jobs"
    apply_html = '<button id="apply-button" class="apply-button" data-c-apply>Apply</button>'
    external_html = '<button id="company-site-button">Apply on company site</button>'
    applied_html = '<span id="already-applied" class="already-applied">Applied</span>'
    form_html = """
      <div class="chatbot_Drawer chatbot_right" data-c-form style="width:472px;height:600px">
        <ul><li class="botItem"><div class="botMsg">Years of Python experience?</div></li></ul>
        <div class="textArea" contenteditable="true" style="height:30px"></div>
        <div class="send"><div class="sendMsg" data-c-submit>Save</div></div>
      </div>"""
    login_html = '<form name="login-form"><input placeholder="Enter Email ID / Username" /></form>'

    def job_url(self, job_id: str) -> str:
        return f"https://www.naukri.com/job-listings-engineer-{job_id}"

    def listing_routes(self, pages: list[list[str]]) -> dict[str, str]:
        routes: dict[str, str] = {}
        for index, job_ids in enumerate(pages):
            cards = "".join(
                f"""<article class="jobTuple" data-job-id="{job_id}">
                  <a class="title" href="/job-listings-engineer-{job_id}">Engineer {job_id}</a>
                  <a class="comp-name">Acme</a></article>"""
                for job_id in job_ids
            )
            has_next = index + 1 < len(pages)
            next_link = f'<a href="/engineer-jobs-{index + 2}">Next</a>' if has_next else ""
            url = self.search_url if index == 0 else f"{self.search_url}-{index + 1}"
            routes[url] = f"<html><body>{cards}{next_link}</body></html>"
        return routes


class WellfoundContractTests(PlatformContract, unittest.TestCase):
    platform_id = "wellfound"
    apply_html = '<button data-test="ApplyButton" data-c-apply>Apply now</button>'
    external_html = '<a data-test="ApplyButton" href="https://boards.greenhouse.io/acme/1">Apply</a>'
    applied_html = '<div data-test="AppliedButton">Application sent!</div>'
    form_html = """
      <div role="dialog" data-test="ApplicationModal" data-c-form>
        <form>
          <label for="exp">Years of Python *</label>
          <input id="exp" name="exp" type="number" required />
          <button type="submit" data-c-submit>Send application</button>
        </form>
      </div>"""
    login_html = '<form action="/login"><h1>Log in</h1><input type="password" /></form>'

    def job_url(self, job_id: str) -> str:
        return f"https://wellfound.com/jobs/{job_id}-engineer"

    def listing_routes(self, pages: list[list[str]]) -> dict[str, str]:
        def cards(job_ids: list[str]) -> str:
            return "".join(
                f"""<div data-test="JobListing">
                  <a data-test="JobTitle" href="/jobs/{job_id}-engineer">Engineer {job_id}</a>
                  <span data-test="StartupName">Acme</span></div>"""
                for job_id in job_ids
            )

        later = "".join(f"<template>{cards(job_ids)}</template>" for job_ids in pages[1:])
        html = f"""<html><body><div id="feed">{cards(pages[0])}</div>{later}
          {'<button id="more">Load more</button>' if later else ''}
          <script>
            const more = document.getElementById('more');
            if (more) more.addEventListener('click', () => setTimeout(() => {{
              const next = document.querySelector('template');
              if (next) {{ document.getElementById('feed').append(next.content); next.remove(); }}
            }}, 1200));
          </script></body></html>"""
        return {"https://wellfound.com/jobs": html}


class LinkedInContractTests(PlatformContract, unittest.TestCase):
    platform_id = "linkedin"
    search_url = "https://www.linkedin.com/jobs/search-results/?keywords=engineer"
    _title = '<p><a href="https://www.linkedin.com/jobs/view/__JOB_ID__/?refId=x">Engineer</a></p>'
    apply_html = _title + """<button type="button" aria-label="Easy Apply to this job" data-c-apply>
      <span><span>Easy Apply</span></span></button>"""
    external_html = _title + """<a aria-label="Apply on company website" target="_blank"
      href="https://www.linkedin.com/safety/go/?url=x"><span>Apply</span></a>"""
    applied_html = _title + "<h2>Application status</h2><p>Application submitted</p>"
    form_html = """
      <dialog open data-testid="dialog" data-c-form>
        <button type="button" aria-label="Dismiss"></button><h2>Apply to Acme</h2>
        <div style="display:contents"><label for="_r_1_">Years of Python*</label>
          <input id="_r_1_" type="text" required /></div>
        <input id="_r_2_" type="checkbox" checked aria-label="Follow Acme to stay up to date" />
        <footer><button type="button" data-c-submit><span><span>Submit application</span></span></button></footer>
      </dialog>"""
    login_html = '<main id="workspace"><input type="email" /><input type="password" /></main>'

    def job_url(self, job_id: str) -> str:
        return f"{self.search_url}&currentJobId={job_id}"

    def listing_routes(self, pages: list[list[str]]) -> dict[str, str]:
        def cards(job_ids: list[str]) -> str:
            return "".join(
                f"""<div role="button" tabindex="0" componentkey="job-card-component-ref-{job_id}">
                  <div componentkey="job-card-component-ref-{job_id}">
                  <p><span>Engineer {job_id}</span><span aria-hidden="true">Engineer {job_id}</span></p>
                  <p>Acme</p><p>India (Remote)</p>
                  <button type="button" aria-label="Dismiss Engineer {job_id} job"></button>
                  <p><span>35K INR/month</span></p></div></div>"""
                for job_id in job_ids
            )

        later = "".join(f"<template>{cards(job_ids)}</template>" for job_ids in pages[1:])
        next_button = """<button id="next" data-testid="pagination-controls-next-button-visible">
          <span>Next</span></button>""" if later else ""
        html = f"""<html><body><div id="list">{cards(pages[0])}</div>{later}{next_button}<script>
            const next = document.getElementById('next');
            if (next) next.addEventListener('click', () => setTimeout(() => {{
              const page = document.querySelector('template');
              document.getElementById('list').replaceChildren(page.content);
              page.remove();
              if (!document.querySelector('template')) next.remove();
            }}, 1200));
          </script></body></html>"""
        return {self.search_url: html}

    def test_answers_every_required_field_and_corrects_rejected_ones(self) -> None:
        def choice(kind: str, name: str, option: str) -> str:
            ident = f"{name}-{option}"
            return f"""<div aria-label="{option}"><input id="{ident}" type="{kind}" name="{name}"
              aria-label="{option}" style="position:absolute;opacity:0" /><label for="{ident}"></label></div>
              <p>{option}</p>"""

        self.form_html = f"""
          <dialog open data-testid="dialog"><h2>Apply to Acme</h2><div id="questions">
            <div class="q"><p>Can you work in Pune?*</p><fieldset role="radiogroup">
              {choice("radio", "radio-group-_r_1_", "Yes")}{choice("radio", "radio-group-_r_1_", "No")}
              </fieldset><p class="err" data-for="radio"></p></div>
            <div class="q"><p>Which do you know?*</p><fieldset role="group">
              {choice("checkbox", "", "Java")}{choice("checkbox", "", "Python")}{choice("checkbox", "", "Go")}
              </fieldset><p class="err" data-for="checkbox"></p></div>
            <div class="q"><div><input id="terms" type="checkbox" aria-label="I agree to the terms" />
              <label for="terms"></label></div><p>I agree to the terms</p><p class="err" data-for="terms"></p></div>
            <div class="q"><div><input id="news" type="checkbox" aria-label="Send me updates" />
              <label for="news"></label></div><p>Send me updates</p></div>
            <div class="q"><label for="days">Notice period in days*</label><input id="days" type="text" />
              <span id="count">0/100</span><p class="err" data-for="days"></p></div>
            <div class="q"><label for="city">City*</label><input id="city" type="text" role="combobox" />
              <div role="listbox"></div><p class="err" data-for="city"></p></div>
          </div><footer><button type="button" id="send"><span>Submit application</span></button></footer>
          </dialog>"""
        script = """<script>
          let city = '';
          const $ = (s) => document.querySelector(s);
          document.addEventListener('input', (e) => {
            if (e.target.id === 'days') $('#count').textContent = e.target.value.length + '/100';
            if (e.target.id === 'city') setTimeout(() => {
              $('[role=listbox]').innerHTML = '<div role="option">Delhi, India</div><div role="option">Mathura, India</div>';
            }, 700);
          });
          document.addEventListener('click', (e) => {
            if (e.target.getAttribute('role') === 'option') {
              city = e.target.textContent; $('#city').value = city; $('[role=listbox]').innerHTML = '';
            }
            if (!e.target.closest('#send')) return;
            const problems = {
              radio: $('input[type=radio]:checked') ? '' : 'Please make a selection',
              checkbox: $('fieldset[role=group] input:checked') ? '' : 'Please choose at least one',
              terms: $('#terms').checked ? '' : 'This field is required',
              days: /^\\d+$/.test($('#days').value) ? '' : 'Enter a whole number',
              city: city ? '' : 'Please choose a city from the list',
            };
            window.seen = [$('input[type=radio]:checked')?.ariaLabel, city, $('#news').checked,
              Array.from(document.querySelectorAll('fieldset[role=group] input:checked'), (c) => c.ariaLabel).join()];
            setTimeout(() => {
              for (const [key, text] of Object.entries(problems)) $(`[data-for=${key}]`).textContent = text;
              if (!Object.values(problems).some(Boolean)) {
                formSlot.innerHTML = '';
                applySlot.innerHTML = cfg.applied + '<p id="seen">' + JSON.stringify(window.seen) + '</p>';
                document.title = 'SEEN ' + JSON.stringify(window.seen);
              }
            }, 500);
          });</script></body>"""
        asked: list[str] = []

        def choose(question: str, options: list[str] | None) -> str:
            asked.append(question)
            if "Pune" in question:
                self.assertEqual(options, ["Yes", "No"])
                return "No"
            if "Which do you know" in question:
                self.assertEqual(options, ["Java", "Python", "Go"])
                return "Python"
            if "Notice period" in question:
                return "30" if "whole number" in question else "30 Days"
            return "Mathura, Uttar Pradesh" if "City" in question else (options or ["2"])[0]

        titles: list[str] = []
        bot_class = get_bot_class("linkedin")
        finish = bot_class.complete_application

        def complete(bot: Any, page: Any, *args: Any) -> Any:
            result = finish(bot, page, *args)
            titles.append(page.title())
            return result

        job = self.job_page(self.apply_html).replace("</body>", script)
        routes = {**self.listing_routes([["6400001"]]), **self.job_routes({"6400001": job})}
        with (
            patch.object(self, "choose_answer", choose),
            patch.object(bot_class, "complete_application", complete),
        ):
            self.run_bot(routes)

        [saved] = self.store.list_jobs()
        self.assertEqual(saved["status"], "APPLIED", (saved["detail"], asked))
        self.assertEqual(titles, ['SEEN ["No","Mathura, India",false,"Python"]'])
        answers = {qa["question"]: qa["answer"] for qa in saved["qa"]}
        self.assertEqual(len(answers), len(saved["qa"]))
        self.assertEqual(answers["Notice period in days*"], "30")
        self.assertIn("I agree to the terms", answers)
        self.assertNotIn("Send me updates", " ".join(asked))

    def test_corrects_an_answer_rejected_while_typing(self) -> None:
        # LinkedIn shows "Invalid input" before Next is clicked, and the click then changes nothing.
        self.form_html = """
          <dialog open data-testid="dialog"><h2>Apply to Acme</h2>
            <div><p>Please enter your notice period in days*</p><p>Example: 45</p><div>
              <div><input required id="days" type="text" aria-describedby="days-info"
                aria-label="Please enter your notice period in days" /></div>
              <div id="days-info"><p id="err"></p><div><p id="count">0/20</p></div></div></div></div>
            <footer><button type="button" id="send"><span>Next</span></button></footer></dialog>"""
        script = """<script>
          const valid = () => /^\\d+$/.test(document.getElementById('days').value);
          document.addEventListener('input', (e) => {
            document.getElementById('err').textContent = valid() ? '' : 'Invalid input';
            document.getElementById('count').textContent = e.target.value.length + '/20';
          });
          document.addEventListener('click', (e) => {
            if (!e.target.closest('#send') || !valid()) return;
            formSlot.innerHTML = ''; applySlot.innerHTML = cfg.applied;
          });</script></body>"""
        job = self.job_page(self.apply_html).replace("</body>", script)
        routes = {
            **self.listing_routes([["6600001", "6600002"]]),
            **self.job_routes({"6600001": job, "6600002": job}),
        }
        asked: list[str] = []

        def choose(question: str, _options: list[str] | None) -> str:
            asked.append(question)
            # The first job's answer is corrected. The second job's never is, so it must give up.
            return "15" if len(asked) == 2 else "15 Days"

        with patch.object(self, "choose_answer", choose):
            self.run_bot(routes)

        saved = {job["job_id"]: job for job in self.store.list_jobs()}
        self.assertEqual(saved["6600001"]["status"], "APPLIED", saved["6600001"]["detail"])
        self.assertEqual([qa["answer"] for qa in saved["6600001"]["qa"]], ["15"])
        self.assertIn('did not accept "15 Days". Its message: Invalid input', asked[1])
        self.assertEqual(saved["6600002"]["status"], "FAILED")
        self.assertIn("Invalid input", saved["6600002"]["detail"])
        self.assertEqual(len(asked), 4)

    def test_stuck_form_is_reported_and_saved(self) -> None:
        form = self.form_html.replace("data-c-submit", "id='send'").replace(
            "<footer>", "<div><b id='err'></b></div><footer>"
        )
        script = """<script>document.addEventListener('click', (e) => {
          if (e.target.closest('#send')) document.getElementById('err').textContent = 'Upload a portfolio';
        });</script></body>"""
        self.form_html = form
        job = self.job_page(self.apply_html).replace("</body>", script)
        self.run_bot({**self.listing_routes([["6500001"]]), **self.job_routes({"6500001": job})})
        [saved] = self.store.list_jobs()
        self.assertEqual(saved["status"], "FAILED")
        self.assertIn("Upload a portfolio", saved["detail"])
        saved_page = Path(self._tmp.name) / "captures" / "linkedin" / "failed-6500001.html"
        self.assertIn("Upload a portfolio", saved_page.read_text(encoding="utf-8"))

    def test_never_applies_while_another_job_is_showing(self) -> None:
        wrong_job = self.job_page(self.apply_html).replace("__JOB_ID__", "9999999")
        routes = {**self.listing_routes([["6100001"]]), self.job_url("6100001"): wrong_job}
        self.assertEqual(self.run_bot(routes).applied, 0)
        self.assertEqual(self.statuses(), {"6100001": "FAILED"})

    def test_daily_easy_apply_limit_ends_the_run(self) -> None:
        limited = self.job_page(self.apply_html, description="You reached today's Easy Apply limit.")
        routes = self.listing_routes([["6200001", "6200002"]])
        routes.update(self.job_routes({"6200001": limited, "6200002": limited}))
        self.assertIn("Easy Apply limit", self.run_bot(routes).stopped_reason)
        self.assertEqual(self.statuses(), {})


class InternshalaContractTests(PlatformContract, unittest.TestCase):
    """The real job page is the results page, so here each job gets a results page of its own."""

    platform_id = "internshala"
    search_url = "https://internshala.com/internships/engineer-internship"
    _card = """<div class="container-fluid individual_internship easy_apply" internshipid="__JOB_ID__">
      <a class="job-title-href" href="/internship/detail/engineer__JOB_ID__">Engineer __JOB_ID__</a>
      <p class="company-name">Acme</p><div class="locations">Work from home</div>
      <span class="stipend">10,000 /month</span></div>"""
    apply_html = f'<div id="internship_list_container" data-c-apply>{_card}</div>'
    external_html = ""
    applied_html = '<div class="application_submitted"><div>Application submitted</div></div>'
    shows_already_applied = False
    error_attrs = 'class="error_toast"'
    form_html = """
      <div id="easy_apply_modal" role="dialog" data-internship_id="__JOB_ID__">
        <div class="job_summary">Role overview</div>
        <div id="form-container" data-c-form><form id="application-form">
          <input id="radio1" name="confirm_availability" type="radio" value="yes" checked />
          <label for="radio1">Yes, I am available to join immediately</label>
          <div class="form-group additional_question">
            <div class="assessment_question">Years of Python?</div>
            <div><textarea id="q1" placeholder="Enter text ..." aria-required="true"></textarea>
              <label for="q1" class="form-error" style="display:none"></label></div></div>
          <input type="submit" id="submit" value="Submit" data-c-submit />
        </form></div></div>"""
    login_html = '<button class="login-cta" data-toggle="modal">Login</button>'

    def setUp(self) -> None:
        super().setUp()

        def job_page_url(_bot: Any, card: JobCard) -> str:
            return self.job_url(card.job_id)

        patcher = patch.object(get_bot_class("internshala"), "job_page_url", job_page_url)
        patcher.start()
        self.addCleanup(patcher.stop)

    def job_url(self, job_id: str) -> str:
        return f"{self.search_url}/only-{job_id}"

    def listing_routes(self, pages: list[list[str]]) -> dict[str, str]:
        def cards(job_ids: list[str]) -> str:
            return "".join(self._card.replace("__JOB_ID__", job_id) for job_id in job_ids)

        later = "".join(f"<template>{cards(job_ids)}</template>" for job_ids in pages[1:])
        html = f"""<html><body><div id="internship_list_container">{cards(pages[0])}</div>
          <div style="height:3000px"></div>{later}<script>
            let loading = false;
            document.addEventListener('scroll', () => {{
              const next = document.querySelector('template');
              if (loading || !next) return;
              loading = true;
              setTimeout(() => {{
                document.getElementById('internship_list_container').append(next.content);
                next.remove(); loading = false;
              }}, 1200);
            }});
          </script></body></html>"""
        return {self.search_url: html}

    def test_question_text_reaches_the_answer(self) -> None:
        routes = self.listing_routes([["6300001"]])
        routes.update(self.job_routes({"6300001": self.job_page(self.apply_html)}))
        stats: RunStats = self.run_bot(routes)
        self.assertEqual(stats.applied, 1)
        [saved] = self.store.list_jobs()
        self.assertEqual([qa["question"] for qa in saved["qa"]], ["Years of Python?"])


class TemplateContractTests(PlatformContract, unittest.TestCase):
    """Keeps the add-platform skill's template working, registered only while these tests run."""

    platform_id = "examplejobs"
    search_url = "https://www.examplejobs.com/search?q=python"
    apply_html = "<button data-c-apply>Apply</button>"
    external_html = '<a href="https://acme.com/jobs/1">Apply on company site</a>'
    applied_html = '<p data-status="applied">Application sent</p>'
    form_html = """
      <div role="dialog" data-c-form>
        <label for="exp">Years of Python</label><input id="exp" type="number" />
        <button data-c-submit>Submit</button>
      </div>"""
    login_html = '<form id="login"><input type="password" /></form>'

    @classmethod
    def setUpClass(cls) -> None:
        path = ROOT / ".cursor" / "skills" / "add-platform" / "template.py"
        spec = importlib.util.spec_from_file_location("platform_template", path)
        assert spec is not None and spec.loader is not None
        template = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(template)
        registered = {**platforms._modules(), "examplejobs": template}
        patcher = patch.object(platforms, "_modules", lambda: registered)
        patcher.start()
        cls.addClassCleanup(patcher.stop)
        super().setUpClass()

    def job_url(self, job_id: str) -> str:
        return f"https://www.examplejobs.com/jobs/{job_id}"

    def listing_routes(self, pages: list[list[str]]) -> dict[str, str]:
        routes: dict[str, str] = {}
        for index, job_ids in enumerate(pages):
            cards = "".join(
                f"""<div data-job-id="{job_id}"><a class="job-title" href="/jobs/{job_id}">
                  Engineer {job_id}</a><span class="company">Acme</span></div>"""
                for job_id in job_ids
            )
            has_next = index + 1 < len(pages)
            next_link = f'<a rel="next" href="{self.search_url}&page={index + 2}">Next</a>' if has_next else ""
            url = self.search_url if index == 0 else f"{self.search_url}&page={index + 1}"
            routes[url] = f"<html><body>{cards}{next_link}</body></html>"
        return routes

    def test_fills_every_step_of_a_long_form(self) -> None:
        second_step = """<div role="dialog" data-c-form><fieldset><legend>Can you relocate?</legend>
          <label><input type="radio" name="r" value="y" />Yes</label>
          <label><input type="radio" name="r" value="n" />No</label></fieldset>
          <button data-c-submit disabled>Submit</button></div>"""
        first_step = """<div role="dialog"><label for="exp">Years of Python</label>
          <input id="exp" type="number" /><button id="next">Next</button></div>"""
        self.form_html = first_step
        job = self.job_page(self.apply_html).replace(
            "</body>",
            f"""<template id="second">{second_step}</template><script>
              document.addEventListener('click', (e) => {{
                if (e.target.id === 'next') setTimeout(() => {{
                  formSlot.innerHTML = document.getElementById('second').innerHTML;
                }}, 1000);
                if (e.target.name === 'r') setTimeout(() => {{
                  document.querySelector('[data-c-submit]').disabled = false;
                }}, 600);
              }});</script></body>""",
        )
        routes = {**self.listing_routes([["6000001"]]), self.job_url("6000001"): job}
        self.run_bot(routes)
        [saved] = self.store.list_jobs()
        self.assertEqual(saved["status"], "APPLIED", saved["detail"])
        self.assertEqual([qa["question"] for qa in saved["qa"]], ["Years of Python", "Can you relocate?"])


class EveryPlatformIsCoveredTests(unittest.TestCase):
    def test_every_registered_platform_runs_the_contract(self) -> None:
        covered = {cls.platform_id for cls in PlatformContract.__subclasses__()}
        self.assertEqual(covered - {TemplateContractTests.platform_id}, set(platform_ids()))


if __name__ == "__main__":
    unittest.main()
