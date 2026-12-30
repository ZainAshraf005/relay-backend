from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from relay.db.base import ensure_utc, utc_now
from relay.db.models import (
    AppSettings,
    Issue,
    IssueMessage,
    IssueStatus,
    LidMapping,
    SyncCheckpoint,
    WhatsAppGroup,
)
from relay.services.tag_matcher import (
    extract_followup_title,
    extract_issue_title,
    is_bare_tag_title,
    matches_leading_tag,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class IncomingMessage:
    external_message_id: str
    external_group_id: str
    sender_id: str
    sender_alt_id: str | None
    sender_name: str | None
    message_text: str | None
    whatsapp_timestamp: datetime
    is_from_me: bool = False
    message_kind: str = "text"
    received_at: datetime | None = None


class ProcessingAction(StrEnum):
    IGNORED_EMPTY = "ignored_empty"
    IGNORED_UNMONITORED = "ignored_unmonitored"
    IGNORED_DUPLICATE = "ignored_duplicate"
    IGNORED_NO_MATCH = "ignored_no_match"
    CREATED_ISSUE = "created_issue"
    APPENDED_MESSAGE = "appended_message"


@dataclass(frozen=True, slots=True)
class ProcessingResult:
    action: ProcessingAction
    issue_id: int | None = None
    message_id: int | None = None
    reason: str | None = None


def upsert_lid_mapping(db: Session, lid_jid: str | None, pn_jid: str | None) -> None:
    if not lid_jid or not pn_jid:
        return
    if "@lid" not in lid_jid:
        return
    existing = db.get(LidMapping, lid_jid)
    if existing is None:
        db.add(LidMapping(lid_jid=lid_jid, pn_jid=pn_jid))
    elif existing.pn_jid != pn_jid:
        existing.pn_jid = pn_jid


def resolve_canonical_sender_id(
    db: Session,
    sender_id: str,
    sender_alt_id: str | None,
) -> str:
    """Normalize sender identity across WhatsApp @lid and @s.whatsapp.net addressing.

    Phase 1 POC showed `addressing_mode=2` groups often emit `@lid` with
    `sender_alt_jid=null`. We prefer phone-number JIDs when known (via
    `sender_alt_id` or `lid_mappings`), and deterministically fall back to the
    normalized raw JID otherwise.
    """
    raw = (sender_id or "").strip()
    alt = (sender_alt_id or "").strip() or None

    if alt and "@s.whatsapp.net" in alt:
        if "@lid" in raw:
            upsert_lid_mapping(db, raw, alt)
        return alt

    if "@lid" in raw:
        mapping = db.get(LidMapping, raw)
        if mapping is not None and mapping.pn_jid:
            return mapping.pn_jid
    return raw


def _get_or_create_settings(db: Session) -> AppSettings:
    settings = db.execute(select(AppSettings).order_by(AppSettings.id.asc())).scalars().first()
    if settings is None:
        settings = AppSettings(
            issue_tag="#issue",
            grouping_window_minutes=30,
            daily_sync_time="11:00",
            timezone="Asia/Karachi",
        )
        db.add(settings)
        db.flush()
    return settings


def _update_checkpoint_anchor(
    db: Session,
    *,
    group_id: int,
    external_message_id: str,
    is_from_me: bool,
    msg_ts: datetime,
) -> None:
    checkpoint = db.execute(
        select(SyncCheckpoint).where(SyncCheckpoint.group_id == group_id)
    ).scalar_one_or_none()
    if checkpoint is None:
        checkpoint = SyncCheckpoint(
            group_id=group_id,
            last_processed_message_id=external_message_id,
            last_processed_message_from_me=is_from_me,
            last_processed_message_ts=msg_ts,
        )
        db.add(checkpoint)
        return

    current_ts = ensure_utc(checkpoint.last_processed_message_ts)
    if current_ts is None or msg_ts >= current_ts:
        checkpoint.last_processed_message_id = external_message_id
        checkpoint.last_processed_message_from_me = is_from_me
        checkpoint.last_processed_message_ts = msg_ts


def _find_matching_issue_for_followup(
    db: Session,
    *,
    group_id: int,
    canonical_sender_id: str,
    msg_ts: datetime,
    window: timedelta,
) -> Issue | None:
    """Find the most appropriate issue for a non-tagged follow-up message.

    Handles both normal in-order arrivals and out-of-order replays:
    - Looks at issues created by the same sender in the same group whose
      `created_at` is at or before `msg_ts`.
    - Measures the inactivity window from the most recent qualifying message
      in that issue **before or at `msg_ts`**, so a delayed/out-of-order message
      still attaches to the right historical issue without breaking newer ones.
    """
    candidates = db.execute(
        select(Issue)
        .where(
            Issue.source_group_id == group_id,
            Issue.created_by_sender_id == canonical_sender_id,
            Issue.created_at <= msg_ts,
        )
        .order_by(Issue.created_at.desc(), Issue.id.desc())
        .limit(10)
    ).scalars().all()

    if not candidates:
        return None

    for issue in candidates:
        # Find the latest message on this issue at or before msg_ts
        last_prior_ts = db.execute(
            select(IssueMessage.whatsapp_timestamp)
            .where(
                IssueMessage.issue_id == issue.id,
                IssueMessage.whatsapp_timestamp <= msg_ts,
            )
            .order_by(IssueMessage.whatsapp_timestamp.desc(), IssueMessage.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        anchor_ts = ensure_utc(last_prior_ts) or ensure_utc(issue.last_message_at)
        if anchor_ts is None:
            continue
        if (msg_ts - anchor_ts) <= window:
            return issue
        # Only inspect the immediately preceding issue in time; if a newer
        # tagged issue already started before msg_ts and timed out, do NOT
        # reach further back into an older issue.
        break
    return None


def process_incoming_message(db: Session, incoming: IncomingMessage) -> ProcessingResult:
    """Process one incoming WhatsApp message transactionally and idempotently.

    Caller owns commit/rollback of the outer transaction (or this helper uses a
    savepoint for IntegrityError safety when handling duplicate races).
    """
    # CRITICAL Phase 1 finding: WhatsApp/neonize emits empty `kind="other"`
    # envelopes with the SAME external_message_id ~20ms before the decrypted
    # text payload. Always discard empty/non-content envelopes BEFORE checking
    # or recording external_message_id!
    text = (incoming.message_text or "").strip()
    if not text:
        return ProcessingResult(
            action=ProcessingAction.IGNORED_EMPTY,
            reason="Empty or non-content WhatsApp envelope",
        )

    group = db.execute(
        select(WhatsAppGroup).where(WhatsAppGroup.external_group_id == incoming.external_group_id)
    ).scalar_one_or_none()
    if group is None or not group.is_monitored:
        return ProcessingResult(
            action=ProcessingAction.IGNORED_UNMONITORED,
            reason="Group is not monitored",
        )

    # Deduplicate on external_message_id before any mutation.
    existing_msg = db.execute(
        select(IssueMessage.id, IssueMessage.issue_id).where(
            IssueMessage.external_message_id == incoming.external_message_id
        )
    ).first()
    if existing_msg is not None:
        return ProcessingResult(
            action=ProcessingAction.IGNORED_DUPLICATE,
            issue_id=existing_msg.issue_id,
            message_id=existing_msg.id,
            reason="Duplicate external_message_id",
        )

    msg_ts = ensure_utc(incoming.whatsapp_timestamp) or utc_now()
    received_at = ensure_utc(incoming.received_at) or utc_now()
    app_settings = _get_or_create_settings(db)
    canonical_sender_id = resolve_canonical_sender_id(
        db, incoming.sender_id, incoming.sender_alt_id
    )
    sender_name = (incoming.sender_name or "").strip() or None

    is_new_issue = matches_leading_tag(text, app_settings.issue_tag)
    target_issue: Issue | None = None
    action: ProcessingAction

    if is_new_issue:
        action = ProcessingAction.CREATED_ISSUE
    else:
        window = timedelta(minutes=max(1, int(app_settings.grouping_window_minutes)))
        target_issue = _find_matching_issue_for_followup(
            db,
            group_id=group.id,
            canonical_sender_id=canonical_sender_id,
            msg_ts=msg_ts,
            window=window,
        )
        if target_issue is None:
            return ProcessingResult(
                action=ProcessingAction.IGNORED_NO_MATCH,
                reason="Message does not match issue tag or active follow-up window",
            )
        action = ProcessingAction.APPENDED_MESSAGE

    try:
        with db.begin_nested():
            if is_new_issue:
                target_issue = Issue(
                    title=extract_issue_title(text, app_settings.issue_tag),
                    initial_message=incoming.message_text.strip() if incoming.message_text else text,
                    source_group_id=group.id,
                    created_by_sender_id=canonical_sender_id,
                    created_by_sender_name=sender_name,
                    status=IssueStatus.OPEN.value,
                    created_at=msg_ts,
                    updated_at=utc_now(),
                    last_message_at=msg_ts,
                )
                db.add(target_issue)
                db.flush()
            else:
                assert target_issue is not None
                current_last = ensure_utc(target_issue.last_message_at)
                if current_last is None or msg_ts > current_last:
                    target_issue.last_message_at = msg_ts
                if not target_issue.created_by_sender_name and sender_name:
                    target_issue.created_by_sender_name = sender_name
                if is_bare_tag_title(target_issue.title, app_settings.issue_tag):
                    promoted_title = extract_followup_title(text)
                    if promoted_title is not None:
                        target_issue.title = promoted_title
                target_issue.updated_at = utc_now()

            issue_message = IssueMessage(
                issue_id=target_issue.id,
                external_message_id=incoming.external_message_id,
                sender_id=canonical_sender_id,
                sender_alt_id=incoming.sender_alt_id,
                sender_name=sender_name,
                message_text=incoming.message_text if incoming.message_text is not None else text,
                whatsapp_timestamp=msg_ts,
                received_at=received_at,
                created_at=utc_now(),
            )
            db.add(issue_message)
            db.flush()

            _update_checkpoint_anchor(
                db,
                group_id=group.id,
                external_message_id=incoming.external_message_id,
                is_from_me=incoming.is_from_me,
                msg_ts=msg_ts,
            )
            db.flush()

        logger.info(
            "Processed WhatsApp message",
            extra={
                "action": action.value,
                "issue_id": target_issue.id,
                "external_message_id": incoming.external_message_id,
                "group_id": group.id,
                "sender_id": canonical_sender_id,
            },
        )
        return ProcessingResult(
            action=action,
            issue_id=target_issue.id,
            message_id=issue_message.id,
        )
    except IntegrityError:
        logger.info(
            "Duplicate message caught by unique constraint",
            extra={"external_message_id": incoming.external_message_id},
        )
        existing = db.execute(
            select(IssueMessage.id, IssueMessage.issue_id).where(
                IssueMessage.external_message_id == incoming.external_message_id
            )
        ).first()
        return ProcessingResult(
            action=ProcessingAction.IGNORED_DUPLICATE,
            issue_id=existing.issue_id if existing else None,
            message_id=existing.id if existing else None,
            reason="Concurrent duplicate external_message_id",
        )
