"""
KPay désactivé (décembre 2026, tarifs trop élevés) : code conservé, réactivable par
`KPAY_ENABLED=true`. Un fournisseur désactivé n'ouvre plus aucune opération, son webhook
répond 404, mais les transactions déjà ouvertes chez lui convergent encore.
"""

import hashlib
import hmac
import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import override_settings
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework.test import APITestCase

from escrow.models import Order
from escrow.models import PaymentTransaction
from escrow.services.providers import get_payment_client
from escrow.services.providers import KPayClient
from escrow.services.providers import PaymentProviderError
from escrow.services.providers import ProviderResult
from escrow.services.providers import STATUS_SUCCESSFUL
from escrow.tasks import reconcile_pending_collects
from logistics.models import Delivery
from marketplace.models import Category
from marketplace.models import Listing
from users.models import User


class _Fixtures:
    def _fixtures(self, slug):
        self.buyer = User.objects.create_user(
            phone_number="+237611400000", first_name="Acheteur", last_name="Test"
        )
        self.seller = User.objects.create_user(
            phone_number="+237622400000", first_name="Vendeur", last_name="Test"
        )
        self.listing = Listing.objects.create(
            seller=self.seller,
            title="Objet",
            description="desc",
            price=1000,
            category=Category.objects.create(name="Test", slug=slug),
        )

    def _create_order(self, **kwargs):
        defaults = dict(
            buyer=self.buyer,
            listing=self.listing,
            item_price=Decimal("1000"),
            service_fee=Decimal("30"),
            shipping_fee=Decimal("500"),
            total_amount=Decimal("1530"),
        )
        defaults.update(kwargs)
        return Order.objects.create(**defaults)


class KPayDisabledTests(_Fixtures, APITestCase):
    def setUp(self):
        self._fixtures("kpay-off")

    @override_settings(PAYMENT_PROVIDER="kpay", KPAY_ENABLED=False)
    def test_disabled_provider_cannot_open_new_operations(self):
        with self.assertRaises(PaymentProviderError):
            get_payment_client()

    @override_settings(PAYMENT_PROVIDER="notchpay", KPAY_ENABLED=False)
    def test_disabled_provider_still_reachable_for_existing_transactions(self):
        self.assertIsInstance(get_payment_client("kpay"), KPayClient)

    @override_settings(PAYMENT_PROVIDER="kpay", KPAY_ENABLED=True)
    def test_enabled_kpay_can_be_the_active_provider(self):
        self.assertIsInstance(get_payment_client(), KPayClient)

    @override_settings(
        PAYMENT_PROVIDER="notchpay", KPAY_ENABLED=False, KPAY_WEBHOOK_SECRET="s"
    )
    @patch("escrow.services.providers.kpay.KPayClient.verify_payment")
    def test_kpay_webhook_answers_404_when_disabled(self, mock_verify):
        body = json.dumps(
            {"event": "payment.completed", "externalId": "x", "paymentId": "y"}
        )
        response = APIClient().post(
            "/api/kpay-webhook/",
            data=body,
            content_type="application/json",
            HTTP_X_KPAY_SIGNATURE=hmac.new(
                b"s", body.encode(), hashlib.sha256
            ).hexdigest(),
        )

        self.assertEqual(response.status_code, 404)
        mock_verify.assert_not_called()

    @override_settings(PAYMENT_PROVIDER="notchpay", KPAY_ENABLED=False)
    @patch("escrow.services.providers.kpay.KPayClient.verify_payment")
    def test_open_kpay_collect_still_reconciled_when_disabled(self, mock_verify):
        order = self._create_order()
        txn = PaymentTransaction.objects.create(
            order=order,
            transaction_type="collect",
            external_ref="ref-kpay-open",
            provider="kpay",
            provider_reference="pay_open",
            amount=order.total_amount,
            channel="mtn",
            phone_number="+237611400000",
            status="pending",
        )
        PaymentTransaction.objects.filter(pk=txn.pk).update(
            created_at=timezone.now() - timedelta(minutes=60)
        )
        mock_verify.return_value = ProviderResult(
            provider_reference="pay_open",
            status=STATUS_SUCCESSFUL,
            amount=Decimal("1530"),
            currency="XAF",
        )

        reconcile_pending_collects()

        mock_verify.assert_called_once_with("pay_open")
        order.refresh_from_db()
        self.assertEqual(order.status, "paid_escrow")

    @override_settings(PAYMENT_PROVIDER="kpay", KPAY_ENABLED=False)
    @patch("escrow.services.providers.kpay.KPayClient.initialize_payment")
    def test_initiate_payment_refused_and_slot_released_when_active_provider_disabled(
        self, mock_init
    ):
        order = self._create_order()
        client = APIClient()
        client.force_authenticate(user=self.buyer)

        response = client.post(
            f"/api/orders/{order.id}/initiate_payment/",
            {"phone_number": "+237611400000", "channel": "mtn"},
        )

        self.assertEqual(response.status_code, 502)
        mock_init.assert_not_called()
        self.assertFalse(
            PaymentTransaction.objects.filter(order=order, status="pending").exists()
        )


class PayoutWithoutActiveProviderTests(_Fixtures, TestCase):
    def setUp(self):
        self._fixtures("kpay-off-payout")

    @override_settings(PAYMENT_PROVIDER="kpay", KPAY_ENABLED=False)
    def test_release_records_a_retryable_failure_when_provider_disabled(self):
        from escrow.services.payouts import release_escrow_funds

        order = self._create_order(status="completed")

        release_escrow_funds(order, idempotency_key=f"release:{order.id}")

        failed = PaymentTransaction.objects.get(
            order=order, transaction_type="withdraw"
        )
        self.assertEqual(failed.status, "failed")
        # Sans clé d'idempotence ni référence : la réconciliation la reprendra.
        self.assertIsNone(failed.idempotency_key)
        self.assertIsNone(failed.external_ref)

    @override_settings(PAYMENT_PROVIDER="kpay", KPAY_ENABLED=False)
    def test_courier_payout_records_a_retryable_failure_when_provider_disabled(self):
        from escrow.services.payouts import pay_courier_for_delivery

        courier = User.objects.create_user(
            phone_number="+237677400009",
            first_name="Coursier",
            last_name="T",
            is_courier=True,
        )
        order = self._create_order(status="delivered")
        delivery = Delivery.objects.create(order=order, courier=courier)

        pay_courier_for_delivery(delivery)

        failed = PaymentTransaction.objects.get(
            order=order, transaction_type="courier_payout"
        )
        self.assertEqual(failed.status, "failed")
        self.assertIsNone(failed.idempotency_key)
        self.assertIsNone(failed.external_ref)


class DisabledProviderCheckTests(TestCase):
    @override_settings(DEBUG=True, PAYMENT_PROVIDER="kpay", KPAY_ENABLED=False)
    def test_disabled_active_provider_is_rejected(self):
        from escrow.checks import check_payment_configuration

        ids = [error.id for error in check_payment_configuration()]

        self.assertEqual(ids, ["escrow.E001"])
