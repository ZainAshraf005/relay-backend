from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from relay.api.main import create_app
from relay.db.base import Base
from relay.db.models import AppSettings, User, UserRole, WhatsAppConnection, WhatsAppGroup
from relay.db.session import get_db
from relay.security import hash_password
from relay.services.issue_processor import IncomingMessage, process_incoming_message


@pytest.fixture()
def api_client():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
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
        db.add(WhatsAppConnection(connection_status="connecting", qr_code_data_url="data:image/png;base64,ABC"))
        db.add(
            User(
                email="admin@relay.test",
                full_name="Admin",
                password_hash=hash_password("adminpass123"),
                role=UserRole.ADMIN.value,
                is_active=True,
            )
        )
        db.add(
            User(
                email="agent@relay.test",
                full_name="Agent",
                password_hash=hash_password("agentpass123"),
                role=UserRole.AGENT.value,
                is_active=True,
            )
        )
        db.add(
            User(
                email="viewer@relay.test",
                full_name="Viewer",
                password_hash=hash_password("viewerpass123"),
                role=UserRole.VIEWER.value,
                is_active=True,
            )
        )
        comm = WhatsAppGroup(
            external_group_id="120363900000000000@g.us",
            group_name="Vincrms",
            is_community=True,
            is_joined=True,
            is_monitored=False,
        )
        grp = WhatsAppGroup(
            external_group_id="120363900000000001@g.us",
            group_name="Live Support Issues",
            community_jid="120363900000000000@g.us",
            community_name="Vincrms",
            is_community=False,
            is_joined=True,
            is_monitored=True,
        )
        db.add_all([comm, grp])
        db.commit()

        process_incoming_message(
            db,
            IncomingMessage(
                external_message_id="api-m1",
                external_group_id=grp.external_group_id,
                sender_id="ali@s.whatsapp.net",
                sender_alt_id=None,
                sender_name="Ali",
                message_text="#issue POS invoice crash at Branch 7",
                whatsapp_timestamp=datetime(2026, 12, 30, 5, 0, tzinfo=UTC),
            ),
        )
        process_incoming_message(
            db,
            IncomingMessage(
                external_message_id="api-m2",
                external_group_id=grp.external_group_id,
                sender_id="ali@s.whatsapp.net",
                sender_alt_id=None,
                sender_name="Ali",
                message_text="Error code 502 appears",
                whatsapp_timestamp=datetime(2026, 12, 30, 5, 6, tzinfo=UTC),
            ),
        )
        db.commit()

    def _override_get_db():
        with TestingSession() as session:
            yield session

    app = create_app()
    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app) as client:
        yield client
    engine.dispose()


def _login(client: TestClient, email: str, password: str) -> dict[str, str]:
    resp = client.post("/api/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200
    token = resp.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_health_and_auth_guards(api_client: TestClient) -> None:
    assert api_client.get("/api/health").status_code == 200
    assert api_client.get("/api/issues").status_code == 401
    assert api_client.get("/api/whatsapp/qr").status_code == 401


def test_rbac_qr_settings_and_status(api_client: TestClient) -> None:
    viewer = _login(api_client, "viewer@relay.test", "viewerpass123")
    agent = _login(api_client, "agent@relay.test", "agentpass123")
    admin = _login(api_client, "admin@relay.test", "adminpass123")

    # QR is admin-only
    assert api_client.get("/api/whatsapp/qr", headers=viewer).status_code == 403
    assert api_client.get("/api/whatsapp/qr", headers=agent).status_code == 403
    qr_resp = api_client.get("/api/whatsapp/qr", headers=admin)
    assert qr_resp.status_code == 200
    assert qr_resp.json()["qr_code_data_url"] == "data:image/png;base64,ABC"

    # Viewer cannot update issue status; agent can
    assert api_client.patch("/api/issues/1/status", json={"status": "in_progress"}, headers=viewer).status_code == 403
    patch_resp = api_client.patch("/api/issues/1/status", json={"status": "in_progress"}, headers=agent)
    assert patch_resp.status_code == 200
    assert patch_resp.json()["status"] == "in_progress"

    # Settings validation + admin-only
    assert api_client.put(
        "/api/settings",
        json={"issue_tag": "#vinc", "grouping_window_minutes": 45, "daily_sync_time": "11:00", "timezone": "Asia/Karachi"},
        headers=agent,
    ).status_code == 403
    bad_tag = api_client.put(
        "/api/settings",
        json={"issue_tag": "bad tag", "grouping_window_minutes": 45, "daily_sync_time": "11:00", "timezone": "Asia/Karachi"},
        headers=admin,
    )
    assert bad_tag.status_code == 400
    bad_tz = api_client.put(
        "/api/settings",
        json={"issue_tag": "#vinc", "grouping_window_minutes": 45, "daily_sync_time": "11:00", "timezone": "Mars/Olympus"},
        headers=admin,
    )
    assert bad_tz.status_code == 400
    good_settings = api_client.put(
        "/api/settings",
        json={"issue_tag": "#vinc", "grouping_window_minutes": 45, "daily_sync_time": "11:30", "timezone": "Asia/Karachi"},
        headers=admin,
    )
    assert good_settings.status_code == 200
    assert good_settings.json()["issue_tag"] == "#vinc"


def test_issues_search_detail_dashboard_monitoring_and_sync(api_client: TestClient) -> None:
    admin = _login(api_client, "admin@relay.test", "adminpass123")

    # Search inside follow-up message text
    listed = api_client.get("/api/issues", params={"search": "502", "status": "open"}, headers=admin)
    assert listed.status_code == 200
    data = listed.json()
    assert data["total"] == 1
    assert data["items"][0]["message_count"] == 2

    detail = api_client.get("/api/issues/1", headers=admin)
    assert detail.status_code == 200
    assert [m["external_message_id"] for m in detail.json()["messages"]] == ["api-m1", "api-m2"]

    dash = api_client.get("/api/dashboard/summary", headers=admin)
    assert dash.status_code == 200
    assert dash.json()["total_issues"] == 1
    assert dash.json()["open_issues"] == 1
    assert len(dash.json()["latest_activity"]) == 2

    groups = api_client.get("/api/whatsapp/groups", headers=admin).json()
    comm = next(g for g in groups if g["is_community"])
    sub = next(g for g in groups if not g["is_community"])

    # Cannot select a community container as monitored
    assert api_client.put(
        "/api/whatsapp/groups/monitoring", json={"group_ids": [comm["id"]]}, headers=admin
    ).status_code == 400
    upd = api_client.put(
        "/api/whatsapp/groups/monitoring", json={"group_ids": [sub["id"]]}, headers=admin
    )
    assert upd.status_code == 200

    # Trigger sync & verify queued command
    sync_run = api_client.post("/api/sync/run", headers=admin)
    assert sync_run.status_code == 202
    assert sync_run.json()["command"] == "sync_now"
    sync_status = api_client.get("/api/sync/status", headers=admin)
    assert sync_status.status_code == 200
    assert len(sync_status.json()["checkpoints"]) == 1


def test_signup_change_password_and_remove_session(api_client: TestClient) -> None:
    # Signup works with simple password (no complexity restriction)
    signup_resp = api_client.post(
        "/api/auth/signup",
        json={"email": "newuser@relay.test", "password": "123"},
    )
    assert signup_resp.status_code == 201
    token = signup_resp.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    assert signup_resp.json()["user"]["role"] == "admin"

    # Duplicate email rejected
    dup = api_client.post(
        "/api/auth/signup",
        json={"email": "newuser@relay.test", "password": "456"},
    )
    assert dup.status_code == 409

    # Change password works with wrong current rejected, valid current accepted
    bad_pw = api_client.post(
        "/api/auth/change-password",
        json={"current_password": "wrong", "new_password": "abc"},
        headers=headers,
    )
    assert bad_pw.status_code == 400
    good_pw = api_client.post(
        "/api/auth/change-password",
        json={"current_password": "123", "new_password": "abc"},
        headers=headers,
    )
    assert good_pw.status_code == 200

    # Login with new password succeeds, old password fails
    assert api_client.post(
        "/api/auth/login", json={"email": "newuser@relay.test", "password": "123"}
    ).status_code == 401
    assert api_client.post(
        "/api/auth/login", json={"email": "newuser@relay.test", "password": "abc"}
    ).status_code == 200

    # Remove session queues remove_session command & status exposes has_session
    st = api_client.get("/api/whatsapp/status", headers=headers)
    assert st.status_code == 200
    assert "has_session" in st.json()

    rm = api_client.post("/api/whatsapp/session/remove", headers=headers)
    assert rm.status_code == 202
    assert rm.json()["command"] == "remove_session"
