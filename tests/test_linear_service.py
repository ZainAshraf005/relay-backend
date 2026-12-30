from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from relay.api.main import create_app
from relay.api.routes.linear import get_linear_client
from relay.db.base import Base
from relay.db.models import (
    AppSettings,
    Issue,
    LinearConfig,
    LinearSyncRun,
    User,
    UserRole,
    WhatsAppConnection,
    WhatsAppGroup,
    WorkerCommand,
)
from relay.db.session import get_db
from relay.security import encrypt_secret, hash_password
from relay.services.issue_processor import IncomingMessage, process_incoming_message
from relay.services.linear_service import (
    LINEAR_PRIORITY_URGENT,
    CreatedLinearIssue,
    LinearApiError,
    LinearClient,
    LinearReportRecipient,
    LinearTeam,
    LinearWorkspaceInfo,
    normalize_phone,
    parse_report_recipients,
    render_daily_title,
    render_manual_title,
    serialize_report_recipients,
    sync_pending_issues_to_linear,
)
from relay.worker import runner as worker_runner

# 2026-12-30 10:00 in Asia/Karachi (UTC+5).
NOW = datetime(2026, 12, 30, 5, 0, tzinfo=UTC)


class FakeLinearClient(LinearClient):
    def __init__(
        self,
        *,
        teams: list[LinearTeam] | None = None,
        fail: bool = False,
        todo_state_id: str | None = "state-todo",
    ) -> None:
        super().__init__()
        self.teams = teams if teams is not None else [LinearTeam(id="team-1", key="ENG", name="Engineering")]
        self.fail = fail
        self.todo_state_id = todo_state_id
        self.created: list[dict[str, object]] = []
        self.validated_keys: list[str] = []

    def validate_and_list_teams(self, api_key: str) -> LinearWorkspaceInfo:
        self.validated_keys.append(api_key)
        if api_key == "bad-key":
            raise LinearApiError("Linear API error: Authentication required")
        return LinearWorkspaceInfo(workspace_name="Acme", teams=self.teams)

    def find_todo_state_id(self, api_key: str, team_id: str) -> str | None:
        if self.fail:
            raise LinearApiError("Linear API returned HTTP 503")
        return self.todo_state_id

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
        if self.fail:
            raise LinearApiError("Linear API returned HTTP 503")
        self.created.append(
            {
                "api_key": api_key,
                "team_id": team_id,
                "title": title,
                "description": description,
                "priority": priority,
                "state_id": state_id,
            }
        )
        n = len(self.created)
        return CreatedLinearIssue(
            id=f"lin-{n}", identifier=f"ENG-{n}", url=f"https://linear.app/acme/issue/ENG-{n}"
        )


def _add_issue(db: Session, group: WhatsAppGroup, mid: str, text: str, ts: datetime) -> int:
    result = process_incoming_message(
        db, IncomingMessage(mid, group.external_group_id, "ali@s.whatsapp.net", None, "Ali", text, ts)
    )
    db.commit()
    assert result.issue_id is not None
    return result.issue_id


def _connect(
    db: Session,
    template: str = "Reported issues on [date]",
    recipients: list[LinearReportRecipient] | None = None,
) -> None:
    db.add(
        LinearConfig(
            encrypted_api_key=encrypt_secret("lin_api_key"),
            workspace_name="Acme",
            team_id="team-1",
            team_name="Engineering",
            issue_title_template=template,
            report_recipients_json=serialize_report_recipients(recipients or []),
        )
    )
    db.commit()


# --- Title rendering -------------------------------------------------------


def test_render_daily_title_default_and_custom() -> None:
    assert render_daily_title("Reported issues on [date]", "2026-12-30") == "Reported issues on 2026-12-30"
    assert render_daily_title("Support digest [DATE] (WhatsApp)", "2026-12-30") == (
        "Support digest 2026-12-30 (WhatsApp)"
    )
    assert render_daily_title("Daily WhatsApp issues", "2026-12-30") == "Daily WhatsApp issues"
    assert render_daily_title("   ", "2026-12-30") == "Reported issues on 2026-12-30"


def test_render_manual_title_has_date_and_differs_from_daily() -> None:
    daily = render_daily_title("Reported issues on [date]", "2026-12-30")
    manual1 = render_manual_title("Reported issues on [date]", "2026-12-30", 1, "14:05")
    manual2 = render_manual_title("Reported issues on [date]", "2026-12-30", 2, "16:30")
    assert manual1 == "Reported issues on 2026-12-30 (Manual Sync #1 · 14:05)"
    assert manual2 == "Reported issues on 2026-12-30 (Manual Sync #2 · 16:30)"
    assert daily not in (manual1, manual2)

    no_date = render_manual_title("Daily WhatsApp issues", "2026-12-30", 1, "09:00")
    assert no_date == "Daily WhatsApp issues — 2026-12-30 (Manual Sync #1 · 09:00)"


# --- Sync service ----------------------------------------------------------


def test_sync_requires_connection_and_team(db_session: Session) -> None:
    with pytest.raises(ValueError, match="not connected"):
        sync_pending_issues_to_linear(db_session, trigger_type="manual", client=FakeLinearClient(), now=NOW)
    db_session.add(LinearConfig(encrypted_api_key=encrypt_secret("k")))
    db_session.commit()
    with pytest.raises(ValueError, match="team"):
        sync_pending_issues_to_linear(db_session, trigger_type="manual", client=FakeLinearClient(), now=NOW)


def test_daily_sync_marks_issues_synced_then_skips(
    db_session: Session, monitored_group: WhatsAppGroup
) -> None:
    _connect(db_session)
    first = _add_issue(
        db_session, monitored_group, "s1", "#issue POS crash", datetime(2026, 12, 30, 3, 0, tzinfo=UTC)
    )
    _add_issue(
        db_session, monitored_group, "s2", "Error 502 on checkout", datetime(2026, 12, 30, 3, 5, tzinfo=UTC)
    )
    client = FakeLinearClient()

    run = sync_pending_issues_to_linear(db_session, trigger_type="daily", client=client, now=NOW)

    assert run.status == "success"
    assert run.issues_count == 1
    assert run.title == "Reported issues on 2026-12-30"
    assert run.linear_issue_identifier == "ENG-1"
    assert client.created[0]["api_key"] == "lin_api_key"
    assert client.created[0]["team_id"] == "team-1"
    assert client.created[0]["priority"] == LINEAR_PRIORITY_URGENT
    assert client.created[0]["state_id"] == "state-todo"
    description = client.created[0]["description"]
    assert f"### #{first} — POS crash" in description
    assert "Live Support (Support Community)" in description
    assert "Error 502 on checkout" in description
    issue = db_session.get(Issue, first)
    assert issue.linear_issue_id == "lin-1"
    assert issue.linear_issue_identifier == "ENG-1"
    assert issue.linear_synced_at is not None
    config = db_session.execute(select(LinearConfig)).scalar_one()
    assert config.last_sync_status == "success"
    assert config.last_linear_issue_identifier == "ENG-1"

    again = sync_pending_issues_to_linear(db_session, trigger_type="daily", client=client, now=NOW)
    assert again.status == "skipped"
    assert again.issues_count == 0
    assert len(client.created) == 1


def test_new_issues_after_sync_are_picked_up_without_resending_old(
    db_session: Session, monitored_group: WhatsAppGroup
) -> None:
    _connect(db_session)
    old_id = _add_issue(
        db_session, monitored_group, "n1", "#issue printer jam", datetime(2026, 12, 30, 3, 0, tzinfo=UTC)
    )
    client = FakeLinearClient()
    sync_pending_issues_to_linear(db_session, trigger_type="manual", client=client, now=NOW)

    new_id = _add_issue(
        db_session, monitored_group, "n2", "#issue wifi down", datetime(2026, 12, 30, 6, 0, tzinfo=UTC)
    )
    later = datetime(2026, 12, 30, 9, 30, tzinfo=UTC)
    run = sync_pending_issues_to_linear(db_session, trigger_type="manual", client=client, now=later)

    assert run.status == "success" and run.issues_count == 1
    assert run.title == "Reported issues on 2026-12-30 (Manual Sync #2 · 14:30)"
    assert client.created[0]["title"] == "Reported issues on 2026-12-30 (Manual Sync #1 · 10:00)"
    second_description = client.created[1]["description"]
    assert "wifi down" in second_description
    assert "printer jam" not in second_description
    assert db_session.get(Issue, old_id).linear_issue_identifier == "ENG-1"
    assert db_session.get(Issue, new_id).linear_issue_identifier == "ENG-2"

    # A later daily run on the same date still uses the plain daily title.
    newest = _add_issue(
        db_session, monitored_group, "n3", "#issue scanner", datetime(2026, 12, 30, 10, 0, tzinfo=UTC)
    )
    daily = sync_pending_issues_to_linear(db_session, trigger_type="daily", client=client, now=later)
    assert daily.title == "Reported issues on 2026-12-30"
    assert db_session.get(Issue, newest).linear_issue_identifier == "ENG-3"


def test_linear_failure_leaves_issues_pending(db_session: Session, monitored_group: WhatsAppGroup) -> None:
    _connect(db_session)
    issue_id = _add_issue(
        db_session, monitored_group, "f1", "#issue POS crash", datetime(2026, 12, 30, 3, 0, tzinfo=UTC)
    )

    with pytest.raises(LinearApiError, match="503"):
        sync_pending_issues_to_linear(
            db_session, trigger_type="daily", client=FakeLinearClient(fail=True), now=NOW
        )

    assert db_session.get(Issue, issue_id).linear_issue_id is None
    run = db_session.execute(select(LinearSyncRun)).scalar_one()
    assert run.status == "failed"
    assert "503" in (run.error or "")
    config = db_session.execute(select(LinearConfig)).scalar_one()
    assert config.last_sync_status == "failed"
    assert "503" in (config.last_sync_error or "")

    # Recovery: a failed manual run does not consume a manual sequence number.
    ok = sync_pending_issues_to_linear(db_session, trigger_type="manual", client=FakeLinearClient(), now=NOW)
    assert ok.status == "success"
    assert "Manual Sync #1" in ok.title


# --- HTTP client -----------------------------------------------------------


def _client_returning(status: int, body: dict) -> tuple[LinearClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json=body)

    return LinearClient(transport=httpx.MockTransport(handler)), seen


def test_linear_client_sends_raw_api_key_and_parses_teams() -> None:
    client, seen = _client_returning(
        200,
        {
            "data": {
                "organization": {"name": "Acme"},
                "teams": {"nodes": [{"id": "t1", "key": "ENG", "name": "Eng"}]},
            }
        },
    )
    info = client.validate_and_list_teams("lin_api_123")
    assert info == LinearWorkspaceInfo(
        workspace_name="Acme", teams=[LinearTeam(id="t1", key="ENG", name="Eng")]
    )
    assert seen[0].headers["Authorization"] == "lin_api_123"
    assert str(seen[0].url) == "https://api.linear.app/graphql"


def test_linear_client_find_todo_state_id() -> None:
    client, seen = _client_returning(
        200,
        {
            "data": {
                "team": {
                    "states": {
                        "nodes": [
                            {"id": "s-backlog", "name": "Backlog", "type": "backlog", "position": 0},
                            {"id": "s-ready", "name": "Ready", "type": "unstarted", "position": 1},
                            {"id": "s-todo", "name": "Todo", "type": "unstarted", "position": 2},
                            {"id": "s-progress", "name": "In Progress", "type": "started", "position": 3},
                        ]
                    }
                }
            }
        },
    )
    assert client.find_todo_state_id("k", "t1") == "s-todo"
    assert json.loads(seen[0].content)["variables"] == {"teamId": "t1"}

    fallback_client, _ = _client_returning(
        200,
        {
            "data": {
                "team": {
                    "states": {
                        "nodes": [
                            {"id": "s-backlog", "name": "Backlog", "type": "backlog", "position": 0},
                            {"id": "s-later", "name": "Queued", "type": "unstarted", "position": 5},
                            {"id": "s-first", "name": "Up Next", "type": "unstarted", "position": 1},
                        ]
                    }
                }
            }
        },
    )
    assert fallback_client.find_todo_state_id("k", "t1") == "s-first"

    none_client, _ = _client_returning(200, {"data": {"team": {"states": {"nodes": []}}}})
    assert none_client.find_todo_state_id("k", "t1") is None


def test_linear_client_create_issue_success_and_failures() -> None:
    ok, seen = _client_returning(
        200,
        {
            "data": {
                "issueCreate": {"success": True, "issue": {"id": "i1", "identifier": "ENG-9", "url": "u"}}
            }
        },
    )
    assert ok.create_issue(
        "k", team_id="t1", title="T", description="D", priority=1, state_id="s-todo"
    ) == CreatedLinearIssue("i1", "ENG-9", "u")
    sent = json.loads(seen[0].content)
    assert sent["variables"]["input"] == {
        "teamId": "t1",
        "title": "T",
        "description": "D",
        "priority": 1,
        "stateId": "s-todo",
    }

    unsuccessful, _ = _client_returning(200, {"data": {"issueCreate": {"success": False, "issue": None}}})
    with pytest.raises(LinearApiError, match="success: false"):
        unsuccessful.create_issue("k", team_id="t1", title="T", description="D")

    gql_error, _ = _client_returning(400, {"errors": [{"message": "Authentication required"}]})
    with pytest.raises(LinearApiError, match="Authentication required"):
        gql_error.validate_and_list_teams("k")

    http_error, _ = _client_returning(500, {})
    with pytest.raises(LinearApiError, match="HTTP 500"):
        http_error.validate_and_list_teams("k")


# --- WhatsApp report recipients --------------------------------------------


def test_normalize_phone_valid_and_invalid() -> None:
    assert normalize_phone("+92 300-1234567") == "923001234567"
    assert normalize_phone("(0300) 123.4567") == "03001234567"
    assert normalize_phone("1234567") == "1234567"
    for bad in ("", "123456", "1234567890123456", "+92 300 12345x7", "٩٢٣٠٠١٢٣٤٥٦٧", "92/3001234567"):
        with pytest.raises(ValueError, match="Invalid phone number"):
            normalize_phone(bad)


def test_serialize_report_recipients_normalizes_and_dedupes() -> None:
    raw = serialize_report_recipients(
        [
            LinearReportRecipient(name="  Ops Lead ", phone="+92 300-1234567"),
            LinearReportRecipient(name="Dup", phone="923001234567"),
            LinearReportRecipient(name="", phone="+1 (415) 555-0100"),
        ]
    )
    assert parse_report_recipients(raw) == [
        LinearReportRecipient(name="Ops Lead", phone="923001234567"),
        LinearReportRecipient(name="", phone="14155550100"),
    ]
    assert parse_report_recipients(None) == []


def _report_commands(db: Session) -> list[WorkerCommand]:
    return list(
        db.execute(select(WorkerCommand).where(WorkerCommand.command == "send_whatsapp_messages"))
        .scalars()
        .all()
    )


def test_successful_sync_enqueues_whatsapp_report(db_session: Session, monitored_group: WhatsAppGroup) -> None:
    _connect(
        db_session,
        recipients=[
            LinearReportRecipient(name="Ops", phone="+92 300 1234567"),
            LinearReportRecipient(name="CTO", phone="+1 415 555 0100"),
        ],
    )
    _add_issue(db_session, monitored_group, "r1", "#issue POS crash", datetime(2026, 12, 30, 3, 0, tzinfo=UTC))
    _add_issue(db_session, monitored_group, "r2", "#issue Login down", datetime(2026, 12, 30, 4, 0, tzinfo=UTC))

    run = sync_pending_issues_to_linear(db_session, trigger_type="daily", client=FakeLinearClient(), now=NOW)

    assert run.status == "success" and run.issues_count == 2
    [command] = _report_commands(db_session)
    assert command.status == "pending"
    payload = json.loads(command.payload_json)
    assert payload["recipients"] == ["923001234567", "14155550100"]
    assert payload["message"] == (
        "2 issues added to Linear\n"
        "Task: ENG-1 — Reported issues on 2026-12-30\n"
        "URL: https://linear.app/acme/issue/ENG-1"
    )


def test_single_issue_report_uses_singular_noun(db_session: Session, monitored_group: WhatsAppGroup) -> None:
    _connect(db_session, recipients=[LinearReportRecipient(name="Ops", phone="923001234567")])
    _add_issue(db_session, monitored_group, "r1", "#issue POS crash", datetime(2026, 12, 30, 3, 0, tzinfo=UTC))

    sync_pending_issues_to_linear(db_session, trigger_type="manual", client=FakeLinearClient(), now=NOW)

    [command] = _report_commands(db_session)
    message = json.loads(command.payload_json)["message"]
    assert message.startswith("1 issue added to Linear\nTask: ENG-1 — Reported issues on 2026-12-30 (Manual Sync #1")


def test_no_report_when_skipped_failed_or_no_recipients(
    db_session: Session, monitored_group: WhatsAppGroup
) -> None:
    _connect(db_session, recipients=[LinearReportRecipient(name="Ops", phone="923001234567")])

    skipped = sync_pending_issues_to_linear(db_session, trigger_type="daily", client=FakeLinearClient(), now=NOW)
    assert skipped.status == "skipped"
    assert _report_commands(db_session) == []

    _add_issue(db_session, monitored_group, "r1", "#issue POS crash", datetime(2026, 12, 30, 3, 0, tzinfo=UTC))
    with pytest.raises(LinearApiError):
        sync_pending_issues_to_linear(db_session, trigger_type="daily", client=FakeLinearClient(fail=True), now=NOW)
    assert _report_commands(db_session) == []

    config = db_session.execute(select(LinearConfig)).scalar_one()
    config.report_recipients_json = "[]"
    db_session.commit()
    success = sync_pending_issues_to_linear(db_session, trigger_type="daily", client=FakeLinearClient(), now=NOW)
    assert success.status == "success"
    assert _report_commands(db_session) == []


class FakeWhatsAppAdapter:
    def __init__(self, *, connected: bool = True, failing: set[str] | None = None) -> None:
        self.is_connected = connected
        self.failing = failing or set()
        self.sent: list[tuple[str, str]] = []

    def send_direct_message(self, phone: str, text: str) -> None:
        if phone in self.failing:
            raise RuntimeError("send failed")
        self.sent.append((phone, text))


def _run_send_command(
    db: Session, monkeypatch: pytest.MonkeyPatch, adapter: FakeWhatsAppAdapter, recipients: list[str]
) -> WorkerCommand:
    db.add(
        WorkerCommand(
            command="send_whatsapp_messages",
            payload_json=json.dumps({"recipients": recipients, "message": "1 issue added to Linear"}),
        )
    )
    db.commit()
    monkeypatch.setattr(worker_runner, "SessionLocal", sessionmaker(bind=db.get_bind(), expire_on_commit=False))
    worker = worker_runner.RelayWorker.__new__(worker_runner.RelayWorker)
    worker.adapter = adapter
    worker._process_pending_commands()
    db.expire_all()
    [command] = _report_commands(db)
    return command


def test_worker_sends_report_to_every_recipient(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = FakeWhatsAppAdapter()
    command = _run_send_command(db_session, monkeypatch, adapter, ["923001234567", "14155550100"])
    assert command.status == "completed" and command.error is None
    assert adapter.sent == [
        ("923001234567", "1 issue added to Linear"),
        ("14155550100", "1 issue added to Linear"),
    ]


def test_worker_report_continues_past_one_failure(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = FakeWhatsAppAdapter(failing={"923001234567"})
    command = _run_send_command(db_session, monkeypatch, adapter, ["923001234567", "14155550100"])
    assert command.status == "failed"
    assert "923001234567" in command.error and "14155550100" not in command.error
    assert adapter.sent == [("14155550100", "1 issue added to Linear")]


def test_worker_report_fails_when_disconnected(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = FakeWhatsAppAdapter(connected=False)
    command = _run_send_command(db_session, monkeypatch, adapter, ["923001234567"])
    assert command.status == "failed"
    assert command.error == "WhatsApp is not connected"
    assert adapter.sent == []


# --- API routes ------------------------------------------------------------


@pytest.fixture()
def linear_api():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool, future=True
    )
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    with TestingSession() as db:
        db.add(
            AppSettings(
                issue_tag="#issue",
                grouping_window_minutes=30,
                daily_sync_time="11:00",
                timezone="Asia/Karachi",
            )
        )
        db.add(WhatsAppConnection(connection_status="disconnected"))
        for role in (UserRole.ADMIN, UserRole.AGENT, UserRole.VIEWER):
            db.add(
                User(
                    email=f"{role.value}@relay.test",
                    full_name=role.value.title(),
                    password_hash=hash_password("pass12345"),
                    role=role.value,
                    is_active=True,
                )
            )
        group = WhatsAppGroup(external_group_id="g1@g.us", group_name="Live Support", is_monitored=True)
        db.add(group)
        db.commit()
        _add_issue(db, group, "api-1", "#issue POS crash", datetime(2026, 12, 30, 3, 0, tzinfo=UTC))

    fake = FakeLinearClient()

    def _override_get_db():
        with TestingSession() as session:
            yield session

    app = create_app()
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_linear_client] = lambda: fake
    with TestClient(app) as client:
        yield client, fake, TestingSession
    engine.dispose()


def _auth(client: TestClient, role: str) -> dict[str, str]:
    resp = client.post("/api/auth/login", json={"email": f"{role}@relay.test", "password": "pass12345"})
    assert resp.status_code == 200
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def test_linear_routes_rbac(linear_api) -> None:
    client, _fake, _sessions = linear_api
    assert client.get("/api/linear/status").status_code == 401
    for role in ("viewer", "agent"):
        headers = _auth(client, role)
        assert client.get("/api/linear/status", headers=headers).status_code == 200
        assert client.post("/api/linear/connect", json={"api_key": "k"}, headers=headers).status_code == 403
        assert client.get("/api/linear/teams", headers=headers).status_code == 403
        config_body = {
            "team_id": None,
            "team_name": None,
            "daily_sync_time": "11:00",
            "issue_title_template": "x [date]",
            "auto_sync_enabled": True,
        }
        assert client.put("/api/linear/config", json=config_body, headers=headers).status_code == 403
        assert client.post("/api/linear/disconnect", headers=headers).status_code == 403
        assert client.post("/api/linear/sync", headers=headers).status_code == 403


def test_linear_routes_full_flow(linear_api) -> None:
    client, fake, sessions = linear_api
    admin = _auth(client, "admin")

    status = client.get("/api/linear/status", headers=admin).json()
    assert status["connected"] is False
    assert status["daily_sync_time"] == "11:00"
    assert status["issue_title_template"] == "Reported issues on [date]"
    assert status["auto_sync_enabled"] is True
    assert status["timezone"] == "Asia/Karachi"
    assert status["pending_issues_count"] == 1
    assert status["recent_runs"] == []

    assert client.get("/api/linear/teams", headers=admin).status_code == 400
    assert client.post("/api/linear/sync", headers=admin).status_code == 400
    assert client.post("/api/linear/connect", json={"api_key": "bad-key"}, headers=admin).status_code == 400

    connected = client.post("/api/linear/connect", json={"api_key": " lin_good "}, headers=admin)
    assert connected.status_code == 200
    assert connected.json() == {
        "workspace_name": "Acme",
        "teams": [{"id": "team-1", "key": "ENG", "name": "Engineering"}],
    }
    assert fake.validated_keys[-1] == "lin_good"
    status = client.get("/api/linear/status", headers=admin).json()
    assert status["connected"] is True and status["has_api_key"] is True
    assert status["team_id"] == "team-1"  # auto-selected: only one team
    assert status["workspace_name"] == "Acme"

    teams = client.get("/api/linear/teams", headers=admin)
    assert teams.status_code == 200 and fake.validated_keys[-1] == "lin_good"

    bad_time = {
        "team_id": "team-1",
        "team_name": "Engineering",
        "daily_sync_time": "25:00",
        "issue_title_template": "Digest [date]",
        "auto_sync_enabled": True,
    }
    assert client.put("/api/linear/config", json=bad_time, headers=admin).status_code == 422
    blank_template = {**bad_time, "daily_sync_time": "09:30", "issue_title_template": "   "}
    assert client.put("/api/linear/config", json=blank_template, headers=admin).status_code == 422
    updated = client.put("/api/linear/config", json={**bad_time, "daily_sync_time": "09:30"}, headers=admin)
    assert updated.status_code == 200
    assert updated.json()["daily_sync_time"] == "09:30"
    assert updated.json()["issue_title_template"] == "Digest [date]"

    synced = client.post("/api/linear/sync", headers=admin)
    assert synced.status_code == 200
    run = synced.json()
    assert run["status"] == "success" and run["issues_count"] == 1 and run["trigger_type"] == "manual"
    assert run["title"].startswith("Digest 20") and "(Manual Sync #1 · " in run["title"]
    assert run["linear_issue_identifier"] == "ENG-1"

    issues = client.get("/api/issues", headers=admin).json()["items"]
    assert issues[0]["linear_issue_identifier"] == "ENG-1"
    assert issues[0]["linear_issue_url"] == "https://linear.app/acme/issue/ENG-1"
    assert issues[0]["linear_synced_at"] is not None

    status = client.get("/api/linear/status", headers=admin).json()
    assert status["pending_issues_count"] == 0 and status["synced_issues_count"] == 1
    assert status["last_sync_status"] == "success"
    assert status["last_linear_issue_identifier"] == "ENG-1"
    assert [r["id"] for r in status["recent_runs"]] == [run["id"]]

    skipped = client.post("/api/linear/sync", headers=admin).json()
    assert skipped["status"] == "skipped" and skipped["issues_count"] == 0

    fake.fail = True
    with sessions() as db:
        group = db.execute(select(WhatsAppGroup)).scalar_one()
        _add_issue(db, group, "api-2", "#issue new crash", datetime(2026, 12, 30, 8, 0, tzinfo=UTC))
    failed = client.post("/api/linear/sync", headers=admin)
    assert failed.status_code == 502
    status = client.get("/api/linear/status", headers=admin).json()
    assert status["pending_issues_count"] == 1
    assert status["last_sync_status"] == "failed"
    assert status["recent_runs"][0]["status"] == "failed"

    assert status["report_recipients"] == []
    with_recipients = {
        **bad_time,
        "daily_sync_time": "09:30",
        "report_recipients": [
            {"name": " Ops Lead ", "phone": "+92 300-1234567"},
            {"name": "Duplicate", "phone": "923001234567"},
            {"phone": "+1 (415) 555-0100"},
        ],
    }
    saved = client.put("/api/linear/config", json=with_recipients, headers=admin)
    assert saved.status_code == 200
    expected_recipients = [
        {"name": "Ops Lead", "phone": "923001234567"},
        {"name": "", "phone": "14155550100"},
    ]
    assert saved.json()["report_recipients"] == expected_recipients
    status = client.get("/api/linear/status", headers=admin).json()
    assert status["report_recipients"] == expected_recipients
    invalid = {**with_recipients, "report_recipients": [{"name": "Bad", "phone": "+92 300 abc4567"}]}
    rejected = client.put("/api/linear/config", json=invalid, headers=admin)
    assert rejected.status_code == 400
    assert "Invalid phone number" in rejected.json()["detail"]
    status = client.get("/api/linear/status", headers=admin).json()
    assert status["report_recipients"] == expected_recipients

    disconnected = client.post("/api/linear/disconnect", headers=admin)
    assert disconnected.status_code == 200
    body = disconnected.json()
    assert body["connected"] is False and body["has_api_key"] is False
    assert body["team_id"] is None and body["workspace_name"] is None
    assert body["auto_sync_enabled"] is False
