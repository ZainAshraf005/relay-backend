from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from relay.config import get_settings
from relay.db.base import utc_now
from relay.db.models import (
    AppSettings,
    Issue,
    LinearConfig,
    LinearSyncRun,
    LinearSyncRunStatus,
    LinearSyncTrigger,
    SyncStatus,
    WorkerCommand,
)
from relay.security import decrypt_secret

logger = logging.getLogger(__name__)

LINEAR_GRAPHQL_URL = "https://api.linear.app/graphql"
LINEAR_PRIORITY_URGENT = 1
DEFAULT_TITLE_TEMPLATE = "Reported issues on [date]"
MAX_TITLE_LENGTH = 255
MAX_ERROR_LENGTH = 1000

_DATE_PLACEHOLDER = re.compile(r"\[date\]", flags=re.IGNORECASE)
_PHONE_SEPARATORS = re.compile(r"[+\s\-().]")
_PHONE_DIGITS = re.compile(r"[0-9]{7,15}")
SEND_WHATSAPP_MESSAGES_COMMAND = "send_whatsapp_messages"

_WORKSPACE_QUERY = """
query RelayWorkspace {
  organization { name }
  teams(first: 250) { nodes { id key name } }
}
"""

_TEAM_STATES_QUERY = """
query RelayTeamStates($teamId: String!) {
  team(id: $teamId) {
    states(first: 100) {
      nodes { id name type position }
    }
  }
}
"""

_CREATE_ISSUE_MUTATION = """
mutation RelayCreateIssue($input: IssueCreateInput!) {
  issueCreate(input: $input) {
    success
    issue { id identifier url }
  }
}
"""


class LinearApiError(RuntimeError):
    """Linear rejected the request or could not be reached."""


@dataclass(frozen=True, slots=True)
class LinearTeam:
    id: str
    key: str
    name: str


@dataclass(frozen=True, slots=True)
class LinearWorkspaceInfo:
    workspace_name: str | None
    teams: list[LinearTeam]


@dataclass(frozen=True, slots=True)
class CreatedLinearIssue:
    id: str
    identifier: str
    url: str


@dataclass(frozen=True, slots=True)
class LinearReportRecipient:
    name: str
    phone: str


def normalize_phone(raw: str) -> str:
    """Return the international number as bare digits, e.g. `+92 300-1234567` -> `923001234567`."""
    digits = _PHONE_SEPARATORS.sub("", raw or "")
    if not _PHONE_DIGITS.fullmatch(digits):
        raise ValueError(
            f"Invalid phone number {raw!r}: use the international format with country code, "
            "7 to 15 digits (e.g. +92 300 1234567)"
        )
    return digits


def _dedupe_recipients(recipients: list[LinearReportRecipient]) -> list[LinearReportRecipient]:
    by_phone: dict[str, LinearReportRecipient] = {}
    for recipient in recipients:
        phone = normalize_phone(recipient.phone)
        by_phone.setdefault(phone, LinearReportRecipient(name=recipient.name.strip(), phone=phone))
    return list(by_phone.values())


def parse_report_recipients(raw_json: str | None) -> list[LinearReportRecipient]:
    items = json.loads(raw_json or "[]")
    return [LinearReportRecipient(name=item.get("name", ""), phone=item["phone"]) for item in items]


def serialize_report_recipients(recipients: list[LinearReportRecipient]) -> str:
    """Normalize phones, strip names, and drop repeated phones (first one wins). Raises ValueError."""
    return json.dumps([{"name": r.name, "phone": r.phone} for r in _dedupe_recipients(recipients)])


def build_linear_report_message(*, issues_count: int, title: str, identifier: str, url: str) -> str:
    noun = "issue" if issues_count == 1 else "issues"
    return (
        f"{issues_count} {noun} added to Linear\n"
        f"Task: {identifier} — {title}\n"
        f"URL: {url}"
    )


class LinearClient:
    """Minimal Linear GraphQL client. Personal API keys go in `Authorization` without `Bearer`."""

    def __init__(
        self,
        *,
        endpoint: str = LINEAR_GRAPHQL_URL,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._endpoint = endpoint
        self._timeout = timeout
        self._transport = transport

    def _execute(self, api_key: str, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            with httpx.Client(timeout=self._timeout, transport=self._transport) as http:
                response = http.post(
                    self._endpoint,
                    json={"query": query, "variables": variables or {}},
                    headers={"Authorization": api_key.strip(), "Content-Type": "application/json"},
                )
        except httpx.HTTPError as exc:
            raise LinearApiError(f"Could not reach Linear: {exc}") from exc

        try:
            body = response.json()
        except ValueError:
            body = None

        errors = body.get("errors") if isinstance(body, dict) else None
        if errors:
            messages = "; ".join(str(e.get("message", e)) for e in errors if isinstance(e, dict)) or str(
                errors
            )
            raise LinearApiError(f"Linear API error: {messages}")
        if response.status_code >= 400:
            raise LinearApiError(f"Linear API returned HTTP {response.status_code}")
        if not isinstance(body, dict) or not isinstance(body.get("data"), dict):
            raise LinearApiError("Linear API returned an unexpected response")
        return body["data"]

    def validate_and_list_teams(self, api_key: str) -> LinearWorkspaceInfo:
        data = self._execute(api_key, _WORKSPACE_QUERY)
        organization = data.get("organization") or {}
        nodes = (data.get("teams") or {}).get("nodes") or []
        teams = [LinearTeam(id=n["id"], key=n.get("key", ""), name=n.get("name", "")) for n in nodes]
        return LinearWorkspaceInfo(workspace_name=organization.get("name"), teams=teams)

    def find_todo_state_id(self, api_key: str, team_id: str) -> str | None:
        data = self._execute(api_key, _TEAM_STATES_QUERY, {"teamId": team_id})
        nodes = ((data.get("team") or {}).get("states") or {}).get("nodes") or []
        unstarted = [n for n in nodes if isinstance(n, dict) and n.get("type") == "unstarted" and n.get("id")]
        if not unstarted:
            return None
        for node in unstarted:
            if str(node.get("name", "")).strip().lower() in {"todo", "to do"}:
                return str(node["id"])
        unstarted.sort(key=lambda n: float(n.get("position") or 0))
        return str(unstarted[0]["id"])

    def create_issue(
        self,
        api_key: str,
        *,
        team_id: str,
        title: str,
        description: str,
        priority: int = LINEAR_PRIORITY_URGENT,
        state_id: str | None = None,
    ) -> CreatedLinearIssue:
        issue_input: dict[str, Any] = {
            "teamId": team_id,
            "title": title,
            "description": description,
            "priority": priority,
        }
        if state_id:
            issue_input["stateId"] = state_id
        data = self._execute(
            api_key,
            _CREATE_ISSUE_MUTATION,
            {"input": issue_input},
        )
        result = data.get("issueCreate") or {}
        issue = result.get("issue")
        if not result.get("success") or not issue:
            raise LinearApiError("Linear did not create the issue (success: false)")
        return CreatedLinearIssue(id=issue["id"], identifier=issue["identifier"], url=issue["url"])


def render_daily_title(template: str, date_str: str) -> str:
    cleaned = (template or "").strip()
    if not cleaned:
        return f"Reported issues on {date_str}"
    return _DATE_PLACEHOLDER.sub(lambda _m: date_str, cleaned)


def render_manual_title(template: str, date_str: str, manual_seq: int, local_time_str: str) -> str:
    base = render_daily_title(template, date_str)
    suffix = f"(Manual Sync #{manual_seq} · {local_time_str})"
    if date_str in base:
        return f"{base} {suffix}"
    return f"{base} — {date_str} {suffix}"


def _indent_continuation(text: str) -> str:
    return text.strip().replace("\n", "\n  ")


def build_linear_description(issues: list[Issue], *, tz_name: str, trigger_type: str, date_str: str) -> str:
    tz = ZoneInfo(tz_name)

    def fmt(dt: datetime) -> str:
        return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M %Z")

    noun = "issue" if len(issues) == 1 else "issues"
    lines = [
        f"**{len(issues)} {noun}** reported via Relay ({trigger_type} sync for {date_str}, times in {tz_name}).",
        "",
    ]
    for issue in issues:
        group = issue.source_group
        group_label = group.group_name if group else f"Group #{issue.source_group_id}"
        if group and group.community_name:
            group_label = f"{group_label} ({group.community_name})"
        reporter = issue.created_by_sender_name or issue.created_by_sender_id
        if issue.created_by_sender_name:
            reporter = f"{issue.created_by_sender_name} ({issue.created_by_sender_id})"
        lines += [
            "---",
            "",
            f"### #{issue.id} — {issue.title}",
            "",
            f"- **Group:** {group_label}",
            f"- **Reporter:** {reporter}",
            f"- **Reported:** {fmt(issue.created_at)}",
            f"- **Status:** {issue.status}",
            "",
            "**Messages**",
            "",
        ]
        for msg in issue.messages:
            sender = msg.sender_name or msg.sender_id
            lines.append(
                f"- `{fmt(msg.whatsapp_timestamp)}` **{sender}:** {_indent_continuation(msg.message_text)}"
            )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def get_or_create_linear_config(db: Session) -> LinearConfig:
    config = db.execute(select(LinearConfig).order_by(LinearConfig.id.asc()).limit(1)).scalars().first()
    if config is None:
        config = LinearConfig()
        db.add(config)
        db.flush()
    return config


def get_timezone_name(db: Session) -> str:
    app_settings = db.execute(select(AppSettings).order_by(AppSettings.id.asc())).scalars().first()
    return app_settings.timezone if app_settings else get_settings().default_timezone


def sync_pending_issues_to_linear(
    db: Session,
    *,
    trigger_type: Literal["daily", "manual"],
    client: LinearClient | None = None,
    now: datetime | None = None,
) -> LinearSyncRun:
    """Push every issue not yet in Linear as one Linear issue; idempotent per issue.

    The config row is locked (`FOR UPDATE` on PostgreSQL) so a manual sync and the
    daily job cannot both send the same pending issues.
    """
    config = (
        db.execute(select(LinearConfig).order_by(LinearConfig.id.asc()).limit(1).with_for_update())
        .scalars()
        .first()
    )
    if config is None or not config.encrypted_api_key:
        raise ValueError("Linear is not connected")
    if not config.team_id:
        raise ValueError("No Linear team selected")

    tz_name = get_timezone_name(db)
    local_now = (now or utc_now()).astimezone(ZoneInfo(tz_name))
    date_str = local_now.strftime("%Y-%m-%d")
    local_time_str = local_now.strftime("%H:%M")

    pending = list(
        db.execute(
            select(Issue)
            .options(selectinload(Issue.source_group), selectinload(Issue.messages))
            .where(Issue.linear_issue_id.is_(None))
            .order_by(Issue.created_at.asc(), Issue.id.asc())
        )
        .scalars()
        .all()
    )

    if trigger_type == LinearSyncTrigger.MANUAL:
        prior_manual = db.execute(
            select(func.count(LinearSyncRun.id)).where(
                LinearSyncRun.trigger_type == LinearSyncTrigger.MANUAL.value,
                LinearSyncRun.sync_date == date_str,
                LinearSyncRun.status == LinearSyncRunStatus.SUCCESS.value,
            )
        ).scalar_one()
        title = render_manual_title(config.issue_title_template, date_str, prior_manual + 1, local_time_str)
    else:
        title = render_daily_title(config.issue_title_template, date_str)
    title = title[:MAX_TITLE_LENGTH]

    run = LinearSyncRun(trigger_type=trigger_type, sync_date=date_str, title=title, issues_count=len(pending))

    if not pending:
        run.status = LinearSyncRunStatus.SKIPPED.value
        db.add(run)
        db.commit()
        return run

    description = build_linear_description(
        pending, tz_name=tz_name, trigger_type=trigger_type, date_str=date_str
    )
    linear = client or LinearClient()
    try:
        api_key = decrypt_secret(config.encrypted_api_key)
        todo_state_id = linear.find_todo_state_id(api_key, config.team_id)
        created = linear.create_issue(
            api_key,
            team_id=config.team_id,
            title=title,
            description=description,
            priority=LINEAR_PRIORITY_URGENT,
            state_id=todo_state_id,
        )
    except RuntimeError as exc:
        error = str(exc)[:MAX_ERROR_LENGTH]
        config.last_sync_status = SyncStatus.FAILED.value
        config.last_sync_error = error
        run.status = LinearSyncRunStatus.FAILED.value
        run.error = error
        db.add(run)
        db.commit()
        logger.warning("Linear sync failed", extra={"trigger_type": trigger_type, "error": error})
        if isinstance(exc, LinearApiError):
            raise
        raise LinearApiError(error) from exc

    synced_at = utc_now()
    for issue in pending:
        issue.linear_issue_id = created.id
        issue.linear_issue_identifier = created.identifier
        issue.linear_issue_url = created.url
        issue.linear_synced_at = synced_at
    config.last_synced_at = synced_at
    config.last_sync_status = SyncStatus.SUCCESS.value
    config.last_sync_error = None
    config.last_linear_issue_identifier = created.identifier
    config.last_linear_issue_url = created.url
    run.status = LinearSyncRunStatus.SUCCESS.value
    run.linear_issue_id = created.id
    run.linear_issue_identifier = created.identifier
    run.linear_issue_url = created.url
    db.add(run)
    recipients = parse_report_recipients(config.report_recipients_json)
    if recipients:
        message = build_linear_report_message(
            issues_count=len(pending), title=title, identifier=created.identifier, url=created.url
        )
        db.add(
            WorkerCommand(
                command=SEND_WHATSAPP_MESSAGES_COMMAND,
                payload_json=json.dumps({"recipients": [r.phone for r in recipients], "message": message}),
            )
        )
    db.commit()
    logger.info(
        "Linear sync succeeded",
        extra={
            "trigger_type": trigger_type,
            "issues_count": len(pending),
            "linear_issue": created.identifier,
        },
    )
    return run
