from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from relay.config import get_settings
from relay.db.models import (
    AppSettings,
    ConnectionStatus,
    User,
    UserRole,
    WhatsAppConnection,
)
from relay.security import hash_password

logger = logging.getLogger(__name__)


def seed_defaults(db: Session) -> None:
    """Idempotently ensure default settings, connection row, and bootstrap admin exist."""
    cfg = get_settings()

    if db.execute(select(AppSettings)).scalars().first() is None:
        db.add(
            AppSettings(
                issue_tag=cfg.default_issue_tag,
                grouping_window_minutes=cfg.default_grouping_window_minutes,
                daily_sync_time=cfg.default_daily_sync_time,
                timezone=cfg.default_timezone,
            )
        )
        logger.info("Seeded default app_settings")

    if db.execute(select(WhatsAppConnection)).scalars().first() is None:
        db.add(
            WhatsAppConnection(
                connection_status=ConnectionStatus.DISCONNECTED.value,
            )
        )
        logger.info("Seeded default whatsapp_connections row")

    if db.execute(select(User)).scalars().first() is None:
        db.add(
            User(
                email=cfg.bootstrap_admin_email.lower().strip(),
                full_name=cfg.bootstrap_admin_name,
                password_hash=hash_password(cfg.bootstrap_admin_password),
                role=UserRole.ADMIN.value,
                is_active=True,
            )
        )
        logger.info(
            "Seeded bootstrap admin user",
            extra={"email": cfg.bootstrap_admin_email.lower().strip()},
        )

    db.commit()
