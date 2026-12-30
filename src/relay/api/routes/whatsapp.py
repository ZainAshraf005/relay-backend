from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from relay.api.deps import get_current_user, require_admin
from relay.api.schemas import (
    CommandAcceptedOut,
    UpdateMonitoringRequest,
    WhatsAppGroupOut,
    WhatsAppQrOut,
    WhatsAppStatusOut,
)
from relay.db.base import ensure_utc, utc_now
from relay.db.models import (
    CommandStatus,
    ConnectionStatus,
    User,
    WhatsAppConnection,
    WhatsAppGroup,
    WorkerCommand,
)
from relay.db.session import get_db

router = APIRouter(prefix="/api/whatsapp", tags=["whatsapp"])


def is_worker_online(heartbeat: datetime | None, now: datetime | None = None) -> bool:
    hb = ensure_utc(heartbeat)
    if hb is None:
        return False
    ref = now or utc_now()
    return (ref - hb) <= timedelta(seconds=60)


def _get_connection(db: Session) -> WhatsAppConnection:
    conn = db.execute(select(WhatsAppConnection).order_by(WhatsAppConnection.id.asc())).scalars().first()
    if conn is None:
        conn = WhatsAppConnection(connection_status=ConnectionStatus.DISCONNECTED.value)
        db.add(conn)
        db.commit()
        db.refresh(conn)
    return conn


def _enqueue_command(db: Session, command: str) -> CommandAcceptedOut:
    cmd = WorkerCommand(command=command, status=CommandStatus.PENDING.value)
    db.add(cmd)
    db.commit()
    db.refresh(cmd)
    return CommandAcceptedOut(command_id=cmd.id, command=cmd.command, status=cmd.status)


@router.get("/status", response_model=WhatsAppStatusOut)
def get_whatsapp_status(
    _user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> WhatsAppStatusOut:
    conn = _get_connection(db)
    has_session = bool(
        conn.account_identifier
        or conn.last_connected_at
        or conn.connection_status == ConnectionStatus.CONNECTED.value
    )
    return WhatsAppStatusOut(
        account_identifier=conn.account_identifier,
        connection_status=conn.connection_status,
        last_connected_at=conn.last_connected_at,
        last_disconnected_at=conn.last_disconnected_at,
        last_error=conn.last_error,
        worker_heartbeat_at=conn.worker_heartbeat_at,
        worker_online=is_worker_online(conn.worker_heartbeat_at),
        has_qr=bool(conn.qr_code_data_url),
        has_session=has_session,
    )


@router.get("/qr", response_model=WhatsAppQrOut)
def get_whatsapp_qr(
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> WhatsAppQrOut:
    """Admin-only QR code endpoint — never expose pairing QR publicly."""
    conn = _get_connection(db)
    return WhatsAppQrOut(
        connection_status=conn.connection_status,
        qr_code_data_url=conn.qr_code_data_url,
        qr_updated_at=conn.qr_updated_at,
    )


@router.post("/connect", response_model=CommandAcceptedOut, status_code=status.HTTP_202_ACCEPTED)
def request_connect(
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> CommandAcceptedOut:
    return _enqueue_command(db, "connect")


@router.post("/disconnect", response_model=CommandAcceptedOut, status_code=status.HTTP_202_ACCEPTED)
def request_disconnect(
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> CommandAcceptedOut:
    return _enqueue_command(db, "disconnect")


@router.post("/reconnect", response_model=CommandAcceptedOut, status_code=status.HTTP_202_ACCEPTED)
def request_reconnect(
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> CommandAcceptedOut:
    return _enqueue_command(db, "reconnect")


@router.delete("/session", response_model=CommandAcceptedOut, status_code=status.HTTP_202_ACCEPTED)
@router.post("/session/remove", response_model=CommandAcceptedOut, status_code=status.HTTP_202_ACCEPTED)
def remove_session(
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> CommandAcceptedOut:
    """Log out of WhatsApp, delete stored session credentials, and generate a fresh QR."""
    return _enqueue_command(db, "remove_session")


@router.post("/groups/refresh", response_model=CommandAcceptedOut, status_code=status.HTTP_202_ACCEPTED)
def refresh_groups(
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> CommandAcceptedOut:
    return _enqueue_command(db, "refresh_groups")


@router.get("/groups", response_model=list[WhatsAppGroupOut])
def list_groups(
    _user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[WhatsAppGroupOut]:
    rows = db.execute(
        select(WhatsAppGroup).order_by(
            WhatsAppGroup.is_community.desc(),
            WhatsAppGroup.community_name.asc().nulls_last(),
            WhatsAppGroup.group_name.asc(),
        )
    ).scalars().all()
    return [WhatsAppGroupOut.model_validate(r) for r in rows]


@router.put("/groups/monitoring", response_model=list[WhatsAppGroupOut])
def update_monitoring(
    payload: UpdateMonitoringRequest,
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[WhatsAppGroupOut]:
    selected_ids = set(payload.group_ids)
    all_groups = db.execute(select(WhatsAppGroup)).scalars().all()
    valid_ids = {g.id for g in all_groups if not g.is_community}
    unknown = selected_ids - valid_ids
    if unknown:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid or community group IDs: {sorted(unknown)}",
        )
    for g in all_groups:
        g.is_monitored = (not g.is_community) and (g.id in selected_ids)
    db.commit()
    return list_groups(_admin, db)
