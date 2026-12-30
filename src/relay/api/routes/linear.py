from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from relay.api.deps import get_current_user, require_admin
from relay.api.schemas import (
    LinearConfigUpdateRequest,
    LinearConnectRequest,
    LinearReportRecipientOut,
    LinearStatusOut,
    LinearSyncRunOut,
    LinearTeamOut,
    LinearTeamsOut,
)
from relay.db.models import Issue, LinearConfig, LinearSyncRun, User
from relay.db.session import get_db
from relay.security import decrypt_secret, encrypt_secret
from relay.services.linear_service import (
    LinearApiError,
    LinearClient,
    LinearReportRecipient,
    LinearWorkspaceInfo,
    get_or_create_linear_config,
    get_timezone_name,
    parse_report_recipients,
    serialize_report_recipients,
    sync_pending_issues_to_linear,
)

router = APIRouter(prefix="/api/linear", tags=["linear"])


def get_linear_client() -> LinearClient:
    return LinearClient()


def _to_teams_out(info: LinearWorkspaceInfo) -> LinearTeamsOut:
    return LinearTeamsOut(
        workspace_name=info.workspace_name,
        teams=[LinearTeamOut(id=t.id, key=t.key, name=t.name) for t in info.teams],
    )


def _build_status(db: Session, config: LinearConfig) -> LinearStatusOut:
    pending = db.execute(select(func.count(Issue.id)).where(Issue.linear_issue_id.is_(None))).scalar_one()
    synced = db.execute(select(func.count(Issue.id)).where(Issue.linear_issue_id.is_not(None))).scalar_one()
    runs = (
        db.execute(
            select(LinearSyncRun).order_by(LinearSyncRun.created_at.desc(), LinearSyncRun.id.desc()).limit(10)
        )
        .scalars()
        .all()
    )
    has_api_key = bool(config.encrypted_api_key)
    return LinearStatusOut(
        connected=has_api_key,
        has_api_key=has_api_key,
        workspace_name=config.workspace_name,
        team_id=config.team_id,
        team_name=config.team_name,
        daily_sync_time=config.daily_sync_time,
        issue_title_template=config.issue_title_template,
        auto_sync_enabled=config.auto_sync_enabled,
        timezone=get_timezone_name(db),
        pending_issues_count=int(pending),
        synced_issues_count=int(synced),
        last_synced_at=config.last_synced_at,
        last_sync_status=config.last_sync_status,
        last_sync_error=config.last_sync_error,
        last_linear_issue_identifier=config.last_linear_issue_identifier,
        last_linear_issue_url=config.last_linear_issue_url,
        report_recipients=[
            LinearReportRecipientOut(name=r.name, phone=r.phone)
            for r in parse_report_recipients(config.report_recipients_json)
        ],
        recent_runs=[LinearSyncRunOut.model_validate(r) for r in runs],
    )


@router.get("/status", response_model=LinearStatusOut)
def get_linear_status(
    _user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> LinearStatusOut:
    return _build_status(db, get_or_create_linear_config(db))


@router.post("/connect", response_model=LinearTeamsOut)
def connect_linear(
    payload: LinearConnectRequest,
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
    client: LinearClient = Depends(get_linear_client),
) -> LinearTeamsOut:
    api_key = payload.api_key.strip()
    try:
        info = client.validate_and_list_teams(api_key)
    except LinearApiError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    config = get_or_create_linear_config(db)
    config.encrypted_api_key = encrypt_secret(api_key)
    config.workspace_name = info.workspace_name
    team_ids = {t.id for t in info.teams}
    if config.team_id and config.team_id not in team_ids:
        # A key for a different workspace makes the stored team meaningless.
        config.team_id = None
        config.team_name = None
    if not config.team_id and len(info.teams) == 1:
        config.team_id = info.teams[0].id
        config.team_name = info.teams[0].name
    db.commit()
    return _to_teams_out(info)


@router.get("/teams", response_model=LinearTeamsOut)
def list_linear_teams(
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
    client: LinearClient = Depends(get_linear_client),
) -> LinearTeamsOut:
    config = get_or_create_linear_config(db)
    if not config.encrypted_api_key:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Linear is not connected")
    try:
        info = client.validate_and_list_teams(decrypt_secret(config.encrypted_api_key))
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return _to_teams_out(info)


@router.put("/config", response_model=LinearStatusOut)
def update_linear_config(
    payload: LinearConfigUpdateRequest,
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> LinearStatusOut:
    try:
        report_recipients_json = serialize_report_recipients(
            [LinearReportRecipient(name=r.name, phone=r.phone) for r in payload.report_recipients]
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    config = get_or_create_linear_config(db)
    config.report_recipients_json = report_recipients_json
    config.team_id = payload.team_id
    config.team_name = payload.team_name if payload.team_id else None
    config.daily_sync_time = payload.daily_sync_time
    config.issue_title_template = payload.issue_title_template
    config.auto_sync_enabled = payload.auto_sync_enabled
    db.commit()
    return _build_status(db, config)


@router.post("/disconnect", response_model=LinearStatusOut)
def disconnect_linear(
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> LinearStatusOut:
    config = get_or_create_linear_config(db)
    config.encrypted_api_key = None
    config.workspace_name = None
    config.team_id = None
    config.team_name = None
    config.auto_sync_enabled = False
    db.commit()
    return _build_status(db, config)


@router.post("/sync", response_model=LinearSyncRunOut)
def sync_linear_now(
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
    client: LinearClient = Depends(get_linear_client),
) -> LinearSyncRunOut:
    try:
        run = sync_pending_issues_to_linear(db, trigger_type="manual", client=client)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except LinearApiError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    return LinearSyncRunOut.model_validate(run)
