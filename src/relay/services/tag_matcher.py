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
    if len(first_line) <= max_length:
        return first_line
    return first_line[: max_length - 1].rstrip() + "…"
