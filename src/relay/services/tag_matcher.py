from __future__ import annotations

import re

ISSUE_TAG_PATTERN = re.compile(r"^#[A-Za-z0-9]+$")


def validate_issue_tag(tag: str) -> str:
    """Validate and normalize a configurable issue tag.

    Rules:
    - Must begin with `#`.
    - After `#`, only English ASCII letters and digits are allowed.
    - No spaces or special characters.
    """
    cleaned = tag.strip()
    if not ISSUE_TAG_PATTERN.fullmatch(cleaned):
        raise ValueError(
            "Issue tag must start with '#' followed only by English letters and numbers (no spaces or special characters)."
        )
    return cleaned


def matches_leading_tag(text: str, issue_tag: str) -> bool:
    """Return True if `text` starts with `issue_tag` as a standalone token.

    Allows leading whitespace, matches case-insensitively, and rejects partial
    prefix matches (e.g., `#issues` does NOT match `#issue`, and `foo #issue`
    does NOT match `#issue`).
    """
    if not text or not issue_tag:
        return False
    escaped = re.escape(issue_tag.strip())
    # End of string or whitespace / common punctuation separating the token from body
    pattern = rf"^\s*{escaped}(?=$|\s|[:\-.,;!?)])"
    return re.match(pattern, text, flags=re.IGNORECASE) is not None


def extract_issue_title(text: str, issue_tag: str, max_length: int = 120) -> str:
    """Derive a readable issue title from the initial message without losing content."""
    stripped = text.strip()
    escaped = re.escape(issue_tag.strip())
    without_tag = re.sub(
        rf"^{escaped}(?:\s*[:\-]\s*|\s+|$)",
        "",
        stripped,
        count=1,
        flags=re.IGNORECASE,
    ).strip()
    first_line = (without_tag or stripped).splitlines()[0].strip()
    return _truncate(first_line, max_length)


def _truncate(text: str, max_length: int) -> str:
    if len(text) <= max_length:
        return text
    return text[: max_length - 1].rstrip() + "…"


def is_bare_tag_title(title: str, issue_tag: str) -> bool:
    """Return True when `title` is only the issue tag plus optional `:`/`-`/whitespace.

    Such titles come from tag-only opening messages (e.g. `#issue`, `#ISSUE:`),
    and should be replaced by the first real follow-up text.
    """
    if not issue_tag.strip():
        return False
    escaped = re.escape(issue_tag.strip())
    return re.fullmatch(rf"\s*{escaped}[\s:\-]*", title or "", flags=re.IGNORECASE) is not None


def extract_followup_title(text: str, max_length: int = 120) -> str | None:
    """Return the first non-empty line of `text`, trimmed and truncated, or None."""
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped:
            return _truncate(stripped, max_length)
    return None
