"""SPEC-01 : stock, échéances, litiges, remboursements et livraisons échouées. Aucun test ne
touche le réseau."""

import importlib
import io
import re
import threading
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.apps import apps as django_apps
from django.conf import settings
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Permission
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db import IntegrityError
from django.db import transaction
from django.test import override_settings
from django.test import TestCase
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from PIL import Image
from rest_framework.test import APIClient

from escrow import tasks
from escrow.models import Dispute
from escrow.models import Order
from escrow.models import PaymentTransaction
from escrow.models import Payout
from escrow.services import payouts
from escrow.services.collect import apply_verified_collect_result
from escrow.services.collect import CollectService
from escrow.services.collect import OrderNotPayable
from escrow.services.order_lifecycle import ALLOWED_TRANSITIONS
from escrow.services.order_lifecycle import OrderLifecycleError
from escrow.services.order_lifecycle import OrderLifecycleService
from escrow.services.providers import get_payment_client
from escrow.services.providers import ProviderResult
from escrow.services.providers import STATUS_FAILED
from escrow.services.providers import STATUS_PENDING
from escrow.services.providers import STATUS_SUCCESSFUL
from logistics.models import Delivery
from marketplace.models import Category
from marketplace.models import Listing
from marketplace.models import Offer
from users.models import PayoutAccount
from users.models import User

CLIENT = "escrow.services.providers.notchpay.NotchPayClient"
BUYER_PHONE = "+237671000001"


def client_for(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def png(name="photo.png"):
    buffer = io.BytesIO()
    Image.new("RGB", (4, 4)).save(buffer, "PNG")
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/png")


class Fixtures:
    def make_fixtures(self):
        cache.clear()
        self.buyer = User.objects.create_user(BUYER_PHONE, first_name="Acheteur")
        self.other = User.objects.create_user("+237671000004", first_name="Autre")
        self.seller = User.objects.create_user("+237671000002", first_name="Vendeur")
        self.courier = User.objects.create_user(
            "+237671000003", first_name="Livreur", is_courier=True
        )
        self.courier2 = User.objects.create_user(
            "+237671000005", first_name="Livreur2", is_courier=True
        )
        self.staff = User.objects.create_user(
            "+237671000006", first_name="Staff", is_staff=True
        )
        self.listing = Listing.objects.create(
            seller=self.seller,
            title="Objet",
            description="d",
            price=1000,
            quantity=1,
            category=Category.objects.create(name="Test", slug="spec01"),
        )

    def order_via_api(self, user=None, **data):
        return client_for(user or self.buyer).post(
            "/api/orders/", {"listing": self.listing.id, **data}
        )

    def pending_order(self, **data):
        response = self.order_via_api(**data)
        self.assertEqual(response.status_code, 201, response.data)
        return Order.objects.get(pk=response.data["id"])

    def open_collect(self, order, **fields):
        return PaymentTransaction.objects.create(
            order=order,
            transaction_type="collect",
            amount=order.total_amount,
            channel="mtn",
            phone_number=BUYER_PHONE,
            status="pending",
            provider="notchpay",
            **fields,
        )

    def pay(self, order, txn=None):
        txn = txn or self.open_collect(order)
        with transaction.atomic():
            apply_verified_collect_result(
                txn,
                ProviderResult(
                    provider_reference="trx.1",
                    status=STATUS_SUCCESSFUL,
                    raw={},
                    amount=txn.amount,
                    currency="XAF",
                ),
            )
        order.refresh_from_db()
        return txn

    def order_in(self, status, **data):
        """Commande menée jusqu'à `status` par le vrai parcours."""
        order = self.pending_order(**data)
        if status == "pending":
            return order
        self.pay(order)
        if status == "paid_escrow":
            return order
        Delivery.objects.filter(order=order).update(
            courier=self.courier, status="assigned"
        )
        OrderLifecycleService.mark_shipped(order.id, self.courier)
        Delivery.objects.filter(order=order).update(status="in_transit")
        if status != "shipped":
            Delivery.objects.filter(order=order).update(status="delivered")
            OrderLifecycleService.mark_delivered(order.id, self.courier)
        if status == "disputed":
            OrderLifecycleService.open_dispute(
                order.id, self.buyer, reason="damaged", description="Cassé"
            )
        if status == "completed":
            OrderLifecycleService.complete_and_release(order.id, self.buyer)
        order.refresh_from_db()
        self.assertEqual(order.status, status)
        return order

    def overdue(self, order):
        Order.objects.filter(pk=order.pk).update(
            deadline_at=timezone.now() - timedelta(minutes=1)
        )

    def assertStock(self, quantity, status):
        self.listing.refresh_from_db()
        self.assertEqual(
            (self.listing.quantity, self.listing.status), (quantity, status)
        )

    def assertStatus(self, order, status):
        order.refresh_from_db()
        self.assertEqual(order.status, status)


@override_settings(PAYMENT_PROVIDER="notchpay")
class LifecycleTestCase(Fixtures, TestCase):
    def setUp(self):
        self.make_fixtures()
        self.transfer = self.start_patch(f"{CLIENT}.initialize_transfer")
        self.transfer.return_value = ProviderResult(
            provider_reference="trf.1", status=STATUS_PENDING, raw={}
        )
        self.start_patch(f"{CLIENT}.unavailable_payout_channels").return_value = set()

    def start_patch(self, target):
        patcher = patch(target)
        self.addCleanup(patcher.stop)
        return patcher.start()


class StockTests(LifecycleTestCase):
    def test_last_unit_can_only_be_ordered_once(self):
        self.pending_order()

        response = self.order_via_api(user=self.other)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(Order.objects.count(), 1)
        self.assertStock(0, "reserved")

    def test_several_units_are_priced_and_taken_from_stock(self):
        Listing.objects.update(quantity=5)

        order = self.pending_order(quantity=3)

        self.assertEqual(order.item_price, Decimal("3000"))
        self.assertEqual(order.unit_price, Decimal("1000"))
        self.assertEqual(order.service_fee, Decimal("90"))
        self.assertEqual(order.shipping_fee, Decimal("500"))
        self.assertEqual(order.total_amount, Decimal("3590"))
        self.assertStock(2, "active")

    def test_cannot_order_more_than_available_nor_less_than_one(self):
        Listing.objects.update(quantity=2)
        for quantity in (3, 0, -1):
            with self.subTest(quantity=quantity):
                response = self.order_via_api(quantity=quantity)
                self.assertEqual(response.status_code, 400)
        self.assertStock(2, "active")

    def test_total_too_large_for_the_database_is_refused(self):
        Listing.objects.update(quantity=2_000_000, price=Decimal("999999999"))

        response = self.order_via_api(quantity=1_000_000)

        self.assertEqual(response.status_code, 400)
        self.assertStock(2_000_000, "active")

    def test_paid_listing_is_sold(self):
        self.order_in("paid_escrow")
        self.assertStock(0, "sold")

    def test_listing_stays_reserved_while_another_order_is_unpaid(self):
        Listing.objects.update(quantity=2)
        first = self.pending_order()
        self.pending_order()

        self.pay(first)

        self.assertStock(0, "reserved")

    def test_archived_listing_is_not_put_back_on_sale(self):
        order = self.pending_order()
        Listing.objects.update(status="archived")

        OrderLifecycleService.cancel(order.id, self.buyer)

        self.assertStock(1, "archived")

    def test_editing_a_listing_does_not_overwrite_the_stock(self):
        Listing.objects.update(quantity=2)

        # Une commande passe entre la lecture de l'annonce et son enregistrement.
        with patch(
            "marketplace.views.ListingViewSet._attach_uploaded_images",
            side_effect=lambda listing: self.pending_order(),
        ):
            response = client_for(self.seller).patch(
                f"/api/listings/{self.listing.id}/", {"title": "Neuf"}
            )

        self.assertEqual(response.status_code, 200)
        self.assertStock(1, "active")
        self.assertEqual(self.listing.title, "Neuf")

    def test_seller_restocks_a_sold_out_listing_but_nobody_else(self):
        self.order_in("paid_escrow")
        url = f"/api/listings/{self.listing.id}/stock/"
        mine = f"/api/listings/?seller={self.seller.id}"

        for user, expected in ((self.other, 404), (self.seller, 200)):
            client = client_for(user)
            self.assertEqual(len(client.get(mine).json()["results"]), expected == 200)
            response = client.get(f"/api/listings/{self.listing.id}/")
            self.assertEqual(response.status_code, expected)
            response = client.post(url, {"change": 4})
            self.assertEqual(response.status_code, expected)
        self.assertStock(4, "active")

        # En vente : visible de tous, mais seul le vendeur change le stock.
        response = client_for(self.other).post(url, {"change": 1})
        self.assertEqual(response.status_code, 403)
        seller = client_for(self.seller)
        self.assertEqual(seller.post(url, {"change": -5}).status_code, 400)
        self.assertStock(4, "active")
        self.assertEqual(seller.post(url, {"change": -4}).status_code, 200)
        self.assertStock(0, "sold")

    def test_resending_the_whole_form_does_not_resell_an_ordered_unit(self):
        self.pending_order()

        response = client_for(self.seller).patch(
            f"/api/listings/{self.listing.id}/", {"title": "Neuf", "quantity": 1}
        )

        self.assertEqual((response.status_code, response.data["title"]), (200, "Neuf"))
        self.assertStock(0, "reserved")
        self.assertEqual(self.order_via_api(user=self.other).status_code, 400)

    def test_database_refuses_a_negative_stock(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Listing.objects.update(quantity=-1)


class OfferTests(LifecycleTestCase):
    def accepted_offer(self, **fields):
        offer = Offer(
            listing=self.listing,
            buyer=self.buyer,
            proposed_price=700,
            last_offered_by=self.buyer,
            **fields,
        )
        offer.mark_accepted()
        offer.save()
        return offer

    def test_accepting_through_the_api_starts_the_validity_period(self):
        offer = Offer.objects.create(
            listing=self.listing,
            buyer=self.buyer,
            proposed_price=700,
            last_offered_by=self.buyer,
        )
        response = client_for(self.seller).post(f"/api/offers/{offer.id}/accept/")

        self.assertEqual(response.status_code, 200)
        offer.refresh_from_db()
        self.assertEqual(offer.expires_at - offer.accepted_at, timedelta(hours=24))

    def test_expired_offer_falls_back_to_the_listed_price(self):
        self.accepted_offer()
        Offer.objects.update(expires_at=timezone.now() - timedelta(seconds=1))

        order = self.pending_order()

        self.assertEqual(order.item_price, Decimal("1000"))
        self.assertIsNone(order.offer)

    def test_offer_is_used_once_even_if_the_order_is_cancelled(self):
        offer = self.accepted_offer()
        first = self.pending_order()
        self.assertEqual((first.item_price, first.offer), (Decimal("700"), offer))
        OrderLifecycleService.cancel(first.id, self.buyer)

        second = self.pending_order()

        self.assertEqual(second.item_price, Decimal("1000"))
        self.assertIsNone(second.offer)

    def test_offer_only_applies_to_the_negotiated_quantity(self):
        Listing.objects.update(quantity=10)
        self.accepted_offer(quantity=2)

        self.assertEqual(self.pending_order(quantity=5).item_price, Decimal("5000"))
        self.assertEqual(self.pending_order(quantity=2).item_price, Decimal("1400"))

    def test_database_refuses_two_orders_on_one_offer(self):
        Listing.objects.update(quantity=2)
        self.accepted_offer()
        first, second = self.pending_order(), self.pending_order()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Order.objects.filter(pk=second.pk).update(offer=first.offer)


class PaymentDeadlineTests(LifecycleTestCase):
    def test_unpaid_order_expires_and_returns_its_units(self):
        order = self.pending_order()
        self.assertEqual(tasks.expire_unpaid_orders(), 0)
        self.assertStatus(order, "pending")

        self.overdue(order)
        self.assertEqual(tasks.expire_unpaid_orders(), 1)
        self.assertEqual(tasks.expire_unpaid_orders(), 0)
        OrderLifecycleService.expire(order.id)

        self.assertStatus(order, "cancelled")
        self.assertStock(1, "active")

    def old_collect(self, order, **fields):
        txn = self.open_collect(order, **fields)
        PaymentTransaction.objects.filter(pk=txn.pk).update(
            created_at=timezone.now() - timedelta(minutes=31)
        )
        return txn

    def test_payment_made_in_time_survives_a_lost_webhook(self):
        order = self.pending_order()
        self.old_collect(order, provider_reference="trx.1")
        self.overdue(order)

        tasks.expire_unpaid_orders()
        self.assertStatus(order, "pending")
        with patch(f"{CLIENT}.verify_payment") as verify:
            verify.return_value = ProviderResult(
                provider_reference="trx.1",
                status=STATUS_SUCCESSFUL,
                raw={},
                amount=order.total_amount,
                currency="XAF",
            )
            tasks.reconcile_pending_collects()
        tasks.expire_unpaid_orders()

        self.assertStatus(order, "paid_escrow")
        self.assertFalse(Payout.objects.exists())

    def test_expiry_does_not_wait_forever_for_a_payment(self):
        order = self.pending_order()
        self.old_collect(order, provider_reference="trx.1")
        self.overdue(order)
        with patch(f"{CLIENT}.verify_payment") as verify:
            verify.return_value = ProviderResult(
                provider_reference="trx.1", status=STATUS_PENDING, raw={}
            )
            for _ in range(settings.COLLECT_RECONCILIATION_MAX_ATTEMPTS):
                tasks.expire_unpaid_orders()
                self.assertStatus(order, "pending")
                tasks.reconcile_pending_collects()

        tasks.expire_unpaid_orders()
        self.assertStatus(order, "cancelled")

    def test_a_crashing_collect_neither_blocks_the_others_nor_lives_forever(self):
        Listing.objects.update(quantity=2)
        broken, healthy = self.pending_order(), self.pending_order()
        # Fournisseur inconnu de la fabrique, et créée avant l'autre.
        txn = self.old_collect(broken, provider_reference="old.1")
        PaymentTransaction.objects.filter(pk=txn.pk).update(provider="moneyfusion")
        self.old_collect(healthy, provider_reference="trx.1")
        self.overdue(broken)

        def verify(reference):
            return ProviderResult(
                provider_reference=reference,
                status=STATUS_SUCCESSFUL,
                raw={},
                amount=healthy.total_amount,
                currency="XAF",
            )

        with (
            patch(f"{CLIENT}.verify_payment", side_effect=verify),
            patch("escrow.tasks.get_payment_client", side_effect=self.client_or_crash),
            self.assertLogs("escrow.tasks", "ERROR"),
        ):
            for _ in range(settings.COLLECT_RECONCILIATION_MAX_ATTEMPTS):
                tasks.expire_unpaid_orders()
                self.assertStatus(broken, "pending")
                tasks.reconcile_pending_collects()

        self.assertStatus(healthy, "paid_escrow")
        tasks.expire_unpaid_orders()
        self.assertStatus(broken, "cancelled")

    @staticmethod
    def client_or_crash(name=None):
        if name == "moneyfusion":
            raise AttributeError("réponse inattendue")
        return get_payment_client(name)

    def test_expiry_only_waits_a_session_without_a_provider_reference(self):
        order = self.pending_order()
        txn = self.open_collect(order)
        self.overdue(order)
        tasks.expire_unpaid_orders()
        self.assertStatus(order, "pending")

        PaymentTransaction.objects.filter(pk=txn.pk).update(
            created_at=timezone.now() - timedelta(minutes=31)
        )
        tasks.expire_unpaid_orders()
        self.assertStatus(order, "cancelled")

    def test_no_new_payment_after_the_deadline(self):
        order = self.pending_order()
        self.overdue(order)
        order.refresh_from_db()

        with (
            patch(f"{CLIENT}.initialize_payment") as initialize,
            self.assertRaises(OrderNotPayable),
        ):
            CollectService.start(order, phone_number=BUYER_PHONE, channel="mtn")

        initialize.assert_not_called()
        self.assertFalse(order.transactions.exists())

    def test_order_cancelled_during_the_request_cannot_be_paid(self):
        order = self.pending_order()  # lue `pending`, annulée avant la réservation
        OrderLifecycleService.cancel(order.id, self.buyer)

        with (
            patch(f"{CLIENT}.initialize_payment") as initialize,
            self.assertRaises(OrderNotPayable),
        ):
            CollectService.start(order, phone_number=BUYER_PHONE, channel="mtn")

        initialize.assert_not_called()

    def test_late_payment_on_a_cancelled_order_is_refunded(self):
        order = self.pending_order()
        txn = self.open_collect(order)
        OrderLifecycleService.cancel(order.id, self.buyer)

        self.pay(order, txn)

        self.assertStatus(order, "cancelled")
        self.assertFalse(Delivery.objects.exists())
        self.assertStock(1, "active")
        payout = Payout.objects.get()
        self.assertEqual(
            (payout.kind, payout.amount, payout.refunded_collect, payout.settles_order),
            ("refund", order.total_amount, txn, False),
        )

        # Remboursé : la commande, jamais payée, reste annulée.
        self.transfer.return_value = ProviderResult(
            provider_reference="trf.1", status=STATUS_SUCCESSFUL, raw={}
        )
        payouts.execute_payout(payout.pk)
        payout.refresh_from_db()
        self.assertEqual(payout.status, "succeeded")
        self.assertStatus(order, "cancelled")

    def test_crediting_the_same_payment_twice_changes_nothing(self):
        order = self.pending_order()
        txn = self.pay(order)

        OrderLifecycleService.mark_paid(txn)

        self.assertStatus(order, "paid_escrow")
        self.assertFalse(Payout.objects.exists())
        self.assertEqual(Delivery.objects.count(), 1)

    def test_buyer_cancels_only_before_paying(self):
        order = self.pending_order()
        url = f"/api/orders/{order.id}/cancel/"

        self.assertEqual(client_for(self.other).post(url).status_code, 404)
        self.assertEqual(client_for(self.seller).post(url).status_code, 403)
        self.assertStatus(order, "pending")
        for _ in range(2):  # répété sans effet
            response = client_for(self.buyer).post(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["status"], "cancelled")
        self.assertStock(1, "active")

        paid = self.order_in("paid_escrow")
        response = client_for(self.buyer).post(f"/api/orders/{paid.id}/cancel/")
        self.assertEqual(response.status_code, 400)
        self.assertStatus(paid, "paid_escrow")


class RefundTests(LifecycleTestCase):
    def refund(self, order):
        return Payout.objects.get(idempotency_key=f"refund:{order.id}")

    def test_unshipped_order_is_fully_refunded_to_the_paying_number(self):
        # Un compte de paiement de l'acheteur ne doit pas détourner le remboursement.
        PayoutAccount.objects.create(
            user=self.buyer,
            operator="orange",
            msisdn="+237690000009",
            verified_at=timezone.now(),
            is_default=True,
        )
        order = self.order_in("paid_escrow")
        self.assertEqual(tasks.refund_unshipped_orders(), 0)
        self.overdue(order)

        self.assertEqual(tasks.refund_unshipped_orders(), 1)
        self.assertEqual(tasks.refund_unshipped_orders(), 0)

        self.assertStatus(order, "refund_pending")
        self.assertStock(1, "active")
        self.assertEqual(Delivery.objects.get().status, "cancelled")
        refund = self.refund(order)
        self.assertEqual(refund.amount, order.total_amount)

        payouts.execute_payout(refund.pk)
        sent = self.transfer.call_args.kwargs
        self.assertEqual(
            (sent["account_number"], sent["channel"], sent["amount"]),
            (BUYER_PHONE, "mtn", order.total_amount),
        )
        self.assertStatus(order, "refund_pending")

        with patch(f"{CLIENT}.verify_transfer") as verify:
            verify.return_value = ProviderResult(
                provider_reference="trf.1", status=STATUS_SUCCESSFUL, raw={}
            )
            payouts.refresh_payout(refund.pk)
        self.assertStatus(order, "refunded")
        self.assertEqual(
            PaymentTransaction.objects.filter(transaction_type="refund").count(), 1
        )

    def test_failed_refund_never_marks_the_order_refunded(self):
        order = self.order_in("paid_escrow")
        self.overdue(order)
        tasks.refund_unshipped_orders()
        self.transfer.return_value = ProviderResult(
            provider_reference="trf.1", status=STATUS_FAILED, raw={}
        )

        payouts.execute_payout(self.refund(order).pk)

        self.assertStatus(order, "refund_pending")

    def test_refund_without_a_known_number_waits_for_a_human(self):
        order = self.order_in("paid_escrow")
        order.transactions.update(phone_number="", channel="")
        self.overdue(order)
        tasks.refund_unshipped_orders()
        refund = self.refund(order)

        with self.assertLogs("escrow.services.payouts", "ERROR"):
            payouts.execute_payout(refund.pk)

        refund.refresh_from_db()
        self.assertEqual(refund.status, "failed")
        self.transfer.assert_not_called()

    def test_refund_number_is_sent_in_international_format(self):
        order = self.order_in("paid_escrow")
        order.transactions.update(phone_number="671 00 00 01")
        self.overdue(order)
        tasks.refund_unshipped_orders()

        payouts.execute_payout(self.refund(order).pk)

        self.assertEqual(self.transfer.call_args.kwargs["account_number"], BUYER_PHONE)

    def failed_refund(self):
        order = self.order_in("paid_escrow")
        self.overdue(order)
        tasks.refund_unshipped_orders()
        Payout.objects.update(status="failed")
        return order, self.refund(order)

    def post_manual_refund(self, refund, **data):
        return self.client.post(
            reverse("admin:escrow_payout_change", args=[refund.pk]),
            {"manual_reference": "MOMO-42", "manual_note": "Autre numéro", **data},
        )

    def test_refund_made_outside_the_app_can_be_recorded(self):
        order, refund = self.failed_refund()
        permissions = Permission.objects.filter(content_type__app_label="escrow")
        self.staff.user_permissions.set(permissions.filter(codename="view_payout"))
        self.client.force_login(self.staff)
        self.assertEqual(self.post_manual_refund(refund).status_code, 403)

        self.staff.user_permissions.add(permissions.get(codename="relaunch_payout"))
        response = self.post_manual_refund(refund, manual_note="")
        self.assertEqual(response.status_code, 200)
        self.assertStatus(order, "refund_pending")
        self.assertEqual(self.post_manual_refund(refund).status_code, 302)

        self.assertStatus(order, "refunded")
        refund.refresh_from_db()
        self.assertEqual(refund.status, "succeeded")
        txn = refund.transactions.get()
        self.assertEqual((txn.status, txn.amount), ("successful", refund.amount))
        self.assertEqual(txn.raw_response["recorded_by"], str(self.staff.pk))
        self.transfer.assert_not_called()

        self.post_manual_refund(refund, manual_reference="MOMO-43")
        self.assertEqual(refund.transactions.count(), 1)

    def test_only_a_failed_refund_can_be_recorded_by_hand(self):
        completed = self.order_in("completed")
        seller_payout = Payout.objects.get(order=completed, kind="seller")
        Payout.objects.filter(pk=seller_payout.pk).update(status="failed")
        Listing.objects.update(quantity=1, status="active")
        order = self.order_in("paid_escrow")
        self.overdue(order)
        tasks.refund_unshipped_orders()

        for payout in (seller_payout, self.refund(order)):
            with self.assertRaises(payouts.PayoutError):
                payouts.record_manual_refund(
                    payout.pk, self.staff, reference="X", note="n"
                )
        self.assertStatus(order, "refund_pending")

    def test_a_late_answer_blocks_the_manual_refund_and_the_relaunch(self):
        # Réponse arrivée après que le staff a déclaré l'envoi inexistant : sa référence
        # n'est que sur la tentative, pas sur le remboursement.
        order, refund = self.failed_refund()
        PaymentTransaction.objects.create(
            order=order,
            payout=refund,
            transaction_type="refund",
            amount=refund.amount,
            provider="notchpay",
            provider_reference="trf.LIVE",
            status="failed",
        )
        Payout.objects.update(uncertain=True)
        with patch(f"{CLIENT}.verify_transfer") as verify:
            verify.return_value = ProviderResult(
                provider_reference="trf.LIVE", status=STATUS_SUCCESSFUL, raw={}
            )
            with self.assertRaises(payouts.PayoutError):
                payouts.record_manual_refund(
                    refund.pk,
                    self.staff,
                    reference="X",
                    note="n",
                    confirmed_not_sent=True,
                )
            with self.assertRaises(payouts.PayoutError):
                payouts.relaunch_payout(refund.pk, self.staff, confirmed_not_sent=True)

        refund.refresh_from_db()
        self.assertEqual((refund.status, refund.uncertain), ("failed", True))
        self.assertStatus(order, "refund_pending")

    def test_uncertain_refund_needs_the_attestation(self):
        order, refund = self.failed_refund()
        Payout.objects.update(
            uncertain=True, provider="notchpay", provider_reference="trf.OLD"
        )
        self.staff.user_permissions.set(
            Permission.objects.filter(codename__in=["view_payout", "relaunch_payout"])
        )
        self.client.force_login(self.staff)
        data = {"provider_reference": "trf.OLD"}  # champ prérempli par l'admin
        with patch(f"{CLIENT}.verify_transfer") as verify:
            verify.return_value = ProviderResult(
                provider_reference="trf.OLD", status=STATUS_FAILED, raw={}
            )
            self.post_manual_refund(refund, **data)
            self.assertStatus(order, "refund_pending")
            self.post_manual_refund(refund, **data, manual_confirmed="on")
        self.assertStatus(order, "refunded")

    def test_transfer_declared_failed_then_paid_is_attached_not_sent_again(self):
        order, refund = self.failed_refund()
        Payout.objects.update(provider="notchpay", provider_reference="trf.9")
        paid = ProviderResult(
            provider_reference="trf.9",
            status=STATUS_SUCCESSFUL,
            raw={},
            amount=refund.amount,
            merchant_reference=refund.idempotency_key,
        )
        with patch(f"{CLIENT}.verify_transfer", return_value=paid):
            with self.assertRaises(payouts.PayoutError):
                payouts.record_manual_refund(
                    refund.pk, self.staff, reference="X", note="n"
                )
            with self.assertRaises(payouts.PayoutError):
                payouts.relaunch_payout(refund.pk, self.staff)
            refund.refresh_from_db()
            result = payouts.fetch_transfer_to_attach(refund, "trf.9")
            payouts.attach_transfer(refund.pk, "trf.9", result, self.staff)

        self.assertStatus(order, "refunded")
        self.transfer.assert_not_called()

    def test_manual_refund_is_refused_if_the_transfer_went_through(self):
        order, refund = self.failed_refund()
        Payout.objects.update(provider_reference="trf.9", provider="notchpay")

        with (
            patch(f"{CLIENT}.verify_transfer") as verify,
            self.assertRaises(payouts.PayoutError),
        ):
            verify.return_value = ProviderResult(
                provider_reference="trf.9", status=STATUS_SUCCESSFUL, raw={}
            )
            payouts.record_manual_refund(refund.pk, self.staff, reference="X", note="n")
        self.assertFalse(refund.transactions.exists())

    def test_activating_an_account_does_not_redirect_a_held_refund(self):
        order = self.order_in("paid_escrow")
        self.overdue(order)
        tasks.refund_unshipped_orders()
        Payout.objects.update(hold_reason="channel_unavailable")
        PayoutAccount.objects.create(
            user=self.buyer,
            operator="orange",
            msisdn="+237690000009",
            verified_at=timezone.now(),
            is_default=True,
        )

        self.assertEqual(payouts.release_held_payouts(self.buyer.id), 0)
        self.assertIsNone(self.refund(order).payout_account)

    def test_database_refuses_to_both_pay_the_seller_and_refund_the_buyer(self):
        order = self.order_in("completed")
        with self.assertRaises(IntegrityError), transaction.atomic():
            payouts.request_order_refund(order)

    def test_order_without_a_payment_is_not_refunded(self):
        order = self.order_in("paid_escrow")
        order.transactions.update(status="failed")
        self.overdue(order)

        with self.assertLogs("escrow.tasks", "ERROR"):
            self.assertEqual(tasks.refund_unshipped_orders(), 0)

        self.assertStatus(order, "paid_escrow")
        self.assertFalse(Payout.objects.exists())


class ReceptionTests(LifecycleTestCase):
    def test_seller_is_paid_once_the_delay_is_over(self):
        order = self.order_in("delivered")
        self.assertEqual(tasks.auto_release_delivered_orders(), 0)
        self.assertStatus(order, "delivered")
        self.overdue(order)

        self.assertEqual(tasks.auto_release_delivered_orders(), 1)
        self.assertEqual(tasks.auto_release_delivered_orders(), 0)

        self.assertStatus(order, "completed")
        self.assertEqual(Payout.objects.filter(kind="seller").count(), 1)

    def test_dispute_blocks_the_automatic_release_and_the_confirmation(self):
        order = self.order_in("disputed")
        self.overdue(order)

        tasks.auto_release_delivered_orders()
        OrderLifecycleService.auto_release(order.id)
        response = client_for(self.buyer).post(
            f"/api/orders/{order.id}/confirm_reception/"
        )

        self.assertEqual(response.status_code, 400)
        self.assertStatus(order, "disputed")
        self.assertFalse(Payout.objects.filter(kind="seller").exists())


class DisputeTests(LifecycleTestCase):
    def dispute(self, order, user=None, **data):
        return client_for(user or self.buyer).post(
            f"/api/orders/{order.id}/dispute/",
            {"reason": "damaged", "description": "Écran cassé", **data},
            format="multipart",
        )

    def test_buyer_opens_a_dispute_with_photos(self):
        order = self.order_in("delivered")

        response = self.dispute(order, images=[png(), png("../../piege.png")])

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(len(response.data["images"]), 2)
        self.assertStatus(order, "disputed")
        for item in Dispute.objects.get().images.all():
            self.assertRegex(
                item.image.name, r"^disputes/\d{4}/\d\d/[0-9a-f]{32}\.png$"
            )
        # Le vendeur lit le motif et les photos ; un tiers ne voit pas la commande.
        url = f"/api/orders/{order.id}/"
        seen = client_for(self.seller).get(url)
        self.assertEqual(seen.data["dispute"]["description"], "Écran cassé")
        self.assertEqual(len(seen.data["dispute"]["images"]), 2)
        self.assertEqual(client_for(self.other).get(url).status_code, 404)

    def test_only_the_buyer_can_open_a_dispute(self):
        order = self.order_in("delivered")
        self.assertEqual(self.dispute(order, user=self.seller).status_code, 403)
        self.assertEqual(self.dispute(order, user=self.other).status_code, 404)
        self.assertStatus(order, "delivered")
        self.assertFalse(Dispute.objects.exists())

    def test_no_dispute_before_delivery_nor_after_the_deadline(self):
        shipped = self.order_in("shipped")
        self.assertEqual(self.dispute(shipped).status_code, 400)

        Listing.objects.update(quantity=1, status="active")
        delivered = self.order_in("delivered")
        self.overdue(delivered)
        response = self.dispute(delivered, images=[png()])

        self.assertEqual(response.status_code, 400)
        self.assertStatus(delivered, "delivered")
        # Les photos envoyées pour rien ne restent pas sur le stockage.
        stored = [
            p for p in Path(settings.PRIVATE_MEDIA_ROOT).rglob("*") if p.is_file()
        ]
        self.assertEqual(stored, [])

    def test_invalid_photos_are_refused(self):
        order = self.order_in("delivered")
        fake = SimpleUploadedFile("photo.png", b"<html>", content_type="image/png")

        self.assertEqual(self.dispute(order, images=[fake]).status_code, 400)
        too_many = [png() for _ in range(6)]
        self.assertEqual(self.dispute(order, images=too_many).status_code, 400)
        self.assertStatus(order, "delivered")

    def test_opening_twice_keeps_the_first_dispute(self):
        order = self.order_in("delivered")
        first = self.dispute(order).data["id"]
        self.assertEqual(self.dispute(order, reason="other").data["id"], first)
        self.assertEqual(Dispute.objects.get().reason, "damaged")

    def resolve(self, order, decision, actor=None):
        return OrderLifecycleService.resolve_dispute(
            order.id, actor or self.staff, decision=decision, note="Vu"
        )

    def test_refund_keeps_the_delivery_fee_paid_to_the_courier(self):
        order = self.order_in("disputed")

        for _ in range(2):
            self.resolve(order, "refund")

        self.assertStatus(order, "refund_pending")
        refund = Payout.objects.get(kind="refund")
        self.assertEqual(refund.amount, order.total_amount - order.shipping_fee)
        self.assertFalse(Payout.objects.filter(kind="seller").exists())
        self.assertEqual(Payout.objects.filter(kind="courier").count(), 1)
        # L'article est chez l'acheteur : il ne revient pas en vente.
        self.assertStock(0, "sold")

    def test_release_pays_the_seller(self):
        order = self.order_in("disputed")

        dispute = self.resolve(order, "release")

        self.assertStatus(order, "completed")
        self.assertEqual(dispute.resolved_by, self.staff)
        self.assertEqual(Payout.objects.filter(kind="seller").count(), 1)
        self.assertFalse(Payout.objects.filter(kind="refund").exists())

    def test_a_decision_is_final_and_impartial(self):
        order = self.order_in("disputed")
        for party in (self.buyer, self.seller):
            with self.assertRaises(OrderLifecycleError):
                self.resolve(order, "release", actor=party)
        with self.assertRaises(OrderLifecycleError):
            self.resolve(order, "partage")
        self.assertStatus(order, "disputed")

        self.resolve(order, "release")
        with self.assertRaises(OrderLifecycleError):
            self.resolve(order, "refund")
        self.assertStatus(order, "completed")

    def test_refund_is_refused_when_the_seller_was_already_paid(self):
        # Historique : litige posé à la main sur une commande déjà reversée.
        order = self.order_in("disputed")
        payouts.request_seller_payout(order)
        self.staff.user_permissions.set(
            Permission.objects.filter(codename__in=["view_dispute", "arbitrate_order"])
        )

        response = self.admin_post(order)

        # Refus expliqué, sans message de succès ni trace d'une modification.
        shown = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(shown, ["Un reversement au vendeur existe déjà"])
        self.assertFalse(LogEntry.objects.exists())
        self.assertStatus(order, "disputed")

    def admin_post(self, order, **data):
        dispute = Dispute.objects.get(order=order)
        self.client.force_login(self.staff)
        return self.client.post(
            reverse("admin:escrow_dispute_change", args=[dispute.pk]),
            {"decision": "refund", "resolution_note": "Photos probantes", **data},
        )

    def test_admin_decision_requires_the_permission(self):
        order = self.order_in("disputed")
        permissions = Permission.objects.filter(content_type__app_label="escrow")
        self.staff.user_permissions.set(permissions.filter(codename="view_dispute"))

        self.assertEqual(self.admin_post(order).status_code, 403)
        self.assertStatus(order, "disputed")

        self.staff.user_permissions.add(permissions.get(codename="arbitrate_order"))
        self.assertEqual(self.admin_post(order, resolution_note="").status_code, 200)
        self.assertStatus(order, "disputed")
        self.assertEqual(self.admin_post(order).status_code, 302)
        self.assertStatus(order, "refund_pending")
        self.assertEqual(self.admin_post(order, decision="release").status_code, 403)


class DeliveryFailureTests(LifecycleTestCase):
    def update(self, courier, status):
        return client_for(courier).post(
            f"/api/deliveries/{Delivery.objects.get().id}/update-status/",
            {"status": status, "notes": "Absent"},
        )

    def claim(self, courier):
        return client_for(courier).post(
            f"/api/deliveries/{Delivery.objects.get().id}/claim/"
        )

    def test_first_failure_goes_to_another_courier(self):
        order = self.order_in("shipped")
        code = Delivery.objects.get().confirmation_code

        with patch.object(Delivery, "new_confirmation_code", return_value="new"):
            self.assertEqual(self.update(self.courier, "failed").status_code, 200)

        delivery = Delivery.objects.get()
        self.assertEqual(
            (delivery.status, delivery.courier, delivery.previous_courier),
            ("pending_assignment", None, self.courier),
        )
        self.assertEqual(delivery.notes, "Absent")
        self.assertNotEqual(delivery.confirmation_code, code)
        self.assertStatus(order, "shipped")
        self.assertFalse(Payout.objects.exists())
        # Pas le même coursier, qui n'a d'ailleurs plus la main sur la course.
        self.assertEqual(self.claim(self.courier).status_code, 409)
        self.assertEqual(self.update(self.courier, "failed").status_code, 404)
        self.assertEqual(self.claim(self.courier2).status_code, 200)
        self.assertEqual(self.update(self.courier2, "picked_up").status_code, 200)
        self.assertStatus(order, "shipped")

    def test_second_failure_refunds_the_buyer_in_full(self):
        order = self.order_in("shipped")
        self.update(self.courier, "failed")
        self.claim(self.courier2)

        with self.assertLogs("escrow.services.order_lifecycle", "ERROR"):
            # Récupérée une seconde fois, puis perdue.
            self.update(self.courier2, "picked_up")
            self.update(self.courier2, "failed")

        self.assertEqual(Delivery.objects.get().status, "failed")
        self.assertStatus(order, "refund_pending")
        self.assertEqual(Payout.objects.get().amount, order.total_amount)
        # L'article est encore chez un coursier.
        self.assertStock(0, "sold")

    def test_failures_before_pickup_put_the_article_back_on_sale(self):
        order = self.order_in("paid_escrow")
        for courier in (self.courier, self.courier2):
            self.assertEqual(self.claim(courier).status_code, 200)
            self.assertEqual(self.update(courier, "failed").status_code, 200)

        self.assertStatus(order, "refund_pending")
        self.assertStock(1, "active")

    def test_reopened_delivery_nobody_takes_ends_in_a_refund(self):
        order = self.order_in("shipped")
        self.update(self.courier, "failed")
        self.overdue(order)

        self.assertEqual(tasks.check_overdue_deliveries(), 1)

        self.assertStatus(order, "refund_pending")
        self.assertEqual(Delivery.objects.get().status, "cancelled")

    def test_silent_courier_alerts_the_staff_without_moving_money(self):
        order = self.order_in("shipped")
        self.overdue(order)

        with self.assertLogs("escrow.services.order_lifecycle", "ERROR"):
            tasks.check_overdue_deliveries()
        with self.assertNoLogs("escrow.services.order_lifecycle", "ERROR"):
            tasks.check_overdue_deliveries()  # une alerte par jour

        self.assertStatus(order, "shipped")
        self.assertFalse(Payout.objects.exists())

    def test_staff_declares_a_failure_with_the_permission_only(self):
        self.order_in("shipped")
        delivery = Delivery.objects.get()
        permissions = Permission.objects.filter(
            codename__in=["view_delivery", "change_delivery"]
        )
        self.staff.user_permissions.set(permissions)
        self.client.force_login(self.staff)
        data = {"action": "declare_failed", "_selected_action": [str(delivery.pk)]}
        url = reverse("admin:logistics_delivery_changelist")

        self.client.post(url, data)
        delivery.refresh_from_db()
        self.assertEqual(delivery.failed_attempts, 0)

        self.staff.user_permissions.add(
            Permission.objects.get(codename="arbitrate_order")
        )
        self.client.post(url, data)
        delivery.refresh_from_db()
        self.assertEqual(delivery.failed_attempts, 1)

    def test_pickup_is_refused_once_the_order_is_refunded_or_completed(self):
        for status in ("refund_pending", "completed", "cancelled"):
            with self.subTest(status=status):
                order = Order.objects.create(
                    buyer=self.buyer,
                    listing=self.listing,
                    item_price=1000,
                    service_fee=30,
                    total_amount=1030,
                    status=status,
                )
                delivery = Delivery.objects.create(
                    order=order, courier=self.courier, status="assigned"
                )
                response = client_for(self.courier).post(
                    f"/api/deliveries/{delivery.id}/update-status/",
                    {"status": "picked_up"},
                )
                self.assertEqual(response.status_code, 409)
                self.assertStatus(order, status)
                delivery.refresh_from_db()
                self.assertEqual(delivery.status, "assigned")

    def test_a_finished_delivery_cannot_be_assigned_again(self):
        self.order_in("delivered")
        delivery = Delivery.objects.get()

        response = client_for(self.staff).post(
            f"/api/deliveries/{delivery.id}/assign/", {"courier": self.courier2.id}
        )

        self.assertEqual(response.status_code, 409)
        delivery.refresh_from_db()
        self.assertEqual(
            (delivery.status, delivery.courier), ("delivered", self.courier)
        )


class TransitionTableTests(LifecycleTestCase):
    def test_every_transition_refuses_the_wrong_statuses(self):
        service = OrderLifecycleService
        calls = {
            "cancel": ({"pending", "cancelled"}, lambda o: service.cancel(o.id, None)),
            "mark_shipped": (
                {"paid_escrow", "shipped"},
                lambda o: service.mark_shipped(o.id, None),
            ),
            "mark_delivered": (
                {"shipped", "delivered"},
                lambda o: service.mark_delivered(o.id, None),
            ),
            "complete_and_release": (
                {"delivered", "completed"},
                lambda o: service.complete_and_release(o.id, None),
            ),
            "open_dispute": (
                {"delivered", "disputed"},
                lambda o: service.open_dispute(
                    o.id, None, reason="other", description="d"
                ),
            ),
            "mark_refunded": (
                {"refund_pending", "refunded"},
                lambda o: service.mark_refunded(o.id),
            ),
            "resolve_dispute": (
                {"disputed"},
                lambda o: service.resolve_dispute(
                    o.id, self.staff, decision="release", note=""
                ),
            ),
        }
        for name, (accepted, call) in calls.items():
            for status in set(Order.Status.values) - accepted:
                with self.subTest(method=name, status=status):
                    order = Order.objects.create(
                        buyer=self.buyer,
                        listing=self.listing,
                        item_price=1000,
                        service_fee=30,
                        total_amount=1030,
                        status=status,
                    )
                    with self.assertRaises(OrderLifecycleError):
                        call(order)
                    self.assertStatus(order, status)
        self.assertFalse(Payout.objects.exists())

    def test_deadline_methods_ignore_orders_that_are_not_due(self):
        service = OrderLifecycleService
        for status, method in (
            ("pending", service.expire),
            ("paid_escrow", service.refund_unshipped),
            ("delivered", service.auto_release),
        ):
            Listing.objects.update(quantity=1, status="active")
            order = self.order_in(status)
            method(order.id)
            self.assertStatus(order, status)

    def test_every_status_is_reachable_and_ends(self):
        reachable = {Order.Status.PENDING}.union(*ALLOWED_TRANSITIONS.values())
        self.assertEqual(reachable, set(Order.Status))
        self.assertEqual(
            set(Order.Status) - set(ALLOWED_TRANSITIONS),
            {Order.Status.COMPLETED, Order.Status.CANCELLED, Order.Status.REFUNDED},
        )

    def test_order_status_is_only_written_by_the_service(self):
        root = Path(settings.BASE_DIR)
        writes = re.compile(
            r"\border\.status\s*=[^=]|Order\.objects.*update\(.*status="
        )
        offenders = [
            str(path.relative_to(root))
            for app in ("escrow", "logistics", "marketplace", "notifications")
            for path in (root / app).rglob("*.py")
            if "migrations" not in path.parts
            and not path.name.startswith("test")
            and path.name != "order_lifecycle.py"
            and writes.search(path.read_text())
        ]
        self.assertEqual(offenders, [])


class HistoryMigrationTests(LifecycleTestCase):
    def test_existing_orders_are_brought_into_line_without_moving_money(self):
        def order(status):
            return Order.objects.create(
                buyer=self.buyer,
                listing=self.listing,
                item_price=1000,
                service_fee=30,
                total_amount=1030,
                status=status,
            )

        extra, paid = order("pending"), order("paid_escrow")
        received, disputed = order("received"), order("disputed")
        migration = importlib.import_module(
            "escrow.migrations.0016_order_lifecycle_from_history"
        )

        migration.forwards(django_apps, None)

        self.assertStatus(received, "delivered")
        # Aucun exemplaire ne lui correspond : elle ne doit plus pouvoir être payée.
        self.assertStatus(extra, "cancelled")
        for item in (paid, received):
            item.refresh_from_db()
            self.assertGreater(item.deadline_at, timezone.now())
        self.assertEqual(disputed.dispute.decision, "")
        self.assertStock(0, "sold")
        # Une seule commande retient l'unique exemplaire.
        self.assertEqual(Order.objects.get(holds_stock=True), disputed)
        self.assertFalse(Payout.objects.exists())


@override_settings(PAYMENT_PROVIDER="notchpay")
class ConcurrencyTests(Fixtures, TransactionTestCase):
    def setUp(self):
        self.make_fixtures()
        for target in (
            "escrow.tasks.execute_payout.delay",
            "logistics.tasks.notify_nearby_couriers_task.delay",
            "notifications.tasks.send_push_notification_task.delay",
        ):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)

    def race(self, *functions):
        barrier = threading.Barrier(len(functions), timeout=10)
        results = [None] * len(functions)

        def run(index, function):
            try:
                barrier.wait()
                results[index] = function()
            except Exception as exc:
                results[index] = exc
            finally:
                connection.close()

        threads = [
            threading.Thread(target=run, args=item) for item in enumerate(functions)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        # Le perdant d'une course reçoit un refus métier, jamais un interblocage.
        for result in results:
            if isinstance(result, Exception):
                self.assertIsInstance(result, OrderLifecycleError)
        return results

    def test_payment_races_the_expiry_and_the_cancellation(self):
        for rival in (
            lambda order: OrderLifecycleService.expire(order.id),
            lambda order: OrderLifecycleService.cancel(order.id, self.buyer),
        ):
            Listing.objects.update(quantity=1, status="active")
            order = self.pending_order()
            txn = self.open_collect(order)
            # Session trop ancienne : l'expiration n'attend plus ce paiement.
            PaymentTransaction.objects.filter(pk=txn.pk).update(
                created_at=timezone.now() - timedelta(minutes=31)
            )
            self.overdue(order)

            self.race(
                lambda order=order, txn=txn: self.pay(order, txn),
                lambda order=order, rival=rival: rival(order),
            )

            order.refresh_from_db()
            refunded = Payout.objects.filter(order=order, kind="refund").exists()
            self.assertIn(
                (order.status, refunded), [("paid_escrow", False), ("cancelled", True)]
            )

    def test_two_buyers_race_for_the_last_unit(self):
        responses = self.race(
            lambda: self.order_via_api(user=self.buyer).status_code,
            lambda: self.order_via_api(user=self.other).status_code,
        )
        self.assertEqual(sorted(responses), [201, 400])
        self.assertStock(0, "reserved")

    def test_dispute_races_the_automatic_release(self):
        order = self.order_in("delivered")
        # À l'échéance même : le litige la voit à venir, la libération la voit atteinte.
        now = timezone.now()
        Order.objects.filter(pk=order.pk).update(
            deadline_at=now + timedelta(milliseconds=60)
        )

        def release():
            while timezone.now() < now + timedelta(milliseconds=60):
                pass
            return OrderLifecycleService.auto_release(order.id)

        self.race(
            lambda: OrderLifecycleService.open_dispute(
                order.id, self.buyer, reason="other", description="d"
            ),
            release,
        )

        order.refresh_from_db()
        released = Payout.objects.filter(kind="seller").exists()
        disputed = Dispute.objects.exists()
        self.assertNotEqual(released, disputed)
        self.assertEqual(order.status, "completed" if released else "disputed")

    def test_pickup_races_the_refund(self):
        order = self.order_in("paid_escrow")
        Delivery.objects.update(courier=self.courier, status="assigned")
        delivery = Delivery.objects.get()
        self.overdue(order)

        self.race(
            lambda: OrderLifecycleService.refund_unshipped(order.id),
            lambda: client_for(self.courier).post(
                f"/api/deliveries/{delivery.id}/update-status/",
                {"status": "picked_up"},
            ),
        )

        order.refresh_from_db()
        delivery.refresh_from_db()
        self.assertIn(
            (order.status, delivery.status),
            [("shipped", "picked_up"), ("refund_pending", "cancelled")],
        )
        self.assertEqual(Payout.objects.exists(), order.status == "refund_pending")

    def test_two_resolutions_settle_the_order_once(self):
        order = self.order_in("disputed")

        self.race(
            *(
                lambda decision=decision: OrderLifecycleService.resolve_dispute(
                    order.id, self.staff, decision=decision, note="n"
                )
                for decision in ("release", "refund")
            )
        )

        self.assertEqual(Payout.objects.filter(settles_order=True).count(), 1)
