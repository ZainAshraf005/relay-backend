from __future__ import annotations

import pytest

from relay.services.tag_matcher import extract_issue_title, matches_leading_tag, validate_issue_tag


@pytest.mark.parametrize("tag", ["#issue", "#bug", "#vinc", "#support", "#Bug2026", "#a1"])
def test_validate_issue_tag_valid(tag: str) -> None:
    assert validate_issue_tag(f"  {tag}  ") == tag


@pytest.mark.parametrize(
    "bad_tag",
    [
        "",
        "issue",
        "#",
        "#issue bug",
        "#issue-1",
        "#issue_1",
        "#issue!",
        "##issue",
        "#مشكلة",
    ],
)
def test_validate_issue_tag_invalid(bad_tag: str) -> None:
    with pytest.raises(ValueError):
        validate_issue_tag(bad_tag)


@pytest.mark.parametrize(
    ("text", "tag", "expected"),
    [
        ("#issue POS is down", "#issue", True),
        ("   #ISSUE POS is down", "#issue", True),
        ("\n\t#Issue: printer offline", "#issue", True),
        ("#vinc", "#vinc", True),
        ("#issues POS is down", "#issue", False),
        ("#issue123 POS is down", "#issue", False),
        ("Heads up #issue POS is down", "#issue", False),
        ("POS is down", "#issue", False),
        ("#bug POS is down", "#issue", False),
        ("#vinc login failed", "#vinc", True),
    ],
)
def test_matches_leading_tag(text: str, tag: str, expected: bool) -> None:
    assert matches_leading_tag(text, tag) is expected


def test_extract_issue_title() -> None:
    assert extract_issue_title("  #issue: POS not invoicing at Branch 12", "#issue") == (
        "POS not invoicing at Branch 12"
    )
    long_msg = "#issue " + ("A" * 200)
    title = extract_issue_title(long_msg, "#issue", max_length=50)
    assert len(title) == 50
    assert title.endswith("…")
