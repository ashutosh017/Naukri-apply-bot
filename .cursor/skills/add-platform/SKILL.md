---
name: add-platform
description: Adds a job site to this auto-apply bot, or fixes one whose pages changed, using the shared PlatformBot base, page captures, and contract tests. Use when the user asks to add or support a new job platform (LinkedIn, Internshala, Indeed, Instahyre, etc.), or reports that a platform skips jobs, finds no jobs, misses the Apply button, or gets stuck on a form.
---

# Add a job platform

A platform is one file, `src/platforms/<id>.py`, exposing `SPEC` and `Bot`. The server, database,
run order, sign-in, pacing, UI, history filters and Gemini prompts pick it up from there. If you
find yourself editing any of those for one platform, stop: it belongs in the spec or a hook.

## Steps

```
- [ ] 1. Get captured pages
- [ ] 2. Copy template.py to src/platforms/<id>.py and fill it in
- [ ] 3. Add a contract test class using the site's real markup
- [ ] 4. Run the contract, then the full suite
- [ ] 5. Ask the user to do a small first run
```

**1. Captured pages.** Never guess selectors. Look in `state/captures/<id>/`. If it is empty, ask
the user to run this in their own terminal (it needs them to sign in and click around):

```bash
.venv/bin/python -m src.capture <id> --url https://the-site.com
```

It saves pages without scripts or personal details, never submits, and keeps the sign-in for the bot.
`data-cap-hidden`, `data-cap-filled` and `data-cap-checked` were added by the tool: use them to
understand the page, never as selectors.

**2. The platform file.** Start from [template.py](template.py). For most sites only the `SPEC` and
the selectors change. For a simple example of overriding more, read `src/naukri_bot.py`.

- Search link pasted by the user: leave `feed_url` empty. Logged-in feed: set `feed_url`.
- Apply forms with fields and Next/Submit buttons: `complete_form`. Chat-style forms: write
  `complete_application` yourself, and use `scan_fields` / `answer_fields` from `src/form_filler.py`.
- If the site has its own application limit message, return it from `detect_limit`.
- If jobs open in a panel or popup instead of their own page, override `job_page_url` and read the
  job from `self.current_job`. See `linkedin.py` (panel) and `internshala.py` (popup).
- If the page does not link a question to its input, set `data-bot-question` on the input in
  `prepare_form`. Set `data-bot-ignore` on inputs to leave alone.
- Keep `not_found_status = "FAILED"` until the selectors have worked on the live site.

**3. Contract test.** Add a class to `tests/test_platform_contract.py` next to the others. Copy the
snippets from the captures and add only the `data-c-*` markers. A platform without one fails the suite.

Before that, load each captured page in Playwright and check that `extract_cards`, `inspect_apply`,
`scan_fields` and `is_login_page` give the right answer on it. Captures have no scripts or styles, so
hide `data-cap-hidden` elements that have no visible children first.

**4. Test.**

```bash
.venv/bin/python -m unittest tests.test_platform_contract.<Name>ContractTests
.venv/bin/python -m unittest discover -s tests
```

If a site does something new that broke the bot, add it to `tests/platform_contract.py` when it
could happen on any site, or as a platform test when it could not.

**5. First run.** Ask the user to run it with the browser visible and Daily Cap set to 2, then check
the results on the site itself. Do not start a real run yourself: it sends real applications.

## Rules every platform follows

| Problem | Rule |
|---|---|
| Job skipped before the page loaded | `inspect_apply` returns `MISSING` until something definite shows. The base keeps checking for 15s. Return `UNAVAILABLE` only for text saying the job is closed. |
| 0s pacing treated as "don't wait" | Pacing is only the gap between jobs. Waiting for pages never depends on it. |
| Fixed sleeps | Use `self.poll`, `wait_for_new_cards` or `complete_form`. They stop waiting as soon as the page is ready, and when the user clicks Stop. |
| Apply clicked before the page was listening | Return `NOT_OPENED`. The base clicks once more. |
| Form fields or Submit button appear late | `complete_form` waits for the button to exist, and to be enabled. |
| Counted as applied without proof | Return `APPLIED` only when the site says so. A form that closes is not proof. |
| Same job applied to twice | `job_id` is the site's own id from the URL or a data attribute, never a position or title. |
| Next page read before it changed | `load_more` returns only after `wait_for_new_cards`. |
| Applied to the wrong job | When a panel shows the job, `inspect_apply` returns `MISSING` until that job's own id is in it. |
| A question arrives blank | An empty `<label>` hides the real text. Check the labels `scan_fields` returns. |
| Button text not matched | `button:text-is('Next')` fails if the text is in a nested span. Add `button:has(:text-is('Next'))`. |
| Hidden copies of buttons | Use `first_visible`. Mobile and desktop versions are often both in the page. |
| "Applied Jobs" in the menu read as already applied | Scope selectors to the job, and match exact text (`:text-is`). |
| Title contains location and salary | The whole card is often one link. Take the first line. |
| Company saved as a fallback value for every job | A selector is wrong. The contract checks the title and company. |
| CAPTCHA, bot check, or "unusual activity" | Stop the platform and report it. Never solve, bypass, or retry. |
| Session expired | `is_login_page` returns True. The run skips to the next platform and tells the user at the end. |

Users' saved answers are used before the resume, and guesses come last. That happens inside
`self.answer_fn`, so always answer questions through it.
