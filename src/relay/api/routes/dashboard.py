from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session, joinedload

from relay.api.deps import get_current_user
from relay.api.routes.issues import _to_summary
from relay.api.routes.whatsapp import is_worker_online
from relay.api.schemas import DashboardSummaryOut, GroupCountOut, RecentActivityOut
from relay.db.models import (
    ConnectionStatus,
    Issue,
    IssueMessage,
    IssueStatus,
    User,
    WhatsAppConnection,
    WhatsAppGroup,
)
from relay.db.session import get_db

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])


@router.get("/summary", response_model=DashboardSummaryOut)
def get_dashboard_summary(
    _user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> DashboardSummaryOut:
    total = db.execute(select(func.count(Issue.id))).scalar_one()
    status_rows = db.execute(
        select(Issue.status, func.count(Issue.id)).group_by(Issue.status)
    ).all()
    by_status = {st: int(cnt) for st, cnt in status_rows}

    monitored_count = db.execute(
        select(func.count(WhatsAppGroup.id)).where(
            WhatsAppGroup.is_monitored.is_(True), WhatsAppGroup.is_community.is_(False)
        )
    ).scalar_one()

    conn = db.execute(select(WhatsAppConnection).order_by(WhatsAppConnection.id.asc())).scalars().first()

    group_rows = db.execute(
        select(
            WhatsAppGroup.id,
            WhatsAppGroup.group_name,
            func.count(Issue.id).label("issue_count"),
            func.sum(case((Issue.status == IssueStatus.OPEN.value, 1), else_=0)).label("open_count"),
        )
        .join(Issue, Issue.source_group_id == WhatsAppGroup.id)
        .group_by(WhatsAppGroup.id, WhatsAppGroup.group_name)
        .order_by(func.count(Issue.id).desc())
        .limit(10)
    ).all()

    msg_count_subq = (
        select(IssueMessage.issue_id, func.count(IssueMessage.id).label("msg_count"))
        .group_by(IssueMessage.issue_id)
        .subquery()
    )
    recent_rows = db.execute(
        select(Issue, func.coalesce(msg_count_subq.c.msg_count, 0))
        .outerjoin(msg_count_subq, msg_count_subq.c.issue_id == Issue.id)
        .options(joinedload(Issue.source_group))
        .order_by(Issue.created_at.desc(), Issue.id.desc())
        .limit(8)
    ).unique().all()

    activity_rows = db.execute(
        select(IssueMessage, WhatsAppGroup.group_name)
        .join(Issue, Issue.id == IssueMessage.issue_id)
        .join(WhatsAppGroup, WhatsAppGroup.id == Issue.source_group_id)
        .order_by(IssueMessage.whatsapp_timestamp.desc(), IssueMessage.id.desc())
        .limit(10)
    ).all()

    return DashboardSummaryOut(
        total_issues=int(total),
        open_issues=by_status.get(IssueStatus.OPEN.value, 0),
        in_progress_issues=by_status.get(IssueStatus.IN_PROGRESS.value, 0),
        resolved_issues=by_status.get(IssueStatus.RESOLVED.value, 0),
        closed_issues=by_status.get(IssueStatus.CLOSED.value, 0),
        monitored_groups_count=int(monitored_count),
        connection_status=conn.connection_status if conn else ConnectionStatus.DISCONNECTED.value,
        worker_online=is_worker_online(conn.worker_heartbeat_at if conn else None),
        last_connected_at=conn.last_connected_at if conn else None,
        issues_by_group=[
            GroupCountOut(
                group_id=row.id,
                group_name=row.group_name,
                issue_count=int(row.issue_count),
                open_count=int(row.open_count or 0),
            )
            for row in group_rows
        ],
        recent_issues=[_to_summary(issue, int(count)) for issue, count in recent_rows],
        latest_activity=[
            RecentActivityOut(
                id=msg.id,
                issue_id=msg.issue_id,
                group_name=group_name,
                sender_name=msg.sender_name,
                sender_id=msg.sender_id,
                message_preview=(
                    msg.message_text[:120] + "…"
                    if len(msg.message_text) > 120
                    else msg.message_text
                ),
                whatsapp_timestamp=msg.whatsapp_timestamp,
            )
            for msg, group_name in activity_rows
        ],
    )
