from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy.orm import Session

from relay.db.models import SyncCheckpoint, SyncStatus, WhatsAppGroup
from relay.services.sync_service import compute_sync_window_start, run_reconciliation


class FakeRequester:
    def __init__(self, fail_times: int = 0) -> None:
        self.fail_times = fail_times
        self.calls: list[dict] = []

    def request_group_history(
        self,
        *,
        external_group_id: str,
        anchor_message_id: str,
        anchor_from_me: bool,
        anchor_timestamp_sec: int,
        count: int,
    ) -> None:
        self.calls.append(
            {
                "external_group_id": external_group_id,
                "anchor_message_id": anchor_message_id,
                "count": count,
            }
        )
        if len(self.calls) <= self.fail_times:
            raise RuntimeError("transient network error")


def test_weekend_checkpoint_window_preserves_sunday(monitored_group: WhatsAppGroup) -> None:
    saturday_sync = datetime(2026, 12, 26, 6, 0, tzinfo=UTC)  # 11:00 PKT Saturday
    cp = SyncCheckpoint(
        group_id=monitored_group.id,
        last_successful_sync_at=saturday_sync,
        last_sync_status=SyncStatus.SUCCESS.value,
    )
    window_start = compute_sync_window_start(cp, overlap_minutes=15)
    assert window_start == datetime(2026, 12, 26, 5, 45, tzinfo=UTC)


def test_reconciliation_does_not_advance_checkpoint_on_failure(
    db_session: Session, monitored_group: WhatsAppGroup
) -> None:
    old_sync = datetime(2026, 12, 26, 6, 0, tzinfo=UTC)
    cp = SyncCheckpoint(
        group_id=monitored_group.id,
        last_successful_sync_at=old_sync,
        last_processed_message_id="anchor-1",
        last_processed_message_ts=old_sync,
        last_sync_status=SyncStatus.SUCCESS.value,
    )
    db_session.add(cp)
    db_session.commit()

    summary = run_reconciliation(db_session, requester=FakeRequester(fail_times=10), max_retries=1)
    assert summary == {"total": 1, "success": 0, "partial": 0, "failed": 1}

    db_session.refresh(cp)
    assert cp.last_successful_sync_at == old_sync
    assert cp.last_sync_status == SyncStatus.FAILED.value
    assert "transient network error" in (cp.last_error or "")


def test_reconciliation_retries_and_succeeds(
    db_session: Session, monitored_group: WhatsAppGroup
) -> None:
    old_sync = datetime(2026, 12, 26, 6, 0, tzinfo=UTC)
    cp = SyncCheckpoint(
        group_id=monitored_group.id,
        last_successful_sync_at=old_sync,
        last_processed_message_id="anchor-1",
        last_processed_message_ts=old_sync,
        last_sync_status=SyncStatus.SUCCESS.value,
    )
    db_session.add(cp)
    db_session.commit()

    req = FakeRequester(fail_times=1)
    summary = run_reconciliation(db_session, requester=req, max_retries=2)
    assert summary == {"total": 1, "success": 1, "partial": 0, "failed": 0}
    assert len(req.calls) == 2

    db_session.refresh(cp)
    assert cp.last_sync_status == SyncStatus.SUCCESS.value
    assert cp.last_successful_sync_at is not None and cp.last_successful_sync_at > old_sync
    assert cp.last_error is None
