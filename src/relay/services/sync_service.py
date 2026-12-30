from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from relay.config import get_settings
from relay.db.base import ensure_utc, utc_now
from relay.db.models import SyncCheckpoint, SyncStatus, WhatsAppGroup

logger = logging.getLogger(__name__)


class HistorySyncRequester(Protocol):
    def request_group_history(
        self,
        *,
        external_group_id: str,
        anchor_message_id: str,
        anchor_from_me: bool,
        anchor_timestamp_sec: int,
        count: int,
    ) -> None: ...


def compute_sync_window_start(
    checkpoint: SyncCheckpoint | None,
    *,
    overlap_minutes: int | None = None,
) -> datetime | None:
    """Compute the earliest timestamp to reconcile for a group.

    Never resets across day or weekend boundaries: if the last successful sync
    was Saturday 11:00 AM, Monday's window starts before Saturday 11:00 AM
    minus the overlap window, covering all of Sunday automatically.
    """
    if checkpoint is None or checkpoint.last_successful_sync_at is None:
        return None
    overlap = overlap_minutes if overlap_minutes is not None else get_settings().sync_overlap_minutes
    last_sync = ensure_utc(checkpoint.last_successful_sync_at)
    assert last_sync is not None
    return last_sync - timedelta(minutes=max(0, overlap))


def get_or_create_checkpoint(db: Session, group_id: int) -> SyncCheckpoint:
    checkpoint = db.execute(
        select(SyncCheckpoint).where(SyncCheckpoint.group_id == group_id)
    ).scalar_one_or_none()
    if checkpoint is None:
        checkpoint = SyncCheckpoint(group_id=group_id, last_sync_status=SyncStatus.NEVER.value)
        db.add(checkpoint)
        db.flush()
    return checkpoint


def mark_sync_started(db: Session, group_id: int) -> SyncCheckpoint:
    cp = get_or_create_checkpoint(db, group_id)
    cp.last_sync_status = SyncStatus.RUNNING.value
    cp.updated_at = utc_now()
    db.flush()
    return cp


def mark_sync_success(
    db: Session,
    group_id: int,
    *,
    completed_at: datetime | None = None,
) -> SyncCheckpoint:
    """Advance checkpoint timestamp ONLY after successful processing."""
    cp = get_or_create_checkpoint(db, group_id)
    cp.last_successful_sync_at = ensure_utc(completed_at) or utc_now()
    cp.last_sync_status = SyncStatus.SUCCESS.value
    cp.last_error = None
    cp.updated_at = utc_now()
    db.flush()
    return cp


def mark_sync_failed(db: Session, group_id: int, error: str) -> SyncCheckpoint:
    """Record failure WITHOUT advancing `last_successful_sync_at`."""
    cp = get_or_create_checkpoint(db, group_id)
    cp.last_sync_status = SyncStatus.FAILED.value
    cp.last_error = error[:2000]
    cp.updated_at = utc_now()
    db.flush()
    return cp


def mark_sync_partial(db: Session, group_id: int, note: str) -> SyncCheckpoint:
    """Record partial sync (e.g., no anchor message yet for on-demand backfill)."""
    cp = get_or_create_checkpoint(db, group_id)
    cp.last_sync_status = SyncStatus.PARTIAL.value
    cp.last_error = note[:2000]
    cp.updated_at = utc_now()
    db.flush()
    return cp


def run_reconciliation(
    db: Session,
    requester: HistorySyncRequester | None = None,
    *,
    history_count: int = 50,
    max_retries: int = 2,
) -> dict[str, int]:
    """Reconcile all monitored groups using checkpoint anchors and overlap windows.

    Honest protocol note: WhatsApp does NOT expose arbitrary date-range history
    queries for linked companion devices. On-demand backfill requests older
    messages anchored on a known message ID (and requires the primary phone
    to be online). Missed messages during normal downtime are also replayed
    automatically by WhatsApp's offline queue on reconnect.
    """
    monitored = db.execute(
        select(WhatsAppGroup).where(
            WhatsAppGroup.is_monitored.is_(True),
            WhatsAppGroup.is_community.is_(False),
        )
    ).scalars().all()

    summary = {"total": len(monitored), "success": 0, "partial": 0, "failed": 0}
    now = utc_now()

    for group in monitored:
        cp = mark_sync_started(db, group.id)
        db.commit()

        window_start = compute_sync_window_start(cp)
        logger.info(
            "Starting group reconciliation",
            extra={
                "group_id": group.id,
                "external_group_id": group.external_group_id,
                "window_start": window_start.isoformat() if window_start else None,
                "has_anchor": bool(cp.last_processed_message_id and cp.last_processed_message_ts),
            },
        )

        if requester is None:
            mark_sync_partial(
                db,
                group.id,
                "WhatsApp client not connected; checkpoint preserved without advancing.",
            )
            db.commit()
            summary["partial"] += 1
            continue

        if not cp.last_processed_message_id or not cp.last_processed_message_ts:
            # No anchor message yet — cannot call request_history_sync.
            mark_sync_partial(
                db,
                group.id,
                "No anchor message yet for on-demand history sync; waiting for real-time/offline message.",
            )
            db.commit()
            summary["partial"] += 1
            continue

        anchor_ts = ensure_utc(cp.last_processed_message_ts)
        assert anchor_ts is not None
        last_exc: Exception | None = None
        for attempt in range(1, max_retries + 2):
            try:
                requester.request_group_history(
                    external_group_id=group.external_group_id,
                    anchor_message_id=cp.last_processed_message_id,
                    anchor_from_me=cp.last_processed_message_from_me,
                    anchor_timestamp_sec=int(anchor_ts.timestamp()),
                    count=history_count,
                )
                mark_sync_success(db, group.id, completed_at=now)
                db.commit()
                summary["success"] += 1
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "Reconciliation attempt failed",
                    extra={
                        "group_id": group.id,
                        "attempt": attempt,
                        "error": str(exc),
                    },
                )
        if last_exc is not None:
            mark_sync_failed(db, group.id, str(last_exc))
            db.commit()
            summary["failed"] += 1

    return summary
