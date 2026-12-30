from __future__ import annotations

import math
from datetime import UTC, date, datetime, time

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload

from relay.api.deps import get_current_user, require_editor
from relay.api.schemas import (
    IssueDetailOut,
    IssueListOut,
    IssueMessageOut,
    IssueSummaryOut,
    UpdateIssueStatusRequest,
)
from relay.db.models import Issue, IssueMessage, User, WhatsAppGroup
from relay.db.session import get_db

router = APIRouter(prefix="/api/issues", tags=["issues"])


def _to_summary(issue: Issue, message_count: int) -> IssueSummaryOut:
    return IssueSummaryOut(
        id=issue.id,
        title=issue.title,
        initial_message=issue.initial_message,
        source_group_id=issue.source_group_id,
        group_name=issue.source_group.group_name if issue.source_group else "",
        community_name=issue.source_group.community_name if issue.source_group else None,
        created_by_sender_id=issue.created_by_sender_id,
        created_by_sender_name=issue.created_by_sender_name,
        status=issue.status,
        message_count=message_count,
        created_at=issue.created_at,
        updated_at=issue.updated_at,
        last_message_at=issue.last_message_at,
        linear_issue_identifier=issue.linear_issue_identifier,
        linear_issue_url=issue.linear_issue_url,
        linear_synced_at=issue.linear_synced_at,
    )


@router.get("", response_model=IssueListOut)
def list_issues(
    search: str | None = Query(default=None, max_length=200),
    issue_status: str | None = Query(default=None, alias="status"),
    group_id: int | None = Query(default=None),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    _user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> IssueListOut:
    filters = []
    if issue_status:
        filters.append(Issue.status == issue_status)
    if group_id is not None:
        filters.append(Issue.source_group_id == group_id)
    if date_from is not None:
        start_dt = datetime.combine(date_from, time.min, tzinfo=UTC)
        filters.append(Issue.created_at >= start_dt)
    if date_to is not None:
        end_dt = datetime.combine(date_to, time.max, tzinfo=UTC)
        filters.append(Issue.created_at <= end_dt)
    if search and search.strip():
        needle = f"%{search.strip()}%"
        msg_match_subq = (
            select(IssueMessage.issue_id)
            .where(IssueMessage.message_text.ilike(needle))
            .subquery()
        )
        filters.append(
            or_(
                Issue.title.ilike(needle),
                Issue.initial_message.ilike(needle),
                Issue.created_by_sender_name.ilike(needle),
                Issue.created_by_sender_id.ilike(needle),
                Issue.id.in_(select(msg_match_subq.c.issue_id)),
            )
        )

    total = db.execute(select(func.count(Issue.id)).where(*filters)).scalar_one()

    msg_count_subq = (
        select(IssueMessage.issue_id, func.count(IssueMessage.id).label("msg_count"))
        .group_by(IssueMessage.issue_id)
        .subquery()
    )

    stmt = (
        select(Issue, func.coalesce(msg_count_subq.c.msg_count, 0))
        .join(WhatsAppGroup, WhatsAppGroup.id == Issue.source_group_id)
        .outerjoin(msg_count_subq, msg_count_subq.c.issue_id == Issue.id)
        .options(joinedload(Issue.source_group))
        .where(*filters)
        .order_by(Issue.last_message_at.desc(), Issue.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    rows = db.execute(stmt).unique().all()

    items = [_to_summary(issue, int(count)) for issue, count in rows]
    total_pages = max(1, math.ceil(total / page_size)) if total else 1
    return IssueListOut(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
    )


@router.get("/{issue_id}", response_model=IssueDetailOut)
def get_issue_detail(
    issue_id: int,
    _user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> IssueDetailOut:
    issue = db.execute(
        select(Issue)
        .options(joinedload(Issue.source_group), joinedload(Issue.messages))
        .where(Issue.id == issue_id)
    ).unique().scalar_one_or_none()
    if issue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Issue not found")
    summary = _to_summary(issue, len(issue.messages))
    return IssueDetailOut(
        **summary.model_dump(),
        messages=[IssueMessageOut.model_validate(m) for m in issue.messages],
    )


@router.get("/{issue_id}/messages", response_model=list[IssueMessageOut])
def get_issue_messages(
    issue_id: int,
    _user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[IssueMessageOut]:
    if db.get(Issue, issue_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Issue not found")
    msgs = db.execute(
        select(IssueMessage)
        .where(IssueMessage.issue_id == issue_id)
        .order_by(IssueMessage.whatsapp_timestamp.asc(), IssueMessage.id.asc())
    ).scalars().all()
    return [IssueMessageOut.model_validate(m) for m in msgs]


@router.patch("/{issue_id}/status", response_model=IssueSummaryOut)
def update_issue_status(
    issue_id: int,
    payload: UpdateIssueStatusRequest,
    _editor: User = Depends(require_editor),
    db: Session = Depends(get_db),
) -> IssueSummaryOut:
    issue = db.execute(
        select(Issue).options(joinedload(Issue.source_group)).where(Issue.id == issue_id)
    ).scalar_one_or_none()
    if issue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Issue not found")
    issue.status = payload.status
    db.commit()
    db.refresh(issue)
    count = db.execute(
        select(func.count(IssueMessage.id)).where(IssueMessage.issue_id == issue.id)
    ).scalar_one()
    return _to_summary(issue, int(count))
