"""Static description of a job platform. Must not import anything else from `src`."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlparse

_ID_RE = re.compile(r"^[a-z][a-z0-9]*$")
_RESERVED_IDS = frozenset({"all", "both"})
_MARKDOWN_LINK_RE = re.compile(r"^\[([^\]]+)\]\((https?://[^)\s]+)\)$")
_NON_WEB_SCHEMES = frozenset({"about", "javascript", "data", "blob", ""})


@dataclass(frozen=True, slots=True)
class PlatformSpec:
    """Everything the store, server, Gemini prompts, and UI need to know about a platform.

    Set `feed_url` when the platform crawls the logged-in feed. Leave it empty when the
    user must paste a search URL.
    """

    id: str
    label: str
    hosts: tuple[str, ...]
    login_url: str
    logged_in_check: Callable[[str], bool]
    feed_url: str = ""
    url_placeholder: str = ""
    pages_label: str = "Max Pages"
    note: str = ""
    accent: str = "#a1a1aa"
    order: int = 100
    auth_filename: str = ""
    headless_env_fallback: str = ""

    def __post_init__(self) -> None:
        if not _ID_RE.match(self.id) or self.id in _RESERVED_IDS:
            raise ValueError(f"Invalid platform id {self.id!r}")
        if not self.hosts:
            raise ValueError(f"Platform {self.id!r} needs at least one host")

    @property
    def needs_search_url(self) -> bool:
        return not self.feed_url

    @property
    def auth_file_name(self) -> str:
        return self.auth_filename or f"{self.id}_auth.json"

    @property
    def headless_env_key(self) -> str:
        return f"{self.id.upper()}_HEADLESS"

    def owns_host(self, host: str) -> bool:
        cleaned = (host or "").lower().split(":", 1)[0]
        return any(cleaned == h or cleaned.endswith(f".{h}") for h in self.hosts)

    def is_external_url(self, url: str) -> bool:
        """True only for real web URLs that leave this platform (not about:blank, relative, etc.)."""
        parsed = urlparse(url or "")
        if parsed.scheme in _NON_WEB_SCHEMES or not parsed.netloc:
            return False
        return not self.owns_host(parsed.netloc)

    def resolve_listing_url(self, raw_url: str = "") -> str:
        """Return the URL to crawl, validating pasted search URLs."""
        if self.feed_url:
            return self.feed_url
        cleaned = (raw_url or "").strip()
        match = _MARKDOWN_LINK_RE.match(cleaned)
        if match:
            cleaned = match.group(2).strip()
        if not cleaned:
            raise ValueError(f"Enter your {self.label} job search URL first.")
        if not cleaned.startswith(("http://", "https://")):
            cleaned = f"https://{cleaned}"
        host = urlparse(cleaned).netloc
        if not host:
            raise ValueError(f"Please enter a valid {self.label} URL.")
        if not self.owns_host(host):
            raise ValueError(f"URL must be a {self.hosts[0]} link.")
        return cleaned

    def to_public_dict(self) -> dict[str, Any]:
        """JSON-safe description used by the frontend."""
        return {
            "id": self.id,
            "label": self.label,
            "needs_search_url": self.needs_search_url,
            "url_placeholder": self.url_placeholder,
            "pages_label": self.pages_label,
            "note": self.note,
            "accent": self.accent,
        }
