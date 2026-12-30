from __future__ import annotations

import base64
import io
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import segno
from neonize.client import NewClient
from neonize.events import (
    ClientOutdatedEv,
    ConnectedEv,
    ConnectFailureEv,
    DisconnectedEv,
    HistorySyncEv,
    KeepAliveRestoredEv,
    KeepAliveTimeoutEv,
    LoggedOutEv,
    MessageEv,
    OfflineSyncCompletedEv,
    OfflineSyncPreviewEv,
    PairStatusEv,
    StreamReplacedEv,
)
from neonize.utils.jid import Jid2String, build_jid

from relay.db.models import ConnectionStatus

logger = logging.getLogger(__name__)


def _normalize_timestamp(raw: int | float | None) -> datetime:
    if not raw:
        return datetime.now(UTC)
    ts_int = int(raw)
    # Phase 1 POC verified whatsmeow sends millisecond timestamps in Info.Timestamp
    ts_sec = ts_int / 1000.0 if ts_int > 10_000_000_000 else float(ts_int)
    return datetime.fromtimestamp(ts_sec, tz=UTC)


def _extract_text_and_kind(msg: Any) -> tuple[str | None, str]:
    if msg is None:
        return None, "other"
    if msg.conversation:
        return msg.conversation, "text"
    if msg.extendedTextMessage and msg.extendedTextMessage.text:
        return msg.extendedTextMessage.text, "extended_text"
    if msg.imageMessage and msg.imageMessage.caption:
        return msg.imageMessage.caption, "image_caption"
    if msg.videoMessage and msg.videoMessage.caption:
        return msg.videoMessage.caption, "video_caption"
    if msg.documentMessage and msg.documentMessage.caption:
        return msg.documentMessage.caption, "document_caption"
    return None, "other"


def _qr_bytes_to_data_url(data_qr: bytes) -> str:
    qr_text = data_qr.decode("utf-8", errors="replace")
    qr = segno.make(qr_text, error="l")
    buf = io.BytesIO()
    qr.save(buf, kind="png", scale=6, border=2)
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


@dataclass(frozen=True, slots=True)
class DiscoveredGroup:
    external_group_id: str
    group_name: str
    community_jid: str | None
    community_name: str | None
    is_community: bool
    is_joined: bool
    participant_count: int | None


@dataclass(frozen=True, slots=True)
class RawMessageEvent:
    external_message_id: str
    external_group_id: str
    sender_id: str
    sender_alt_id: str | None
    sender_name: str | None
    message_text: str | None
    whatsapp_timestamp: datetime
    is_from_me: bool
    is_group: bool
    message_kind: str


class NeonizeAdapter:
    """Thin adapter around neonize 0.15.0 (Go whatsmeow via ctypes).

    Incorporates all Phase 1 live POC findings:
    - Merges `get_joined_groups()` and `get_sub_groups()` for every Community.
    - Ignores `GroupIsDefaultSub` (returned True for every group).
    - Normalizes millisecond timestamps to UTC `datetime`.
    - Emits `lid_pn` mappings from `HistorySyncEv`.
    - Drops non-content envelopes in the consumer before deduplication.
    - Uses `is_connected` and `is_logged_in` as properties.
    """

    def __init__(
        self,
        *,
        session_dsn: str,
        on_status: Callable[[ConnectionStatus, str | None, str | None], None],
        on_qr: Callable[[str], None],
        on_message: Callable[[RawMessageEvent], None],
        on_lid_mappings: Callable[[list[tuple[str, str]]], None],
        on_connected_hook: Callable[[], None],
    ) -> None:
        self._session_dsn = session_dsn
        if not session_dsn.startswith(("postgres://", "postgresql://", "file:")):
            Path(session_dsn).parent.mkdir(parents=True, exist_ok=True)
        self._on_status = on_status
        self._on_qr = on_qr
        self._on_message = on_message
        self._on_lid_mappings = on_lid_mappings
        self._on_connected_hook = on_connected_hook
        self._client: NewClient | None = None

    @property
    def is_connected(self) -> bool:
        return bool(self._client and self._client.is_connected)

    @property
    def is_logged_in(self) -> bool:
        return bool(self._client and self._client.is_logged_in)

    def _build_client(self) -> NewClient:
        client = NewClient(self._session_dsn)

        @client.event.qr
        def _handle_qr(_c: NewClient, data_qr: bytes) -> None:
            try:
                self._on_qr(_qr_bytes_to_data_url(data_qr))
            except Exception:
                logger.exception("Failed to encode WhatsApp pairing QR")

        @client.event(PairStatusEv)
        def _handle_pair(_c: NewClient, ev: PairStatusEv) -> None:
            acct = Jid2String(ev.ID) if ev.ID and ev.ID.User else None
            if ev.Error:
                self._on_status(ConnectionStatus.ERROR, acct, str(ev.Error))
            else:
                self._on_status(ConnectionStatus.CONNECTING, acct, None)

        @client.event(ConnectedEv)
        def _handle_connected(_c: NewClient, _ev: ConnectedEv) -> None:
            self._on_status(ConnectionStatus.CONNECTED, None, None)
            self._on_connected_hook()

        @client.event(DisconnectedEv)
        def _handle_disconnected(_c: NewClient, ev: DisconnectedEv) -> None:
            self._on_status(
                ConnectionStatus.DISCONNECTED,
                None,
                f"Disconnected: {ev.status}" if ev.status else "Disconnected",
            )

        @client.event(KeepAliveTimeoutEv)
        def _handle_keepalive_timeout(_c: NewClient, _ev: KeepAliveTimeoutEv) -> None:
            logger.warning("WhatsApp keepalive timeout detected")

        @client.event(KeepAliveRestoredEv)
        def _handle_keepalive_restored(_c: NewClient, _ev: KeepAliveRestoredEv) -> None:
            logger.info("WhatsApp keepalive restored")
            self._on_status(ConnectionStatus.CONNECTED, None, None)

        @client.event(LoggedOutEv)
        def _handle_logged_out(_c: NewClient, ev: LoggedOutEv) -> None:
            self._on_status(
                ConnectionStatus.AUTH_EXPIRED,
                None,
                f"Logged out: {ev.Reason}",
            )

        @client.event(StreamReplacedEv)
        def _handle_stream_replaced(_c: NewClient, _ev: StreamReplacedEv) -> None:
            self._on_status(
                ConnectionStatus.ERROR,
                None,
                "Stream replaced: another worker connected with the same WhatsApp session.",
            )

        @client.event(ClientOutdatedEv)
        def _handle_outdated(_c: NewClient, _ev: ClientOutdatedEv) -> None:
            self._on_status(
                ConnectionStatus.ERROR,
                None,
                "WhatsApp reports client outdated; upgrade neonize.",
            )

        @client.event(ConnectFailureEv)
        def _handle_connect_failure(_c: NewClient, ev: ConnectFailureEv) -> None:
            self._on_status(
                ConnectionStatus.ERROR,
                None,
                f"Connect failure ({ev.Reason}): {ev.Message}",
            )

        @client.event(OfflineSyncPreviewEv)
        def _handle_offline_preview(_c: NewClient, ev: OfflineSyncPreviewEv) -> None:
            logger.info(
                "Offline sync replay started",
                extra={"total": ev.Total, "messages": ev.Message},
            )

        @client.event(OfflineSyncCompletedEv)
        def _handle_offline_completed(_c: NewClient, ev: OfflineSyncCompletedEv) -> None:
            logger.info("Offline sync replay completed", extra={"count": ev.Count})

        @client.event(HistorySyncEv)
        def _handle_history_sync(_c: NewClient, ev: HistorySyncEv) -> None:
            data = ev.Data
            mappings: list[tuple[str, str]] = []
            for m in data.phoneNumberToLidMappings:
                if m.lidJid and m.pnJid:
                    mappings.append((m.lidJid, m.pnJid))
            if mappings:
                self._on_lid_mappings(mappings)

            # Forward any historical group messages into the same idempotent pipeline.
            for conv in data.conversations:
                chat_id = conv.id or ""
                if not chat_id.endswith("@g.us"):
                    continue
                for hmsg in conv.messages:
                    wm = hmsg.message
                    if wm is None or not wm.key or not wm.key.id:
                        continue
                    text, kind = _extract_text_and_kind(wm.message)
                    if not text or not text.strip():
                        continue
                    sender = wm.key.participant or chat_id
                    self._on_message(
                        RawMessageEvent(
                            external_message_id=wm.key.id,
                            external_group_id=chat_id,
                            sender_id=sender,
                            sender_alt_id=None,
                            sender_name=wm.pushName or None,
                            message_text=text,
                            whatsapp_timestamp=_normalize_timestamp(wm.messageTimestamp),
                            is_from_me=bool(wm.key.fromMe),
                            is_group=True,
                            message_kind=kind,
                        )
                    )

        @client.event(MessageEv)
        def _handle_message(_c: NewClient, ev: MessageEv) -> None:
            src = ev.Info.MessageSource
            if not src.IsGroup:
                return
            text, kind = _extract_text_and_kind(ev.Message)
            # Phase 1 catch: ignore empty `kind="other"` envelopes BEFORE dedup!
            if not text or not text.strip():
                return
            self._on_message(
                RawMessageEvent(
                    external_message_id=ev.Info.ID,
                    external_group_id=Jid2String(src.Chat),
                    sender_id=Jid2String(src.Sender),
                    sender_alt_id=(
                        Jid2String(src.SenderAlt)
                        if src.SenderAlt and src.SenderAlt.User
                        else None
                    ),
                    sender_name=ev.Info.Pushname or None,
                    message_text=text,
                    whatsapp_timestamp=_normalize_timestamp(ev.Info.Timestamp),
                    is_from_me=bool(src.IsFromMe),
                    is_group=True,
                    message_kind=kind,
                )
            )

        return client

    def connect_blocking(self) -> None:
        self._on_status(ConnectionStatus.CONNECTING, None, None)
        self._client = self._build_client()
        self._client.connect()

    def disconnect(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            try:
                client.stop()
            except Exception:
                logger.exception("Error while stopping neonize client")
            self._on_status(ConnectionStatus.DISCONNECTED, None, None)

    def logout_and_stop(self) -> None:
        """Invalidate the linked WhatsApp device (best-effort) and stop the client."""
        client = self._client
        self._client = None
        if client is not None:
            try:
                if client.is_logged_in:
                    client.logout()
            except Exception:
                logger.warning("Logout call failed while removing session; proceeding to wipe local session", exc_info=True)
            try:
                client.stop()
            except Exception:
                logger.exception("Error while stopping neonize client after logout")

    def wipe_session_store(self) -> None:
        """Remove persisted whatsmeow session files so next connect yields a fresh QR."""
        dsn = self._session_dsn
        if dsn.startswith(("postgres://", "postgresql://")):
            logger.warning("PostgreSQL session store wipe requires manual table truncation for safety")
            return
        if dsn.startswith("file:"):
            return
        base = Path(dsn)
        for suffix in ("", "-wal", "-shm", "-journal"):
            candidate = Path(f"{base}{suffix}")
            if candidate.exists():
                try:
                    candidate.unlink()
                    logger.info("Removed WhatsApp session file", extra={"path": str(candidate)})
                except OSError:
                    logger.exception("Failed removing session file", extra={"path": str(candidate)})

    def discover_groups(self) -> list[DiscoveredGroup]:
        if self._client is None:
            return []
        joined = self._client.get_joined_groups()
        by_jid: dict[str, DiscoveredGroup] = {}
        community_names: dict[str, str] = {}

        # First pass: record joined communities and groups
        for g in joined:
            jid_str = Jid2String(g.JID)
            name = g.GroupName.Name if g.GroupName else ""
            is_comm = bool(g.GroupParent.IsParent) if g.GroupParent else False
            parent_jid = (
                Jid2String(g.GroupLinkedParent.LinkedParentJID)
                if g.GroupLinkedParent and g.GroupLinkedParent.LinkedParentJID.User
                else None
            )
            if is_comm:
                community_names[jid_str] = name
            by_jid[jid_str] = DiscoveredGroup(
                external_group_id=jid_str,
                group_name=name,
                community_jid=parent_jid,
                community_name=None,
                is_community=is_comm,
                is_joined=True,
                participant_count=len(g.Participants),
            )

        # Second pass: merge sub-groups from every Community (Phase 1 catch:
        # get_joined_groups() can omit sub-groups of a community!).
        for g in joined:
            if not (g.GroupParent and g.GroupParent.IsParent):
                continue
            comm_jid = Jid2String(g.JID)
            comm_name = community_names.get(comm_jid)
            try:
                subs = self._client.get_sub_groups(g.JID)
            except Exception:
                logger.exception("Failed fetching sub-groups", extra={"community_jid": comm_jid})
                continue
            for s in subs:
                sub_jid = Jid2String(s.JID)
                sub_name = s.GroupName.Name if s.GroupName else ""
                if sub_jid in by_jid:
                    existing = by_jid[sub_jid]
                    by_jid[sub_jid] = DiscoveredGroup(
                        external_group_id=existing.external_group_id,
                        group_name=existing.group_name or sub_name,
                        community_jid=comm_jid,
                        community_name=comm_name,
                        is_community=existing.is_community,
                        is_joined=True,
                        participant_count=existing.participant_count,
                    )
                else:
                    by_jid[sub_jid] = DiscoveredGroup(
                        external_group_id=sub_jid,
                        group_name=sub_name,
                        community_jid=comm_jid,
                        community_name=comm_name,
                        is_community=False,
                        is_joined=False,
                        participant_count=None,
                    )

        # Fill community_name for any joined group linked to a known community
        for jid_str, item in list(by_jid.items()):
            if item.community_jid and not item.community_name:
                by_jid[jid_str] = DiscoveredGroup(
                    external_group_id=item.external_group_id,
                    group_name=item.group_name,
                    community_jid=item.community_jid,
                    community_name=community_names.get(item.community_jid),
                    is_community=item.is_community,
                    is_joined=item.is_joined,
                    participant_count=item.participant_count,
                )

        return list(by_jid.values())

    def send_direct_message(self, phone: str, text: str) -> None:
        if self._client is None or not self._client.is_connected:
            raise RuntimeError("WhatsApp client is not connected")
        jid = build_jid(phone, server="s.whatsapp.net")
        self._client.send_message(jid, text)

    def request_group_history(
        self,
        *,
        external_group_id: str,
        anchor_message_id: str,
        anchor_from_me: bool,
        anchor_timestamp_sec: int,
        count: int = 50,
    ) -> None:
        if self._client is None or not self._client.is_connected:
            raise RuntimeError("WhatsApp client is not connected")
        user_part = external_group_id.split("@", 1)[0]
        chat = build_jid(user_part, server="g.us")
        self._client.request_history_sync(
            chat=chat,
            message_id=anchor_message_id,
            from_me=anchor_from_me,
            timestamp=anchor_timestamp_sec,
            count=count,
        )
