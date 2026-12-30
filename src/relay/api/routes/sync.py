from __future__ import annotations

from fastapi import APIRouter, Depends, status
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from relay.api.deps import get_current_user, require_admin
from relay.api.schemas import CommandAcceptedOut, SyncCheckpointOut, SyncStatusOut
from relay.db.models import (
    AppSettings,
    CommandStatus,
    SyncStatus,
    User,
    WhatsAppGroup,
    WorkerCommand,
)
from relay.db.session import get_db

router = APIRouter(prefix="/api/sync", tags=["sync"])


@router.get("/status", response_model=SyncStatusOut)
def get_sync_status(
    _user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SyncStatusOut:
    app_settings = db.execute(select(AppSettings).order_by(AppSettings.id.asc())).scalars().first()
    groups = db.execute(
        select(WhatsAppGroup)
        .options(joinedload(WhatsAppGroup.sync_checkpoint))
        .where(WhatsAppGroup.is_monitored.is_(True), WhatsAppGroup.is_community.is_(False))
        .order_by(WhatsAppGroup.group_name.asc())
    ).unique().scalars().all()

    checkpoints = []
    for g in groups:
        cp = g.sync_checkpoint
        checkpoints.append(
            SyncCheckpointOut(
                group_id=g.id,
                group_name=g.group_name,
                external_group_id=g.external_group_id,
                community_name=g.community_name,
                is_joined=g.is_joined,
                last_successful_sync_at=cp.last_successful_sync_at if cp else None,
                last_processed_message_id=cp.last_processed_message_id if cp else None,
                last_processed_message_ts=cp.last_processed_message_ts if cp else None,
                last_sync_status=cp.last_sync_status if cp else SyncStatus.NEVER.value,
                last_error=cp.last_error if cp else None,
                updated_at=cp.updated_at if cp else None,
            )
        )

    return SyncStatusOut(
        daily_sync_time=app_settings.daily_sync_time if app_settings else "11:00",
        timezone=app_settings.timezone if app_settings else "Asia/Karachi",
        checkpoints=checkpoints,
    )


@router.post("/run", response_model=CommandAcceptedOut, status_code=status.HTTP_202_ACCEPTED)
def trigger_sync(
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> CommandAcceptedOut:
    cmd = WorkerCommand(command="sync_now", status=CommandStatus.PENDING.value)
    db.add(cmd)
    db.commit()
    db.refresh(cmd)
    return CommandAcceptedOut(command_id=cmd.id, command=cmd.command, status=cmd.status)
