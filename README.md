# Naukri Auto-Apply

Simple web app that applies to eligible internal Naukri.com jobs from a search URL, skips external websites, and uses the Gemini API to parse your resume and answer sidepanel screening questions (guessing intelligently when a question isn't covered in your resume) — all with human-paced anti-block delays.

## Features

- **Naukri Search URL + `localStorage`**: Paste any Naukri search link; saved automatically in browser `localStorage` with recent URLs.
- **Applies Across Search Pages**: Crawls eligible internal jobs on that search link and ignores jobs that redirect or open external company websites.
- **Gemini Resume Parser & Sidepanel Q&A**: Upload a resume (`.pdf`, `.docx`, `.doc`, `.txt`, `.md`, `.rtf`) or paste text. Gemini parses it once and answers sidepanel questions from it — or makes smart, consistent guesses for out-of-resume questions (CTC, notice period, relocation, etc.).
- **Anti-Block Safety Pacing**:
  - Enforced minimum `2s` floor (`4–8s` default, `2–5s` fast preset) between job applications — never fires rapid bursts.
  - Natural JD reading pauses and a 20–35s breather every 10 applications.
  - Daily 24-hour cap (default `40/day`) and immediate stop if Naukri shows a WAF/CAPTCHA screen.
  - Headed Chromium by default (`HEADLESS=false`) to avoid Akamai headless blocks.

## Setup & Run

```bash
# 1. Install dependencies (if not already installed in .venv)
pip install -r requirements.txt
playwright install chromium

# 2. Configure Gemini API key in .env (or enter it in the web app Settings)
cp .env.example .env

# 3. Start the web app
python app.py --open
```

Then in the browser (`http://127.0.0.1:8000`):
1. Click **Sign in to Naukri**, log in inside the Chromium window, and click **Save Session**.
2. Upload or paste your **Resume** so Gemini can parse it.
3. Paste your **Naukri Job Search URL** and click **Start Applying**.

## Running Tests

```bash
python -m unittest discover -s tests -v
```
