"""Save real pages from a job site so its bot can be written and tested against them.

    python -m src.capture internshala --url https://internshala.com

Opens a normal browser window. The user signs in and clicks around; this tool only saves the page
in front of them when they press Enter. It never clicks, types, or submits. Saved pages have
scripts and personal details removed, and stay in the gitignored `state/captures/` folder.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Any

from playwright.sync_api import BrowserContext, Page, sync_playwright

from src.bot_common import DEFAULT_USER_AGENT, DEFAULT_VIEWPORT
from src.platforms import all_platforms
from src.store import build_paths, load_resume_cache, load_saved_answers

STEPS = (
    ("login", "The sign-in page, before you sign in"),
    ("listing", "Your job search results (sign in first)"),
    ("listing-end", "The bottom of the results, where the next-page or load-more control is"),
    ("job", "A job you can apply to on the site itself. Do not click Apply yet"),
    ("form", "The application form, after clicking Apply. Do NOT submit it"),
    ("job-external", "A job that sends you to the company's own website"),
    ("job-applied", "A job you have already applied to"),
)

# Serializes the live DOM, including open shadow roots, and marks what is not visible.
_SERIALIZE_JS = r"""() => {
  const DROP = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'LINK', 'META', 'BASE']);
  const VOID = new Set(['INPUT', 'IMG', 'BR', 'HR', 'SOURCE', 'WBR', 'AREA', 'COL', 'EMBED', 'TRACK']);
  const DROP_ATTRS = /^(on|style$|src$|srcset$|srcdoc$|nonce$|integrity$|poster$|content$|action$|ping$)/i;
  const KEEP_VALUE = new Set(['radio', 'checkbox', 'button', 'submit']);
  const esc = (s) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');

  const walk = (node) => {
    if (node.nodeType === Node.TEXT_NODE) return esc(node.data);
    if (node.nodeType !== Node.ELEMENT_NODE || DROP.has(node.tagName)) return '';
    const tag = node.tagName.toLowerCase();
    const type = (node.getAttribute('type') || '').toLowerCase();
    let attrs = '';
    for (const { name, value } of node.attributes) {
      if (DROP_ATTRS.test(name) || name === 'value') continue;
      attrs += ` ${name}="${esc(value)}"`;
    }
    if (tag === 'option' || tag === 'button' || (tag === 'input' && KEEP_VALUE.has(type))) {
      if (node.hasAttribute('value')) attrs += ` value="${esc(node.getAttribute('value'))}"`;
    } else if ((tag === 'input' || tag === 'textarea') && type !== 'hidden' && node.value) {
      attrs += ' data-cap-filled="1"';
    }
    if (node.checked) attrs += ' data-cap-checked="1"';
    const rect = node.getBoundingClientRect();
    const style = getComputedStyle(node);
    // `display: contents` elements have no size of their own, but their children are visible.
    const empty = !rect.width && !rect.height && style.display !== 'contents';
    if (style.visibility === 'hidden' || style.display === 'none' || empty) {
      attrs += ' data-cap-hidden="1"';
    }
    if (VOID.has(node.tagName)) return `<${tag}${attrs}>`;

    let inner = '';
    if (node.isContentEditable || node.getAttribute('role') === 'textbox') {
      if (node.textContent.trim()) attrs += ' data-cap-filled="1"';
    } else if (tag !== 'svg' && tag !== 'textarea') {
      if (node.shadowRoot) {
        inner += `<template shadowrootmode="open">${Array.from(node.shadowRoot.childNodes, walk).join('')}</template>`;
      }
      inner += Array.from(node.childNodes, walk).join('');
    }
    return `<${tag}${attrs}>${inner}</${tag}>`;
  };
  return walk(document.documentElement);
}"""

_EMAIL_RE = re.compile(r"[\w.+-]+(?:@|%40)[\w-]+\.[\w.-]+", re.IGNORECASE)
_PROFILE_RE = re.compile(r"(/in/|/u/|/user/|/users/|/profile/)[^/?#\"'\s<]+", re.IGNORECASE)
_MEMBER_RE = re.compile(r"(urn:li:(?:fsd?_)?(?:member|profile|miniProfile)(?::|%3A))[\w-]+", re.IGNORECASE)
# Random-looking values only: long readable links (lowercase words) have to survive.
_LONG_TOKEN_RE = re.compile(
    r"(?=[\w\-+=%.]*[a-z])(?=[\w\-+=%.]*[A-Z])(?=[\w\-+=%.]*\d)[\w\-+=%.]{40,}|\b[0-9a-f]{32,}\b"
)
_PHONE_RE = re.compile(r"(?<![\w-])\+?\d[\d\s().-]{8,}\d(?![\w-])")
_TAG_SPLIT_RE = re.compile(r"(<[^>]*>)")


def personal_terms(resume: dict[str, Any], extra: list[str]) -> list[str]:
    """Names, contacts and the like to remove, longest first so full names go before parts."""
    terms = {str(resume.get(key) or "").strip() for key in ("full_name", "email", "phone")}
    terms.update(term.strip() for term in extra)
    for name in (str(resume.get("full_name") or ""), *extra):
        terms.update(name.split())
    return sorted((t for t in terms if len(t) >= 3), key=len, reverse=True)


def scrub(html: str, terms: list[str]) -> str:
    """Remove personal details from serialized HTML while keeping its structure."""
    html = _EMAIL_RE.sub("[EMAIL]", html)
    html = _MEMBER_RE.sub(r"\1[ID]", html)
    html = _PROFILE_RE.sub(r"\1[PERSON]", html)
    if terms:
        pattern = "|".join(re.escape(term) for term in terms)
        html = re.sub(
            rf"(?<![A-Za-z])(?:{pattern})(?![A-Za-z])", "[PERSONAL]", html, flags=re.IGNORECASE
        )

    parts = _TAG_SPLIT_RE.split(html)
    for index, part in enumerate(parts):
        if part.startswith("<"):
            # Tokens live in attributes. Long class lists contain spaces, so they are kept.
            parts[index] = _LONG_TOKEN_RE.sub("[TOKEN]", part)
        else:
            # Only in text: job ids in attributes also look like phone numbers.
            parts[index] = _PHONE_RE.sub("[PHONE]", part)
    return "".join(parts)


def capture_page(page: Page, terms: list[str]) -> str:
    """Return the page and its frames as one scrubbed HTML document."""
    chunks: list[str] = []
    for frame in page.frames:
        try:
            html = frame.evaluate(_SERIALIZE_JS)
        except Exception:  # noqa: BLE001
            continue  # Detached or still-loading frame.
        url = frame.url.split("?", 1)[0].split("#", 1)[0]
        kind = "page" if frame == page.main_frame else "iframe"
        chunks.append(f"<!-- {kind}: {url} -->\n{html}\n")
    return scrub("\n".join(chunks), terms)


def _choose_page(context: BrowserContext) -> Page | None:
    pages = [page for page in context.pages if not page.is_closed()]
    if len(pages) <= 1:
        return pages[0] if pages else None
    print("  More than one tab is open:")
    for number, page in enumerate(pages, 1):
        print(f"    {number}. {page.url[:100]}")
    raw = input(f"  Which tab? [{len(pages)}] ").strip()
    return pages[int(raw) - 1] if raw.isdigit() and 1 <= int(raw) <= len(pages) else pages[-1]


def _run_steps(context: BrowserContext, out_dir: Path, terms: list[str]) -> int:
    saved = 0
    print("\nFor each step: go to the page in the browser, wait for it to finish loading, then:")
    print("  Enter = save it    s = skip this step    q = finish\n")
    for name, description in STEPS:
        copies = 0
        while True:
            again = " (another one, or s to move on)" if copies else ""
            choice = input(f"[{name}] {description}{again}: ").strip().lower()
            if choice == "q":
                return saved
            if choice == "s":
                break
            page = _choose_page(context)
            if page is None:
                print("  The browser window was closed.")
                return saved
            page.wait_for_timeout(300)
            copies += 1
            path = out_dir / f"{name}-{copies}.html"
            path.write_text(capture_page(page, terms), encoding="utf-8")
            saved += 1
            print(f"  Saved {path.name}")
            if name != "form":  # Forms often have several steps, so keep offering.
                break
    return saved


def main(argv: list[str] | None = None) -> int:
    known = {spec.id: spec for spec in all_platforms()}
    parser = argparse.ArgumentParser(description="Save pages from a job site to build its bot.")
    parser.add_argument("platform", help="Short lowercase id, for example internshala")
    parser.add_argument("--url", help="Page to open first (needed for a new platform)")
    args = parser.parse_args(argv)

    platform = args.platform.strip().lower()
    if not re.fullmatch(r"[a-z][a-z0-9]*", platform):
        parser.error("The platform id can only contain lowercase letters and numbers.")
    spec = known.get(platform)
    start_url = args.url or (spec.login_url if spec else "")
    if not start_url:
        parser.error("Add --url with the site's address, for example --url https://internshala.com")

    paths = build_paths()
    # New platforms use the default session name, so this sign-in also works for the finished bot.
    auth_file = paths.state_dir / (spec.auth_file_name if spec else f"{platform}_auth.json")
    out_dir = paths.state_dir / "captures" / platform
    out_dir.mkdir(parents=True, exist_ok=True)

    resume = (load_resume_cache() or {}).get("parsed") or {}
    print("Your name, email and phone from your resume are removed from saved pages.")
    typed = input("Anything else to remove? (other names or usernames, comma-separated) ").split(",")
    links = [a["answer"] for a in load_saved_answers() if a["answer"].startswith("http")]
    terms = personal_terms(resume, [*typed, *links])

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=False)
        context = browser.new_context(
            storage_state=str(auth_file) if auth_file.exists() else None,
            viewport=DEFAULT_VIEWPORT,
            user_agent=DEFAULT_USER_AGENT,
        )
        context.new_page().goto(start_url, wait_until="domcontentloaded", timeout=45_000)
        try:
            saved = _run_steps(context, out_dir, terms)
            if input("Keep this sign-in for the bot? [Y/n] ").strip().lower() != "n":
                context.storage_state(path=str(auth_file))
        finally:
            browser.close()

    print(f"\nSaved {saved} page(s) to {out_dir}")
    print("Have a quick look through them before sharing them with anyone.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
