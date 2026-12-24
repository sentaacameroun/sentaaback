"""SPEC-04 lot 2 — ouverture d'une conversation (R-35, R-36)."""

import threading
import time
from decimal import Decimal
from unittest.mock import patch

from django.db import connection
from django.test import TransactionTestCase
from rest_framework.test import APITestCase

from chat.models import Conversation
from escrow.models import Order
from marketplace.models import Category
from marketplace.models import Listing
from users.models import User

URL = "/api/chat/conversations/"


class ChatData:
    def setUp(self):
        self.buyer, self.seller, self.stranger = (
            User.objects.create_user(
                phone_number=f"+23769200000{i}", first_name=f"U{i}", last_name="T"
            )
            for i in range(3)
        )
        self.listing = Listing.objects.create(
            seller=self.seller,
            title="Objet",
            description="d",
            price=1000,
            category=Category.objects.create(name="Test", slug="test"),
        )

    def make_order(self):
        return Order.objects.create(
            buyer=self.buyer,
            listing=self.listing,
            item_price=Decimal("1000"),
            service_fee=Decimal("30"),
            total_amount=Decimal("1530"),
        )


class ConversationCreationTests(ChatData, APITestCase):
    def post(self, user, **data):
        self.client.force_authenticate(user)
        return self.client.post(URL, data)

    def set_listing_status(self, status):
        Listing.objects.filter(pk=self.listing.pk).update(status=status)

    def test_stranger_cannot_open_a_conversation_on_someone_elses_order(self):
        response = self.post(self.stranger, order=self.make_order().id)

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Conversation.objects.exists())

    def test_both_parties_of_an_order_share_one_conversation(self):
        order = self.make_order()

        from_buyer = self.post(self.buyer, order=order.id)
        from_seller = self.post(self.seller, order=order.id)

        self.assertEqual((from_buyer.status_code, from_seller.status_code), (201, 201))
        self.assertEqual(from_buyer.data["id"], from_seller.data["id"])
        self.assertEqual(Conversation.objects.get().order, order)

    def test_unavailable_listing_is_closed_to_strangers(self):
        for status in ("archived", "sold", "reserved"):
            self.set_listing_status(status)
            with self.subTest(status=status):
                response = self.post(self.stranger, listing=self.listing.id)
                self.assertEqual(response.status_code, 400)
        self.assertFalse(Conversation.objects.exists())

    def test_buyer_of_a_sold_listing_can_still_write_to_the_seller(self):
        self.make_order()
        self.set_listing_status("sold")
        self.assertEqual(
            self.post(self.buyer, listing=self.listing.id).status_code, 201
        )

    def test_existing_conversation_can_be_reopened_once_the_listing_is_sold(self):
        first = self.post(self.stranger, listing=self.listing.id)
        self.set_listing_status("sold")

        again = self.post(self.stranger, listing=self.listing.id)

        self.assertEqual(again.status_code, 201)
        self.assertEqual(again.data["id"], first.data["id"])


class ConversationRaceTests(ChatData, TransactionTestCase):
    def test_simultaneous_openings_create_a_single_conversation(self):
        create = Conversation.objects.create
        barrier = threading.Barrier(2, timeout=10)
        errors = []

        def slow_create(**kwargs):
            # Laisse à l'autre requête le temps de constater, elle aussi, l'absence de
            # conversation : sans verrou, les deux en créent une.
            time.sleep(0.5)
            return create(**kwargs)

        def open_conversation():
            try:
                barrier.wait()
                Conversation.get_or_create_for_listing(
                    self.buyer, self.seller, self.listing
                )
            except Exception as exc:  # remonté dans le test ci-dessous
                errors.append(exc)
            finally:
                connection.close()

        with patch.object(Conversation.objects, "create", side_effect=slow_create):
            threads = [threading.Thread(target=open_conversation) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=20)

        self.assertEqual(errors, [])
        self.assertEqual(Conversation.objects.count(), 1)
        self.assertEqual(Conversation.objects.get().participants.count(), 2)
