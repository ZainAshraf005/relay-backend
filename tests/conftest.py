from __future__ import annotations

import os

os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-at-least-32-chars-long")

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from relay.db.base import Base
from relay.db.models import AppSettings, WhatsAppConnection, WhatsAppGroup


@pytest.fixture()
def db_session() -> Session:
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    session = TestingSession()
    session.add(
        AppSettings(
            issue_tag="#issue",
            grouping_window_minutes=30,
            daily_sync_time="11:00",
            timezone="Asia/Karachi",
        )
    )
    session.add(WhatsAppConnection(connection_status="disconnected"))
    session.commit()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture()
def monitored_group(db_session: Session) -> WhatsAppGroup:
    group = WhatsAppGroup(
        external_group_id="120363000000000001@g.us",
        group_name="Live Support",
        community_jid="120363000000000099@g.us",
        community_name="Support Community",
        is_community=False,
        is_joined=True,
        is_monitored=True,
    )
    db_session.add(group)
    db_session.commit()
    db_session.refresh(group)
    return group
