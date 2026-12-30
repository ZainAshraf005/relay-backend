from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from relay.db.models import AppSettings, Issue, IssueMessage, WhatsAppGroup
from relay.services.issue_processor import (
    IncomingMessage,
    ProcessingAction,
    process_incoming_message,
    upsert_lid_mapping,
)


def _ts(hour: int, minute: int, day: int = 30) -> datetime:
    return datetime(2026, 12, day, hour, minute, 0, tzinfo=UTC)


def test_spec_grouping_table_ali_and_ahmed(db_session: Session, monitored_group: WhatsAppGroup) -> None:
    """Replays the exact Ali/Ahmed scenario table from Section 6 of the plan."""
    gid = monitored_group.external_group_id

    # 10:00 Ali: #issue POS is not working -> New issue #1
    r1 = process_incoming_message(
        db_session,
        IncomingMessage("m1", gid, "ali@s.whatsapp.net", None, "Ali", "#issue POS is not working", _ts(10, 0)),
    )
    assert r1.action == ProcessingAction.CREATED_ISSUE
    issue1_id = r1.issue_id

    # 10:05 Ali: It shows an internal error -> Append to #1
    r2 = process_incoming_message(
        db_session,
        IncomingMessage("m2", gid, "ali@s.whatsapp.net", None, "Ali", "It shows an internal error", _ts(10, 5)),
    )
    assert r2.action == ProcessingAction.APPENDED_MESSAGE
    assert r2.issue_id == issue1_id

    # 10:12 Ali: Restarting didn't help -> Append to #1
    r3 = process_incoming_message(
        db_session,
        IncomingMessage("m3", gid, "ali@s.whatsapp.net", None, "Ali", "Restarting didn't help", _ts(10, 12)),
    )
    assert r3.action == ProcessingAction.APPENDED_MESSAGE
    assert r3.issue_id == issue1_id

    # 10:20 Ahmed: Same issue at another branch -> Do NOT append
    r4 = process_incoming_message(
        db_session,
        IncomingMessage("m4", gid, "ahmed@s.whatsapp.net", None, "Ahmed", "Same issue at another branch", _ts(10, 20)),
    )
    assert r4.action == ProcessingAction.IGNORED_NO_MATCH

    # 10:40 Ali: Still not working -> 28 min from 10:12 (most recent msg), NOT 40 min from 10:00!
    r5 = process_incoming_message(
        db_session,
        IncomingMessage("m5", gid, "ali@s.whatsapp.net", None, "Ali", "Still not working", _ts(10, 40)),
    )
    assert r5.action == ProcessingAction.APPENDED_MESSAGE
    assert r5.issue_id == issue1_id

    # 10:45 Ali: #issue Printer is offline -> New issue #2 (overrides active window!)
    r6 = process_incoming_message(
        db_session,
        IncomingMessage("m6", gid, "ali@s.whatsapp.net", None, "Ali", "#issue Printer is offline", _ts(10, 45)),
    )
    assert r6.action == ProcessingAction.CREATED_ISSUE
    assert r6.issue_id != issue1_id

    db_session.commit()

    issues = db_session.execute(select(Issue).order_by(Issue.created_at.asc())).scalars().all()
    assert len(issues) == 2
    assert len(issues[0].messages) == 4
    assert len(issues[1].messages) == 1
    assert issues[0].last_message_at == _ts(10, 40)


def test_inactivity_window_expiry(db_session: Session, monitored_group: WhatsAppGroup) -> None:
    gid = monitored_group.external_group_id
    r1 = process_incoming_message(
        db_session,
        IncomingMessage("e1", gid, "ali@s.whatsapp.net", None, "Ali", "#issue Sync stuck", _ts(9, 0)),
    )
    assert r1.action == ProcessingAction.CREATED_ISSUE

    # 31 minutes later -> outside default 30m window
    r2 = process_incoming_message(
        db_session,
        IncomingMessage("e2", gid, "ali@s.whatsapp.net", None, "Ali", "still stuck", _ts(9, 31)),
    )
    assert r2.action == ProcessingAction.IGNORED_NO_MATCH


def test_duplicate_message_id_is_idempotent(db_session: Session, monitored_group: WhatsAppGroup) -> None:
    gid = monitored_group.external_group_id
    msg = IncomingMessage("dup-1", gid, "ali@s.whatsapp.net", None, "Ali", "#issue Timeout error", _ts(11, 0))
    first = process_incoming_message(db_session, msg)
    second = process_incoming_message(db_session, msg)
    db_session.commit()

    assert first.action == ProcessingAction.CREATED_ISSUE
    assert second.action == ProcessingAction.IGNORED_DUPLICATE
    assert second.issue_id == first.issue_id
    assert len(db_session.execute(select(Issue)).scalars().all()) == 1
    assert len(db_session.execute(select(IssueMessage)).scalars().all()) == 1


def test_empty_envelope_does_not_swallow_real_message(db_session: Session, monitored_group: WhatsAppGroup) -> None:
    """Phase 1 live POC regression test: same external_message_id arrives as
    empty/non-content envelope ~20ms before the real decrypted text."""
    gid = monitored_group.external_group_id
    r_empty = process_incoming_message(
        db_session,
        IncomingMessage("AC5798C5", gid, "996956@lid", None, "Zain", None, _ts(10, 0), message_kind="other"),
    )
    r_real = process_incoming_message(
        db_session,
        IncomingMessage("AC5798C5", gid, "996956@lid", None, "Zain", "#issue Real message", _ts(10, 0), message_kind="text"),
    )
    db_session.commit()

    assert r_empty.action == ProcessingAction.IGNORED_EMPTY
    assert r_real.action == ProcessingAction.CREATED_ISSUE
    assert len(db_session.execute(select(Issue)).scalars().all()) == 1


def test_unmonitored_group_ignored(db_session: Session) -> None:
    unmonitored = WhatsAppGroup(
        external_group_id="120363999999999999@g.us",
        group_name="Casual Chat",
        is_community=False,
        is_joined=True,
        is_monitored=False,
    )
    db_session.add(unmonitored)
    db_session.commit()

    res = process_incoming_message(
        db_session,
        IncomingMessage("u1", unmonitored.external_group_id, "ali@s.whatsapp.net", None, "Ali", "#issue Ignored", _ts(10, 0)),
    )
    assert res.action == ProcessingAction.IGNORED_UNMONITORED


def test_same_sender_different_groups_isolated(db_session: Session, monitored_group: WhatsAppGroup) -> None:
    other = WhatsAppGroup(
        external_group_id="120363000000000002@g.us",
        group_name="Server Escalation",
        is_community=False,
        is_joined=True,
        is_monitored=True,
    )
    db_session.add(other)
    db_session.commit()

    r1 = process_incoming_message(
        db_session,
        IncomingMessage("g1", monitored_group.external_group_id, "ali@s.whatsapp.net", None, "Ali", "#issue POS error", _ts(10, 0)),
    )
    r2 = process_incoming_message(
        db_session,
        IncomingMessage("g2", other.external_group_id, "ali@s.whatsapp.net", None, "Ali", "unrelated follow-up", _ts(10, 5)),
    )
    assert r1.action == ProcessingAction.CREATED_ISSUE
    assert r2.action == ProcessingAction.IGNORED_NO_MATCH


def test_lid_and_pn_resolve_to_same_sender(db_session: Session, monitored_group: WhatsAppGroup) -> None:
    upsert_lid_mapping(db_session, "996956@lid", "923001112222@s.whatsapp.net")
    db_session.commit()

    gid = monitored_group.external_group_id
    r1 = process_incoming_message(
        db_session,
        IncomingMessage("l1", gid, "996956@lid", None, "Zain", "#issue Mobile login fails", _ts(10, 0)),
    )
    r2 = process_incoming_message(
        db_session,
        IncomingMessage("l2", gid, "923001112222@s.whatsapp.net", None, "Zain", "Happens on iOS too", _ts(10, 4)),
    )
    assert r1.action == ProcessingAction.CREATED_ISSUE
    assert r2.action == ProcessingAction.APPENDED_MESSAGE
    assert r2.issue_id == r1.issue_id


def test_out_of_order_followup_attaches_without_regressing_last_message_at(
    db_session: Session, monitored_group: WhatsAppGroup
) -> None:
    gid = monitored_group.external_group_id
    r1 = process_incoming_message(
        db_session,
        IncomingMessage("o1", gid, "ali@s.whatsapp.net", None, "Ali", "#issue API 500", _ts(10, 0)),
    )
    r3 = process_incoming_message(
        db_session,
        IncomingMessage("o3", gid, "ali@s.whatsapp.net", None, "Ali", "Third msg arrived early", _ts(10, 15)),
    )
    r2 = process_incoming_message(
        db_session,
        IncomingMessage("o2", gid, "ali@s.whatsapp.net", None, "Ali", "Second msg arrived late", _ts(10, 5)),
    )
    db_session.commit()

    assert r3.issue_id == r1.issue_id
    assert r2.action == ProcessingAction.APPENDED_MESSAGE
    assert r2.issue_id == r1.issue_id

    issue = db_session.get(Issue, r1.issue_id)
    assert issue is not None
    assert issue.last_message_at == _ts(10, 15)
    assert [m.external_message_id for m in issue.messages] == ["o1", "o2", "o3"]


def test_dynamic_tag_change_no_restart(db_session: Session, monitored_group: WhatsAppGroup) -> None:
    gid = monitored_group.external_group_id
    cfg = db_session.execute(select(AppSettings)).scalar_one()
    cfg.issue_tag = "#vinc"
    db_session.commit()

    r_old = process_incoming_message(
        db_session,
        IncomingMessage("t1", gid, "ali@s.whatsapp.net", None, "Ali", "#issue should not match", _ts(10, 0)),
    )
    r_new = process_incoming_message(
        db_session,
        IncomingMessage("t2", gid, "ali@s.whatsapp.net", None, "Ali", "  #VINC matches", _ts(10, 1)),
    )
    assert r_old.action == ProcessingAction.IGNORED_NO_MATCH
    assert r_new.action == ProcessingAction.CREATED_ISSUE


def _msg(mid: str, gid: str, text: str, ts: datetime) -> IncomingMessage:
    return IncomingMessage(mid, gid, "ali@s.whatsapp.net", None, "Ali", text, ts)


def test_bare_tag_title_promoted_by_first_followup_only(
    db_session: Session, monitored_group: WhatsAppGroup
) -> None:
    gid = monitored_group.external_group_id
    r1 = process_incoming_message(db_session, _msg("bt1", gid, "#issue", _ts(9, 0)))
    assert r1.action == ProcessingAction.CREATED_ISSUE
    issue = db_session.get(Issue, r1.issue_id)
    assert issue.title == "#issue"

    r2 = process_incoming_message(db_session, _msg("bt2", gid, "server is down", _ts(9, 1)))
    assert r2.action == ProcessingAction.APPENDED_MESSAGE and r2.issue_id == r1.issue_id
    db_session.refresh(issue)
    assert issue.title == "server is down"
    assert issue.initial_message == "#issue"

    process_incoming_message(db_session, _msg("bt3", gid, "still down", _ts(9, 2)))
    db_session.refresh(issue)
    assert issue.title == "server is down"


def test_bare_tag_with_colon_promotes_first_line(db_session: Session, monitored_group: WhatsAppGroup) -> None:
    gid = monitored_group.external_group_id
    r1 = process_incoming_message(db_session, _msg("bc1", gid, "#issue:", _ts(9, 0)))
    process_incoming_message(db_session, _msg("bc2", gid, "db timeout\nmore details", _ts(9, 3)))
    issue = db_session.get(Issue, r1.issue_id)
    db_session.refresh(issue)
    assert issue.title == "db timeout"
    assert issue.initial_message == "#issue:"


def test_tagged_title_with_body_is_not_overwritten(db_session: Session, monitored_group: WhatsAppGroup) -> None:
    gid = monitored_group.external_group_id
    r1 = process_incoming_message(db_session, _msg("bn1", gid, "#issue POS down", _ts(9, 0)))
    process_incoming_message(db_session, _msg("bn2", gid, "it shows error 500", _ts(9, 1)))
    issue = db_session.get(Issue, r1.issue_id)
    db_session.refresh(issue)
    assert issue.title == "POS down"
