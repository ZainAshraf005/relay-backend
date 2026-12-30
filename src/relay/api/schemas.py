from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=256)


class SignupRequest(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=256)
    full_name: str | None = Field(default=None, max_length=255)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=1, max_length=256)


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str
    full_name: str
    role: str
    is_active: bool
    created_at: datetime


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut


class CreateUserRequest(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    full_name: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=1, max_length=256)
    role: Literal["admin", "agent", "viewer"] = "agent"


class WhatsAppStatusOut(BaseModel):
    account_identifier: str | None
    connection_status: str
    last_connected_at: datetime | None
    last_disconnected_at: datetime | None
    last_error: str | None
    worker_heartbeat_at: datetime | None
    worker_online: bool
    has_qr: bool
    has_session: bool


class WhatsAppQrOut(BaseModel):
    connection_status: str
    qr_code_data_url: str | None
    qr_updated_at: datetime | None


class WhatsAppGroupOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    external_group_id: str
    group_name: str
    community_jid: str | None
    community_name: str | None
    is_community: bool
    is_joined: bool
    participant_count: int | None
    is_monitored: bool


class UpdateMonitoringRequest(BaseModel):
    group_ids: list[int]


class CommandAcceptedOut(BaseModel):
    command_id: int
    command: str
    status: str


class AppSettingsOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    issue_tag: str
    grouping_window_minutes: int
    daily_sync_time: str
    timezone: str
    updated_at: datetime


class UpdateSettingsRequest(BaseModel):
    issue_tag: str = Field(min_length=2, max_length=64)
    grouping_window_minutes: int = Field(ge=1, le=1440)
    daily_sync_time: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    timezone: str = Field(min_length=1, max_length=64)


class IssueMessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    issue_id: int
    external_message_id: str
    sender_id: str
    sender_alt_id: str | None
    sender_name: str | None
    message_text: str
    whatsapp_timestamp: datetime
    received_at: datetime
    created_at: datetime


class IssueSummaryOut(BaseModel):
    id: int
    title: str
    initial_message: str
    source_group_id: int
    group_name: str
    community_name: str | None
    created_by_sender_id: str
    created_by_sender_name: str | None
    status: str
    message_count: int
    created_at: datetime
    updated_at: datetime
    last_message_at: datetime
    linear_issue_identifier: str | None = None
    linear_issue_url: str | None = None
    linear_synced_at: datetime | None = None


class IssueListOut(BaseModel):
    items: list[IssueSummaryOut]
    total: int
    page: int
    page_size: int
    total_pages: int


class IssueDetailOut(IssueSummaryOut):
    messages: list[IssueMessageOut]


class UpdateIssueStatusRequest(BaseModel):
    status: Literal["open", "in_progress", "resolved", "closed"]


class SyncCheckpointOut(BaseModel):
    group_id: int
    group_name: str
    external_group_id: str
    community_name: str | None
    is_joined: bool
    last_successful_sync_at: datetime | None
    last_processed_message_id: str | None
    last_processed_message_ts: datetime | None
    last_sync_status: str
    last_error: str | None
    updated_at: datetime | None


class SyncStatusOut(BaseModel):
    daily_sync_time: str
    timezone: str
    checkpoints: list[SyncCheckpointOut]


class GroupCountOut(BaseModel):
    group_id: int
    group_name: str
    issue_count: int
    open_count: int


class RecentActivityOut(BaseModel):
    id: int
    issue_id: int
    group_name: str
    sender_name: str | None
    sender_id: str
    message_preview: str
    whatsapp_timestamp: datetime


class DashboardSummaryOut(BaseModel):
    total_issues: int
    open_issues: int
    in_progress_issues: int
    resolved_issues: int
    closed_issues: int
    monitored_groups_count: int
    connection_status: str
    worker_online: bool
    last_connected_at: datetime | None
    issues_by_group: list[GroupCountOut]
    recent_issues: list[IssueSummaryOut]
    latest_activity: list[RecentActivityOut]


class LinearTeamOut(BaseModel):
    id: str
    key: str
    name: str


class LinearTeamsOut(BaseModel):
    workspace_name: str | None
    teams: list[LinearTeamOut]


class LinearConnectRequest(BaseModel):
    api_key: str = Field(min_length=1, max_length=512)


class LinearReportRecipientOut(BaseModel):
    name: str = Field(default="", max_length=120)
    phone: str = Field(min_length=7, max_length=32)


class LinearReportRecipientIn(BaseModel):
    name: str = Field(default="", max_length=120)
    phone: str = Field(min_length=7, max_length=32)


class LinearConfigUpdateRequest(BaseModel):
    team_id: str | None = Field(default=None, max_length=128)
    team_name: str | None = Field(default=None, max_length=255)
    daily_sync_time: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    issue_title_template: str = Field(min_length=1, max_length=200)
    auto_sync_enabled: bool
    report_recipients: list[LinearReportRecipientIn] = Field(default_factory=list)

    @field_validator("team_id", "team_name")
    @classmethod
    def _blank_to_none(cls, value: str | None) -> str | None:
        return (value or "").strip() or None

    @field_validator("issue_title_template")
    @classmethod
    def _non_blank_template(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Issue title template must not be blank")
        return cleaned


class LinearSyncRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    trigger_type: str
    sync_date: str
    title: str
    linear_issue_id: str | None
    linear_issue_identifier: str | None
    linear_issue_url: str | None
    issues_count: int
    status: str
    error: str | None
    created_at: datetime


class LinearStatusOut(BaseModel):
    connected: bool
    has_api_key: bool
    workspace_name: str | None
    team_id: str | None
    team_name: str | None
    daily_sync_time: str
    issue_title_template: str
    auto_sync_enabled: bool
    timezone: str
    pending_issues_count: int
    synced_issues_count: int
    last_synced_at: datetime | None
    last_sync_status: str
    last_sync_error: str | None
    last_linear_issue_identifier: str | None
    last_linear_issue_url: str | None
    report_recipients: list[LinearReportRecipientOut]
    recent_runs: list[LinearSyncRunOut]
