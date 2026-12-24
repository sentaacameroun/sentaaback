from urllib.parse import parse_qs

from channels.db import database_sync_to_async
from channels.middleware import BaseMiddleware
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser

from chat.tickets import redeem_ticket


@database_sync_to_async
def get_user_from_ticket(ticket):
    user_id = redeem_ticket(ticket)
    if user_id is None:
        return AnonymousUser()
    user = get_user_model().objects.filter(pk=user_id, is_active=True).first()
    return user or AnonymousUser()


class TicketAuthMiddleware(BaseMiddleware):
    """Auth des WebSockets par ticket à usage unique (`?ticket=...`, voir chat/tickets.py)."""

    async def __call__(self, scope, receive, send):
        query_string = parse_qs(scope.get("query_string", b"").decode())
        ticket = query_string.get("ticket", [None])[0]
        scope["user"] = (
            await get_user_from_ticket(ticket) if ticket else AnonymousUser()
        )
        return await super().__call__(scope, receive, send)
