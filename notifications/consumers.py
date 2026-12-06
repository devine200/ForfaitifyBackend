import asyncio
import json
import logging
from urllib.parse import parse_qs, unquote

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache

from common.runtime import is_prod

logger = logging.getLogger(__name__)
User = get_user_model()

AUTH_TIMEOUT_SECONDS = 20


@database_sync_to_async
def user_from_ws_ticket(raw: str):
    """Resolve + delete single-use WS ticket (AUDIT-012)."""
    ticket = (raw or "").strip()
    if not ticket:
        return None
    key = f"ws_ticket:{ticket}"
    user_id = cache.get(key)
    if not user_id:
        return None
    cache.delete(key)
    try:
        return User.objects.get(id=user_id, is_active=True)
    except User.DoesNotExist:
        return None


@database_sync_to_async
def authorize_invoice_room(user, invoice_id: str) -> bool:
    from invoices.models import Invoice
    from invoices.services import user_can_subscribe_invoice

    invoice = Invoice.objects.filter(pk=invoice_id).select_related("pool").first()
    if not invoice:
        return False
    return user_can_subscribe_invoice(user, invoice)


@database_sync_to_async
def authorize_ticket_room(user, ticket_id: str) -> bool:
    from support.models import SupportTicket

    if getattr(user, "is_admin", False):
        return True
    return SupportTicket.objects.filter(pk=ticket_id, requester=user).exists()


class LiveConsumer(AsyncWebsocketConsumer):
    """Authenticated live bus: invalidate signals + notification.created."""

    user = None
    user_group = None
    rooms: set[str]
    _auth_timeout_task: asyncio.Task | None

    async def connect(self):
        self.rooms = set()
        self.user = AnonymousUser()
        self.user_group = None
        self._auth_timeout_task = None

        qs = self.scope.get("query_string", b"").decode()
        params = parse_qs(qs)
        token_list = params.get("token") or []
        token = unquote(token_list[0]) if token_list else None
        if token:
            # AUDIT-012: prod rejects ?token= entirely (JWT-in-query leak).
            if is_prod():
                await self.close(code=4001)
                return
            user = await user_from_ws_ticket(token)
            if user is None:
                await self.close(code=4001)
                return
            self.user = user
            await self._join_user_groups()
            await self.accept()
            await self.send_json({"v": 1, "type": "connected", "ts": None})
            return

        # Accept first; require auth message within AUTH_TIMEOUT_SECONDS.
        await self.accept()
        self._auth_timeout_task = asyncio.create_task(self._close_if_unauthenticated())

    async def _close_if_unauthenticated(self):
        try:
            await asyncio.sleep(AUTH_TIMEOUT_SECONDS)
            if not getattr(self.user, "is_authenticated", False):
                try:
                    await self.send_json({"type": "error", "code": "auth_timeout"})
                except Exception:
                    pass
                await self.close(code=4001)
        except asyncio.CancelledError:
            pass

    def _cancel_auth_timeout(self):
        task = getattr(self, "_auth_timeout_task", None)
        if task is not None and not task.done():
            task.cancel()
        self._auth_timeout_task = None

    async def _join_user_groups(self):
        self.user_group = f"user.{self.user.id}"
        await self.channel_layer.group_add(self.user_group, self.channel_name)
        if getattr(self.user, "is_admin", False):
            await self.channel_layer.group_add("role.admin", self.channel_name)

    async def disconnect(self, code):
        self._cancel_auth_timeout()
        if self.user_group:
            await self.channel_layer.group_discard(self.user_group, self.channel_name)
        if getattr(self.user, "is_admin", False):
            await self.channel_layer.group_discard("role.admin", self.channel_name)
        for room in list(self.rooms):
            await self.channel_layer.group_discard(room, self.channel_name)
        self.rooms.clear()

    async def receive(self, text_data=None, bytes_data=None):
        if not text_data:
            return
        try:
            data = json.loads(text_data)
        except json.JSONDecodeError:
            return
        msg_type = data.get("type")
        if msg_type == "auth":
            if getattr(self.user, "is_authenticated", False):
                return
            user = await user_from_ws_ticket(data.get("token") or "")
            if user is None or not user.is_active:
                self._cancel_auth_timeout()
                await self.close(code=4001)
                return
            self.user = user
            self._cancel_auth_timeout()
            await self._join_user_groups()
            await self.send_json({"v": 1, "type": "connected", "ts": None})
            return
        if not getattr(self.user, "is_authenticated", False):
            await self.close(code=4001)
            return
        if msg_type == "ping":
            await self.send_json({"v": 1, "type": "pong"})
            return
        if msg_type == "subscribe":
            raw_room = data.get("room")
            room = self._parse_room(raw_room)
            if not room:
                return
            if not await self._authorize_room(room):
                await self.send_json(
                    {"v": 1, "type": "error", "code": "forbidden", "room": raw_room}
                )
                return
            if room not in self.rooms:
                await self.channel_layer.group_add(room, self.channel_name)
                self.rooms.add(room)
            return
        if msg_type == "unsubscribe":
            room = self._parse_room(data.get("room"))
            if room and room in self.rooms:
                await self.channel_layer.group_discard(room, self.channel_name)
                self.rooms.discard(room)

    async def _authorize_room(self, room: str) -> bool:
        kind, _, rid = room.partition(".")
        if kind == "invoice" and rid:
            return await authorize_invoice_room(self.user, rid)
        if kind == "ticket" and rid:
            return await authorize_ticket_room(self.user, rid)
        return False

    def _parse_room(self, raw: str | None) -> str | None:
        if not raw or "|" not in raw:
            return None
        kind, rid = raw.split("|", 1)
        if kind == "invoice" and rid:
            return f"invoice.{rid}"
        if kind == "ticket" and rid:
            return f"ticket.{rid}"
        return None

    async def live_event(self, event):
        message = event.get("message") or {}
        await self.send_json(message)

    async def send_json(self, content):
        await self.send(text_data=json.dumps(content))
