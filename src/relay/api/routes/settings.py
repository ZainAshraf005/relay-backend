from __future__ import annotations

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from relay.api.deps import get_current_user, require_admin
from relay.api.schemas import AppSettingsOut, UpdateSettingsRequest
from relay.db.models import AppSettings, User
from relay.db.session import get_db
from relay.services.tag_matcher import validate_issue_tag

router = APIRouter(prefix="/api/settings", tags=["settings"])


def _get_settings_row(db: Session) -> AppSettings:
    row = db.execute(select(AppSettings).order_by(AppSettings.id.asc())).scalars().first()
    if row is None:
        row = AppSettings(
            issue_tag="#issue",
            grouping_window_minutes=30,
            daily_sync_time="11:00",
            timezone="Asia/Karachi",
        )
        db.add(row)
        db.commit()
        db.refresh(row)
    return row


@router.get("", response_model=AppSettingsOut)
def get_app_settings(
    _user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AppSettingsOut:
    return AppSettingsOut.model_validate(_get_settings_row(db))


@router.put("", response_model=AppSettingsOut)
def update_app_settings(
    payload: UpdateSettingsRequest,
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> AppSettingsOut:
    try:
        validated_tag = validate_issue_tag(payload.issue_tag)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    try:
        ZoneInfo(payload.timezone.strip())
    except ZoneInfoNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid timezone: {payload.timezone}",
        ) from exc

    row = _get_settings_row(db)
    row.issue_tag = validated_tag
    row.grouping_window_minutes = payload.grouping_window_minutes
    row.daily_sync_time = payload.daily_sync_time
    row.timezone = payload.timezone.strip()
    db.commit()
    db.refresh(row)
    return AppSettingsOut.model_validate(row)
