"""SPEC-05 lot 3 — connexion WebSocket par ticket à usage unique (R-53)."""

from unittest.mock import patch

from channels.db import database_sync_to_async
from channels.testing import WebsocketCommunicator
from django.core.cache import cache
from django.test import TransactionTestCase
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from back_sentaa.asgi import application
from chat.models import Conversation
from marketplace.models import Category
from marketplace.models import Listing
from users.models import User
from users.services.sessions import close_sessions


class WebSocketTicketTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            "+237670000001", first_name="A", last_name="T"
        )
        seller = User.objects.create_user("+237670000002", first_name="V")
        listing = Listing.objects.create(
            seller=seller,
            title="Objet",
            description="d",
            price=1000,
            category=Category.objects.create(name="C", slug="spec05-ws"),
        )
        self.conversation = Conversation.objects.create(listing=listing)
        self.conversation.participants.set([self.user, seller])

    @database_sync_to_async
    def ticket(self):
        client = APIClient()
        client.force_authenticate(self.user)
        response = client.post("/api/ws-ticket/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["expires_in"], 30)
        return response.data["ticket"]

    def socket(self, query):
        return WebsocketCommunicator(
            application, f"/ws/chat/{self.conversation.id}/?{query}"
        )

    async def connects(self, query):
        socket = self.socket(query)
        connected, _ = await socket.connect()
        await socket.disconnect()
        return connected

    async def test_ticket_opens_one_connection(self):
        ticket = await self.ticket()
        self.assertTrue(await self.connects(f"ticket={ticket}"))
        self.assertFalse(await self.connects(f"ticket={ticket}"))

    async def test_session_token_is_no_longer_accepted_in_the_url(self):
        refresh = await database_sync_to_async(RefreshToken.for_user)(self.user)
        for query in (f"token={refresh.access_token}", f"ticket={refresh}", "ticket="):
            with self.subTest(query=query[:8]):
                self.assertFalse(await self.connects(query))

    async def test_disabled_member_cannot_connect(self):
        ticket = await self.ticket()
        await User.objects.filter(pk=self.user.pk).aupdate(is_active=False)
        self.assertFalse(await self.connects(f"ticket={ticket}"))

    async def test_open_connection_is_closed_with_the_sessions(self):
        socket = self.socket(f"ticket={await self.ticket()}")
        self.assertTrue((await socket.connect())[0])

        await database_sync_to_async(close_sessions)(self.user.pk)

        event = await socket.receive_output(timeout=5)
        self.assertEqual((event["type"], event["code"]), ("websocket.close", 4001))

    def test_ticket_requires_authentication(self):
        self.assertEqual(APIClient().post("/api/ws-ticket/").status_code, 401)

    def test_ticket_expires(self):
        with patch("chat.tickets.cache.set") as cache_set:
            client = APIClient()
            client.force_authenticate(self.user)
            client.post("/api/ws-ticket/")
        timeouts = [call.kwargs.get("timeout") for call in cache_set.call_args_list]
        self.assertIn(30, timeouts)
