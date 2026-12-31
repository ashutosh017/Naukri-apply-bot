# Auto-Apply Bot

Local web app that applies to jobs on the platforms you select, one platform after another. It uses
Gemini to read your resume and answer application questions. Jobs that need an external company
website are skipped.

Supported now: **Naukri**, **LinkedIn** (Easy Apply jobs) and **Internshala**, each from a search link
you paste, and **Wellfound**, which uses your logged-in feed.

## Setup

```bash
pip install -r requirements.txt
playwright install chromium
npm --prefix frontend install
npm --prefix frontend run build   # builds the web page; needs Node.js 20.19+ or 22.12+
cp .env.example .env        # add your Gemini API key here, or later in the app
python app.py --open
```

Then, at `http://127.0.0.1:8000`:

1. Upload or paste your **resume**.
2. Fill in **Saved Answers** (salary, notice period, relocation...). These are used first, then your
   resume. Gemini guesses the rest, and the job history marks each guess. Guesses also collect under
   **Needs Review**, where you save the right ones as answers or dismiss them. A guess is never reused
   until you save it, and clearing the history does not remove it.
3. Tick the **platforms** to run, and paste a search link where one is asked for.
4. Click **Start Applying**. If a platform has no saved session, you are asked to sign in first.

## How runs behave

- **Pacing** is set per platform and is 0s by default. It is only the extra gap between jobs: the bot
  always waits for pages, buttons and forms to load, whatever the pacing.
- **Daily Cap** and **Max Pages** are also per platform. 0 means no limit.
- If a session has expired, or a site shows a CAPTCHA or bot check, that platform is skipped, the rest
  still run, and the result list tells you at the end. The bot never tries to get past a bot check.
- **Browser** is Visible by default. Hidden browsers are blocked more often.

Job sites may not allow automated applying and can restrict accounts that do it. Low daily caps and a
few seconds of pacing lower that risk but do not remove it.

## Adding a platform

Ask your coding agent to "add <site> as a platform". It follows
[`.cursor/skills/add-platform/SKILL.md`](.cursor/skills/add-platform/SKILL.md), which has the template,
the known problems, and the tests every platform must pass. It will need real pages from the site,
which you save with:

```bash
.venv/bin/python -m src.capture internshala --url https://internshala.com
```

This opens a browser and tells you which pages to visit. It never clicks or submits anything, and it
removes your personal details from what it saves in `state/captures/`.

## Code layout

| Path | What it does |
|---|---|
| `src/platforms/` | One module per platform, found automatically |
| `src/platform_bot.py` | Base class: job loop, waiting, pacing, caps, blocks, recording |
| `src/form_filler.py` | Finds and fills application form fields |
| `src/runner.py` | Runs the selected platforms in order |
| `src/server.py` | API, and serves the built web page from `frontend/dist/` |
| `frontend/` | Web page: React, TypeScript and Tailwind CSS, built with Vite |
| `src/store.py`, `state/` | History, sessions, resume, saved answers (not in git) |

## Changing the web page

The source is in `frontend/src/`. Run the build again after a change, or use the dev server, which
reloads the page as you edit and sends API calls to `python app.py` on port 8000:

```bash
npm --prefix frontend run dev
```

## Tests

```bash
npm --prefix frontend run build   # the browser tests use the built page, and are skipped without it
python -m unittest discover -s tests
```
