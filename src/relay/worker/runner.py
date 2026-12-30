from __future__ import annotations

import fcntl
import json
import logging
import queue
import signal
import threading
import time
from collections.abc import Callable
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from relay.config import get_settings
from relay.db.base import utc_now
from relay.db.models import (
    AppSettings,
    CommandStatus,
    ConnectionStatus,
    Issue,
    LinearConfig,
    WhatsAppConnection,
    WhatsAppGroup,
    WorkerCommand,
)
from relay.db.session import SessionLocal, engine
from relay.logging import configure_logging
from relay.security import encrypt_secret
from relay.services.issue_processor import (
    IncomingMessage,
    process_incoming_message,
    upsert_lid_mapping,
)
from relay.services.linear_service import SEND_WHATSAPP_MESSAGES_COMMAND, sync_pending_issues_to_linear
from relay.services.seed import seed_defaults
from relay.services.sync_service import run_reconciliation
from relay.worker.neonize_adapter import DiscoveredGroup, NeonizeAdapter, RawMessageEvent

logger = logging.getLogger(__name__)


class SingleInstanceLock:
    """Prevents duplicate WhatsApp worker instances sharing one session."""

    def __init__(self) -> None:
        self._cfg = get_settings()
        self._pg_conn: Any = None
        self._lock_fh: Any = None

    def acquire(self) -> bool:
        if engine.dialect.name == "postgresql":
            conn = engine.connect()
            acquired = conn.execute(
                text("SELECT pg_try_advisory_lock(:lock_id)"),
                {"lock_id": self._cfg.worker_advisory_lock_id},
            ).scalar()
            if not acquired:
                conn.close()
                return False
            self._pg_conn = conn
            return True

        fh = open(self._cfg.worker_lock_file, "w+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fh.close()
            return False
        self._lock_fh = fh
        return True

    def release(self) -> None:
        if self._pg_conn is not None:
            try:
                self._pg_conn.execute(
                    text("SELECT pg_advisory_unlock(:lock_id)"),
                    {"lock_id": self._cfg.worker_advisory_lock_id},
                )
            finally:
                self._pg_conn.close()
                self._pg_conn = None
        if self._lock_fh is not None:
            try:
                fcntl.flock(self._lock_fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._lock_fh.close()
                self._lock_fh = None


def _get_connection_row(db: Session) -> WhatsAppConnection:
    row = db.execute(select(WhatsAppConnection).order_by(WhatsAppConnection.id.asc())).scalars().first()
    if row is None:
        row = WhatsAppConnection(connection_status=ConnectionStatus.DISCONNECTED.value)
        db.add(row)
        db.flush()
    return row


def upsert_discovered_groups(db: Session, groups: list[DiscoveredGroup]) -> int:
    count = 0
    for g in groups:
        existing = db.execute(
            select(WhatsAppGroup).where(WhatsAppGroup.external_group_id == g.external_group_id)
        ).scalar_one_or_none()
        if existing is None:
            db.add(
                WhatsAppGroup(
                    external_group_id=g.external_group_id,
                    group_name=g.group_name,
                    community_jid=g.community_jid,
                    community_name=g.community_name,
                    is_community=g.is_community,
                    is_joined=g.is_joined,
                    participant_count=g.participant_count,
                    is_monitored=False,
                )
            )
        else:
            if g.group_name:
                existing.group_name = g.group_name
            existing.community_jid = g.community_jid
            existing.community_name = g.community_name
            existing.is_community = g.is_community
            existing.is_joined = g.is_joined
            if g.participant_count is not None:
                existing.participant_count = g.participant_count
            existing.updated_at = utc_now()
        count += 1
    db.commit()
    return count


class RelayWorker:
    def __init__(self) -> None:
        self.cfg = get_settings()
        self.stop_event = threading.Event()
        self.event_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.scheduler = BackgroundScheduler()
        self._job_schedules: dict[str, tuple[str, str] | None] = {}
        self._wa_thread: threading.Thread | None = None
        self._manual_disconnect = False
        self._last_reconnect_attempt = time.monotonic()
        self.adapter = NeonizeAdapter(
            session_dsn=self.cfg.whatsapp_session_dsn,
            on_status=lambda st, acct, err: self.event_queue.put(("status", (st, acct, err))),
            on_qr=lambda qr_url: self.event_queue.put(("qr", qr_url)),
            on_message=lambda msg: self.event_queue.put(("message", msg)),
            on_lid_mappings=lambda pairs: self.event_queue.put(("lid_mappings", pairs)),
            on_connected_hook=lambda: self.event_queue.put(("refresh_groups", None)),
        )

    def _stop_wa_thread(self, *, logout: bool = False) -> None:
        if logout:
            self.adapter.logout_and_stop()
        else:
            self.adapter.disconnect()
        thread = self._wa_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=10.0)
        self._wa_thread = None

    def _reset_session_in_db(self, db: Session) -> None:
        conn = _get_connection_row(db)
        conn.account_identifier = None
        conn.connection_status = ConnectionStatus.CONNECTING.value
        conn.qr_code_data_url = None
        conn.qr_updated_at = None
        conn.last_connected_at = None
        conn.last_disconnected_at = utc_now()
        conn.last_error = None
        conn.worker_heartbeat_at = utc_now()

        # Remove groups that have no recorded issues so a newly linked account
        # starts with a clean discovery list; keep groups referenced by issues.
        referenced_ids = set(db.execute(select(Issue.source_group_id).distinct()).scalars().all())
        groups = db.execute(select(WhatsAppGroup)).scalars().all()
        for g in groups:
            if g.id in referenced_ids:
                g.is_monitored = False
            else:
                db.delete(g)
        db.commit()

    def _start_wa_thread(self) -> None:
        if self._wa_thread is not None and self._wa_thread.is_alive():
            return
        self._last_reconnect_attempt = time.monotonic()
        self._wa_thread = threading.Thread(
            target=self._run_wa_loop,
            name="relay-neonize",
            daemon=True,
        )
        self._wa_thread.start()

    def _run_wa_loop(self) -> None:
        try:
            self.adapter.connect_blocking()
        except Exception as exc:
            logger.exception("WhatsApp client thread exited with error")
            self.event_queue.put(("status", (ConnectionStatus.ERROR, None, str(exc))))

    def _sync_scheduler_with_db(self) -> None:
        with SessionLocal() as db:
            app_settings = db.execute(select(AppSettings).order_by(AppSettings.id.asc())).scalars().first()
            if app_settings is None:
                return
            linear_config = (
                db.execute(select(LinearConfig).order_by(LinearConfig.id.asc())).scalars().first()
            )
            reconciliation_schedule = (app_settings.daily_sync_time, app_settings.timezone)
            linear_schedule = None
            if (
                linear_config is not None
                and linear_config.encrypted_api_key
                and linear_config.team_id
                and linear_config.auto_sync_enabled
            ):
                linear_schedule = (linear_config.daily_sync_time, app_settings.timezone)
        self._ensure_daily_job("daily_reconciliation", self._run_scheduled_sync, reconciliation_schedule)
        self._ensure_daily_job("daily_linear_sync", self._run_scheduled_linear_sync, linear_schedule)

    def _ensure_daily_job(
        self, job_id: str, func: Callable[[], None], schedule: tuple[str, str] | None
    ) -> None:
        """Converge the APScheduler job `job_id` to `schedule` (HH:MM, tz); None removes it."""
        if schedule == self._job_schedules.get(job_id):
            return
        if schedule is None:
            if self.scheduler.get_job(job_id) is not None:
                self.scheduler.remove_job(job_id)
            self._job_schedules[job_id] = None
            logger.info("Removed daily job", extra={"job_id": job_id})
            return
        sync_time, tz_name = schedule
        try:
            hour_str, minute_str = sync_time.split(":", 1)
            trigger = CronTrigger(hour=int(hour_str), minute=int(minute_str), timezone=ZoneInfo(tz_name))
            self.scheduler.add_job(
                func,
                trigger=trigger,
                id=job_id,
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
            self._job_schedules[job_id] = schedule
            logger.info(
                "Configured daily job",
                extra={"job_id": job_id, "daily_sync_time": sync_time, "timezone": tz_name},
            )
        except Exception:
            logger.exception("Invalid daily job schedule", extra={"job_id": job_id, "schedule": schedule})

    def _run_scheduled_linear_sync(self) -> None:
        logger.info("Running scheduled daily Linear sync")
        try:
            with SessionLocal() as db:
                run = sync_pending_issues_to_linear(db, trigger_type="daily")
                summary = {
                    "status": run.status,
                    "issues_count": run.issues_count,
                    "linear_issue": run.linear_issue_identifier,
                }
            logger.info("Scheduled daily Linear sync finished", extra=summary)
        except Exception:
            logger.exception("Scheduled daily Linear sync failed")

    def _run_scheduled_sync(self) -> None:
        logger.info("Running scheduled daily reconciliation")
        with SessionLocal() as db:
            requester = self.adapter if self.adapter.is_connected else None
            summary = run_reconciliation(db, requester=requester)
        logger.info("Scheduled daily reconciliation finished", extra=summary)

    def _drain_events(self) -> None:
        while True:
            try:
                kind, payload = self.event_queue.get_nowait()
            except queue.Empty:
                break
            try:
                self._handle_event(kind, payload)
            except Exception:
                logger.exception("Failed handling worker event", extra={"event_kind": kind})

    def _handle_event(self, kind: str, payload: Any) -> None:
        with SessionLocal() as db:
            if kind == "status":
                status, acct, err = payload
                conn = _get_connection_row(db)
                conn.connection_status = status.value
                conn.encrypted_session_ref = encrypt_secret(self.cfg.whatsapp_session_dsn)
                if acct:
                    conn.account_identifier = acct
                if status == ConnectionStatus.CONNECTED:
                    conn.last_connected_at = utc_now()
                    conn.last_error = None
                    conn.qr_code_data_url = None
                    conn.qr_updated_at = None
                elif status == ConnectionStatus.DISCONNECTED:
                    conn.last_disconnected_at = utc_now()
                    conn.last_error = err
                else:
                    conn.last_error = err
                conn.worker_heartbeat_at = utc_now()
                db.commit()
            elif kind == "qr":
                conn = _get_connection_row(db)
                conn.qr_code_data_url = payload
                conn.qr_updated_at = utc_now()
                conn.connection_status = ConnectionStatus.CONNECTING.value
                conn.worker_heartbeat_at = utc_now()
                db.commit()
            elif kind == "lid_mappings":
                for lid_jid, pn_jid in payload:
                    upsert_lid_mapping(db, lid_jid, pn_jid)
                db.commit()
            elif kind == "refresh_groups":
                groups = self.adapter.discover_groups()
                total = upsert_discovered_groups(db, groups)
                logger.info("Refreshed WhatsApp groups and communities", extra={"count": total})
            elif kind == "message":
                raw: RawMessageEvent = payload
                process_incoming_message(
                    db,
                    IncomingMessage(
                        external_message_id=raw.external_message_id,
                        external_group_id=raw.external_group_id,
                        sender_id=raw.sender_id,
                        sender_alt_id=raw.sender_alt_id,
                        sender_name=raw.sender_name,
                        message_text=raw.message_text,
                        whatsapp_timestamp=raw.whatsapp_timestamp,
                        is_from_me=raw.is_from_me,
                        message_kind=raw.message_kind,
                    ),
                )
                db.commit()

    def _process_pending_commands(self) -> None:
        with SessionLocal() as db:
            commands = db.execute(
                select(WorkerCommand)
                .where(WorkerCommand.status == CommandStatus.PENDING.value)
                .order_by(WorkerCommand.created_at.asc(), WorkerCommand.id.asc())
                .limit(10)
            ).scalars().all()
            for cmd in commands:
                cmd.status = CommandStatus.PROCESSING.value
                db.commit()
                try:
                    if cmd.command == "connect":
                        self._manual_disconnect = False
                        self._start_wa_thread()
                    elif cmd.command == "disconnect":
                        self._manual_disconnect = True
                        self._stop_wa_thread()
                    elif cmd.command == "reconnect":
                        self._manual_disconnect = False
                        self._stop_wa_thread()
                        self._start_wa_thread()
                    elif cmd.command == "remove_session":
                        self._manual_disconnect = False
                        self._stop_wa_thread(logout=True)
                        # Discard stale events queued by the old session before wiping.
                        while not self.event_queue.empty():
                            try:
                                self.event_queue.get_nowait()
                            except queue.Empty:
                                break
                        self.adapter.wipe_session_store()
                        self._reset_session_in_db(db)
                        self._start_wa_thread()
                    elif cmd.command == "refresh_groups":
                        if self.adapter.is_connected:
                            groups = self.adapter.discover_groups()
                            upsert_discovered_groups(db, groups)
                        else:
                            raise RuntimeError("WhatsApp is not connected")
                    elif cmd.command == "sync_now":
                        requester = self.adapter if self.adapter.is_connected else None
                        run_reconciliation(db, requester=requester)
                    elif cmd.command == SEND_WHATSAPP_MESSAGES_COMMAND:
                        self._send_whatsapp_messages(json.loads(cmd.payload_json or "{}"))
                    else:
                        raise ValueError(f"Unknown worker command: {cmd.command}")
                    cmd.status = CommandStatus.COMPLETED.value
                    cmd.error = None
                except Exception as exc:
                    logger.exception("Worker command failed", extra={"command": cmd.command})
                    cmd.status = CommandStatus.FAILED.value
                    cmd.error = str(exc)[:1000]
                finally:
                    cmd.processed_at = utc_now()
                    db.commit()

    def _send_whatsapp_messages(self, payload: dict[str, Any]) -> None:
        recipients: list[str] = payload.get("recipients") or []
        message: str = payload.get("message") or ""
        if not self.adapter.is_connected:
            raise RuntimeError("WhatsApp is not connected")
        failed: list[str] = []
        for phone in recipients:
            try:
                self.adapter.send_direct_message(phone, message)
            except Exception:
                logger.exception("Failed sending WhatsApp message", extra={"phone": phone})
                failed.append(phone)
        if failed:
            raise RuntimeError(f"Failed to send WhatsApp message to: {', '.join(failed)}")

    def _update_heartbeat(self) -> None:
        with SessionLocal() as db:
            conn = _get_connection_row(db)
            conn.worker_heartbeat_at = utc_now()
            db.commit()

    def run(self) -> int:
        lock = SingleInstanceLock()
        if not lock.acquire():
            logger.error("Another Relay WhatsApp worker instance is already running; exiting.")
            return 1

        def _handle_signal(_sig: int, _frame: Any) -> None:
            logger.info("Worker received shutdown signal")
            self.stop_event.set()

        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)

        with SessionLocal() as db:
            seed_defaults(db)

        self.scheduler.start()
        self._sync_scheduler_with_db()
        self._start_wa_thread()
        logger.info("Relay WhatsApp worker started")

        last_hb = 0.0
        try:
            while not self.stop_event.is_set():
                self._drain_events()
                self._process_pending_commands()
                self._sync_scheduler_with_db()
                now_mono = time.monotonic()
                if now_mono - last_hb >= 15.0:
                    self._update_heartbeat()
                    last_hb = now_mono
                # Auto-reconnect watchdog so monitoring stays live 24/7 unless manually disconnected.
                if (
                    not self._manual_disconnect
                    and (self._wa_thread is None or not self._wa_thread.is_alive())
                    and now_mono - self._last_reconnect_attempt >= 15.0
                ):
                    logger.warning("WhatsApp worker thread stopped unexpectedly; restarting connection")
                    self._start_wa_thread()
                self.stop_event.wait(self.cfg.worker_poll_interval_seconds)
        finally:
            self.scheduler.shutdown(wait=False)
            self._stop_wa_thread()
            lock.release()
            logger.info("Relay WhatsApp worker stopped")
        return 0


def main() -> None:
    cfg = get_settings()
    configure_logging(cfg.log_level)
    raise SystemExit(RelayWorker().run())


if __name__ == "__main__":
    main()
