"""
SPEC-03 lot 1 — encaissement et webhooks (R-23, R-24, R-26, R-27, R-28), plus les suites
de la revue escrow-reviewer. La mise à l'arrêt de KPay est testée dans test_kpay_disabled.py.

Chaque test échoue sur le code d'avant le correctif. Les symboles introduits par SPEC-03
(`to_xaf_units`, `is_provider_enabled`, `check_payment_configuration`, la tâche de
dispatch) sont importés dans les tests qui les utilisent, pour que les autres puissent être
rejoués sur l'ancien code.
"""

import hashlib
import hmac
import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import AsyncMock
from unittest.mock import Mock
from unittest.mock import patch

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import SystemCheckError
from django.test import override_settings
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework.test import APITestCase

from escrow.models import Order
from escrow.models import PaymentTransaction
from escrow.services.providers import KPayClient
from escrow.services.providers import NotchPayClient
from escrow.services.providers import NotchPayError
from escrow.services.providers import PaymentProviderError
from escrow.services.providers import ProviderResult
from escrow.services.providers import STATUS_PENDING
from escrow.services.providers import STATUS_SUCCESSFUL
from escrow.tasks import reconcile_pending_collects
from logistics.models import Delivery
from marketplace.models import Category
from marketplace.models import Listing
from marketplace.models import Offer
from users.models import User

NOTCH_SECRET = "whsec_spec03"
VERIFY = "escrow.services.providers.notchpay.NotchPayClient.verify_payment"
INIT = "escrow.services.providers.notchpay.NotchPayClient.initialize_payment"


def _notch_body(merchant_reference, provider_reference):
    return json.dumps(
        {
            "event": "payment.complete",
            "data": {
                "merchant_reference": merchant_reference,
                "reference": provider_reference,
            },
        }
    )


def _notch_sig(body, secret=NOTCH_SECRET):
    return hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()


def _verified(amount, currency="XAF", status=STATUS_SUCCESSFUL, ref="notch-ref"):
    return ProviderResult(
        provider_reference=ref,
        status=status,
        raw={"transaction": {"status": "complete"}},
        amount=None if amount is None else Decimal(str(amount)),
        currency=currency,
    )


class _OrderFixtures:
    def _base_fixtures(self, slug):
        self.buyer = User.objects.create_user(
            phone_number="+237611300000", first_name="Acheteur", last_name="Test"
        )
        self.seller = User.objects.create_user(
            phone_number="+237622300000",
            first_name="Vendeur",
            last_name="Test",
            latitude=Decimal("4.051056"),
            longitude=Decimal("9.767869"),
        )
        self.cat = Category.objects.create(name="Test", slug=slug)
        self.listing = Listing.objects.create(
            seller=self.seller,
            title="Objet",
            description="desc",
            price=1000,
            category=self.cat,
        )

    def _create_order(self, **kwargs):
        defaults = dict(
            buyer=self.buyer,
            listing=self.listing,
            item_price=Decimal("1000"),
            service_fee=Decimal("30"),
            shipping_fee=Decimal("500"),
            total_amount=Decimal("1530"),
            destination_latitude=Decimal("4.06"),
            destination_longitude=Decimal("9.78"),
        )
        defaults.update(kwargs)
        return Order.objects.create(**defaults)

    def _pending_collect(self, order, ref="ref-spec03", provider_ref="notch-ref"):
        return PaymentTransaction.objects.create(
            order=order,
            transaction_type="collect",
            external_ref=ref,
            provider="notchpay",
            provider_reference=provider_ref,
            amount=order.total_amount,
            channel="mtn",
            phone_number="+237611300000",
            status="pending",
        )

    def _age(self, txn, minutes):
        PaymentTransaction.objects.filter(pk=txn.pk).update(
            created_at=timezone.now() - timedelta(minutes=minutes)
        )


# --------------------------------------------------------------------------------------
# R-23 — fournisseur injoignable pendant la revérification d'une collecte périmée
# --------------------------------------------------------------------------------------


@override_settings(PAYMENT_PROVIDER="notchpay")
class StalePendingProviderDownTests(_OrderFixtures, APITestCase):
    def setUp(self):
        self._base_fixtures("spec03-stale")
        self.client = APIClient()
        self.client.force_authenticate(user=self.buyer)

    @patch(INIT)
    @patch(VERIFY, side_effect=NotchPayError("timeout"))
    def test_unreachable_provider_keeps_stale_collect_pending(self, _verify, mock_init):
        order = self._create_order()
        txn = self._pending_collect(order)
        self._age(txn, minutes=settings.COLLECT_RECONCILIATION_MINUTES + 1)

        response = self.client.post(
            f"/api/orders/{order.id}/initiate_payment/",
            {"phone_number": "+237611300000", "channel": "mtn"},
        )

        txn.refresh_from_db()
        self.assertEqual(txn.status, "pending")
        self.assertEqual(response.status_code, 409)
        # Aucune seconde session ouverte : l'acheteur ne peut pas payer deux fois.
        mock_init.assert_not_called()
        self.assertEqual(PaymentTransaction.objects.filter(order=order).count(), 1)

    @patch(VERIFY)
    @patch(INIT, side_effect=NotchPayError("timeout"))
    def test_late_webhook_still_credits_after_provider_outage(self, _init, mock_verify):
        # Scénario complet de R-23 : la revérification échoue (fournisseur injoignable),
        # puis le webhook du paiement réellement réussi arrive. Il doit créditer la
        # commande ; avant le correctif, la ligne était déjà `failed` et le webhook ignoré.
        order = self._create_order()
        txn = self._pending_collect(order, ref="ref-late", provider_ref="notch-late")
        self._age(txn, minutes=settings.COLLECT_RECONCILIATION_MINUTES + 1)

        mock_verify.side_effect = NotchPayError("timeout")
        self.client.post(
            f"/api/orders/{order.id}/initiate_payment/",
            {"phone_number": "+237611300000", "channel": "mtn"},
        )

        mock_verify.side_effect = None
        mock_verify.return_value = _verified(1530, ref="notch-late")
        body = _notch_body("ref-late", "notch-late")
        with override_settings(NOTCHPAY_WEBHOOK_HASH=NOTCH_SECRET):
            response = APIClient().post(
                "/api/mobile-money-webhook/",
                data=body,
                content_type="application/json",
                HTTP_X_NOTCH_SIGNATURE=_notch_sig(body),
            )

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "paid_escrow")

    @patch(INIT)
    def test_stale_collect_without_provider_reference_is_released(self, mock_init):
        # Cas inchangé : aucune référence fournisseur = l'initialisation n'a jamais abouti,
        # le slot est libéré et une nouvelle session est ouverte.
        mock_init.return_value = ProviderResult(
            provider_reference="notch-new", status=STATUS_PENDING
        )
        order = self._create_order()
        txn = self._pending_collect(order, provider_ref="")
        self._age(txn, minutes=settings.COLLECT_RECONCILIATION_MINUTES + 1)

        response = self.client.post(
            f"/api/orders/{order.id}/initiate_payment/",
            {"phone_number": "+237611300000", "channel": "mtn"},
        )

        self.assertEqual(response.status_code, 202)
        txn.refresh_from_db()
        self.assertEqual(txn.status, "failed")
        mock_init.assert_called_once()


# --------------------------------------------------------------------------------------
# R-24 — signature obligatoire hors DEBUG, et check de démarrage
# --------------------------------------------------------------------------------------


@override_settings(PAYMENT_PROVIDER="notchpay", NOTCHPAY_WEBHOOK_HASH="")
class WebhookSignatureRequiredTests(_OrderFixtures, APITestCase):
    def setUp(self):
        self._base_fixtures("spec03-sig")

    @override_settings(DEBUG=False)
    @patch(VERIFY)
    def test_unsigned_notchpay_webhook_rejected_when_secret_missing(self, mock_verify):
        order = self._create_order()
        self._pending_collect(order, ref="ref-nosecret", provider_ref="notch-ns")
        mock_verify.return_value = _verified(1530, ref="notch-ns")

        response = APIClient().post(
            "/api/mobile-money-webhook/",
            data=_notch_body("ref-nosecret", "notch-ns"),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 401)
        mock_verify.assert_not_called()
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")

    @override_settings(
        DEBUG=False, PAYMENT_PROVIDER="kpay", KPAY_ENABLED=True, KPAY_WEBHOOK_SECRET=""
    )
    @patch("escrow.services.providers.kpay.KPayClient.verify_payment")
    def test_unsigned_kpay_webhook_rejected_when_secret_missing(self, mock_verify):
        order = self._create_order()
        PaymentTransaction.objects.create(
            order=order,
            transaction_type="collect",
            external_ref="ref-kpay-ns",
            provider="kpay",
            amount=order.total_amount,
            channel="mtn",
            phone_number="+237611300000",
            status="pending",
        )

        response = APIClient().post(
            "/api/kpay-webhook/",
            data=json.dumps(
                {
                    "event": "payment.completed",
                    "externalId": "ref-kpay-ns",
                    "paymentId": "pay_ns",
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 401)
        mock_verify.assert_not_called()

    @override_settings(DEBUG=True)
    @patch(VERIFY)
    def test_unsigned_webhook_still_accepted_in_debug(self, mock_verify):
        # Dev local uniquement : sans secret et en DEBUG, pas de vérification.
        order = self._create_order()
        self._pending_collect(order, ref="ref-debug", provider_ref="notch-debug")
        mock_verify.return_value = _verified(1530, ref="notch-debug")

        response = APIClient().post(
            "/api/mobile-money-webhook/",
            data=_notch_body("ref-debug", "notch-debug"),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)


class PaymentConfigurationCheckTests(TestCase):
    def _errors(self):
        from escrow.checks import check_payment_configuration

        return [error.id for error in check_payment_configuration()]

    @override_settings(
        DEBUG=False, PAYMENT_PROVIDER="notchpay", NOTCHPAY_WEBHOOK_HASH=""
    )
    def test_missing_webhook_secret_fails_in_production(self):
        self.assertEqual(self._errors(), ["escrow.E002"])

    @override_settings(
        DEBUG=False, PAYMENT_PROVIDER="notchpay", NOTCHPAY_WEBHOOK_HASH=""
    )
    def test_manage_check_deploy_fails_without_webhook_secret(self):
        with self.assertRaises(SystemCheckError):
            call_command("check", "--deploy", stdout=Mock(), stderr=Mock())

    @override_settings(
        DEBUG=False, PAYMENT_PROVIDER="notchpay", NOTCHPAY_WEBHOOK_HASH="secret"
    )
    def test_configured_secret_passes(self):
        self.assertEqual(self._errors(), [])

    @override_settings(
        DEBUG=True, PAYMENT_PROVIDER="notchpay", NOTCHPAY_WEBHOOK_HASH=""
    )
    def test_missing_secret_tolerated_in_debug(self):
        self.assertEqual(self._errors(), [])

    @override_settings(
        DEBUG=False,
        PAYMENT_PROVIDER="kpay",
        KPAY_ENABLED=True,
        KPAY_WEBHOOK_SECRET="",
        NOTCHPAY_WEBHOOK_HASH="",
    )
    def test_secret_checked_for_the_active_provider_only(self):
        self.assertEqual(self._errors(), ["escrow.E002"])


# --------------------------------------------------------------------------------------
# R-26 — le dispatch coursiers ne peut plus annuler le crédit du paiement
# --------------------------------------------------------------------------------------


@override_settings(PAYMENT_PROVIDER="notchpay", NOTCHPAY_WEBHOOK_HASH=NOTCH_SECRET)
class DispatchOutsidePaymentTransactionTests(_OrderFixtures, APITestCase):
    def setUp(self):
        self._base_fixtures("spec03-dispatch")
        User.objects.create_user(
            phone_number="+237677300000",
            first_name="Coursier",
            last_name="Proche",
            is_courier=True,
            is_available=True,
            latitude=Decimal("4.052000"),
            longitude=Decimal("9.768000"),
        )

    @patch("logistics.services.get_channel_layer")
    @patch(VERIFY)
    def test_channel_layer_failure_does_not_undo_payment_credit(
        self, mock_verify, mock_layer
    ):
        mock_layer.return_value.group_send = AsyncMock(
            side_effect=ConnectionError("redis down")
        )
        order = self._create_order()
        self._pending_collect(order, ref="ref-dispatch", provider_ref="notch-dispatch")
        mock_verify.return_value = _verified(1530, ref="notch-dispatch")
        body = _notch_body("ref-dispatch", "notch-dispatch")

        with patch("logistics.tasks.notify_nearby_couriers_task.delay") as mock_delay:
            with self.captureOnCommitCallbacks(execute=True):
                response = APIClient().post(
                    "/api/mobile-money-webhook/",
                    data=body,
                    content_type="application/json",
                    HTTP_X_NOTCH_SIGNATURE=_notch_sig(body),
                )

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "paid_escrow")
        delivery = Delivery.objects.get(order=order)
        # Le dispatch n'est planifié qu'après commit, en tâche Celery.
        mock_delay.assert_called_once_with(str(delivery.id))
        mock_layer.return_value.group_send.assert_not_called()

    @patch(VERIFY)
    def test_broker_down_after_commit_keeps_credit_and_webhook_200(self, mock_verify):
        # Même le broker Celery indisponible (impossible de mettre la tâche en file) ne
        # fait pas échouer le webhook : le crédit est déjà commité.
        order = self._create_order()
        self._pending_collect(order, ref="ref-broker", provider_ref="notch-broker")
        mock_verify.return_value = _verified(1530, ref="notch-broker")
        body = _notch_body("ref-broker", "notch-broker")

        with (
            patch(
                "logistics.tasks.notify_nearby_couriers_task.delay",
                side_effect=ConnectionError("broker down"),
            ),
            patch(
                "escrow.services.delivery_hooks.send_push_notification_task.delay",
                side_effect=ConnectionError("broker down"),
            ),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                response = APIClient().post(
                    "/api/mobile-money-webhook/",
                    data=body,
                    content_type="application/json",
                    HTTP_X_NOTCH_SIGNATURE=_notch_sig(body),
                )

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "paid_escrow")


class DispatchTaskRetryTests(_OrderFixtures, TestCase):
    def setUp(self):
        self._base_fixtures("spec03-retry")
        User.objects.create_user(
            phone_number="+237677300001",
            first_name="Coursier",
            last_name="Proche",
            is_courier=True,
            is_available=True,
            latitude=Decimal("4.052000"),
            longitude=Decimal("9.768000"),
        )
        self.order = self._create_order(status="paid_escrow")
        self.delivery = Delivery.objects.create(
            order=self.order,
            pickup_latitude=self.seller.latitude,
            pickup_longitude=self.seller.longitude,
        )

    @patch("logistics.services.get_channel_layer")
    def test_dispatch_is_retried_when_channel_layer_fails(self, mock_layer):
        from logistics.tasks import notify_nearby_couriers_task

        mock_layer.return_value.group_send = AsyncMock(
            side_effect=ConnectionError("redis down")
        )

        result = notify_nearby_couriers_task.apply(args=[str(self.delivery.id)])

        # 1 essai + 5 relances, puis abandon (la livraison reste réclamable via claim/).
        self.assertEqual(mock_layer.return_value.group_send.await_count, 6)
        self.assertTrue(result.failed())

    @patch("logistics.services.get_channel_layer")
    def test_dispatch_skipped_once_delivery_is_taken(self, mock_layer):
        from logistics.tasks import notify_nearby_couriers_task

        Delivery.objects.filter(pk=self.delivery.pk).update(status="assigned")
        mock_layer.return_value.group_send = AsyncMock()

        notify_nearby_couriers_task.apply(args=[str(self.delivery.id)])

        mock_layer.return_value.group_send.assert_not_called()


# --------------------------------------------------------------------------------------
# R-27 — montant encaissé comparé au montant attendu avant crédit
# --------------------------------------------------------------------------------------


@override_settings(
    PAYMENT_PROVIDER="notchpay",
    NOTCHPAY_WEBHOOK_HASH=NOTCH_SECRET,
    COLLECT_AMOUNT_CHECK="enforce",
)
class CollectAmountCheckTests(_OrderFixtures, APITestCase):
    def setUp(self):
        self._base_fixtures("spec03-amount")

    def _webhook(self, ref, provider_ref):
        body = _notch_body(ref, provider_ref)
        return APIClient().post(
            "/api/mobile-money-webhook/",
            data=body,
            content_type="application/json",
            HTTP_X_NOTCH_SIGNATURE=_notch_sig(body),
        )

    @patch(VERIFY)
    def test_lower_amount_does_not_credit_order(self, mock_verify):
        order = self._create_order()
        txn = self._pending_collect(order, ref="ref-low", provider_ref="notch-low")
        mock_verify.return_value = _verified(100, ref="notch-low")

        with self.assertLogs("escrow.services.collect", level="ERROR"):
            response = self._webhook("ref-low", "notch-low")

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        txn.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(txn.status, "failed")
        self.assertFalse(Delivery.objects.filter(order=order).exists())

    @patch(VERIFY)
    def test_higher_amount_credits_and_flags_excess(self, mock_verify):
        order = self._create_order()
        self._pending_collect(order, ref="ref-high", provider_ref="notch-high")
        mock_verify.return_value = _verified(2000, ref="notch-high")

        with self.assertLogs("escrow.services.collect", level="ERROR") as logs:
            self._webhook("ref-high", "notch-high")

        order.refresh_from_db()
        self.assertEqual(order.status, "paid_escrow")
        self.assertIn("470", logs.output[0])  # excédent à rembourser

    @patch(VERIFY)
    def test_exact_amount_credits_without_error(self, mock_verify):
        order = self._create_order()
        self._pending_collect(order, ref="ref-exact", provider_ref="notch-exact")
        mock_verify.return_value = _verified(1530, ref="notch-exact")

        self._webhook("ref-exact", "notch-exact")

        order.refresh_from_db()
        self.assertEqual(order.status, "paid_escrow")

    @patch(VERIFY)
    def test_other_currency_does_not_credit_order(self, mock_verify):
        order = self._create_order()
        txn = self._pending_collect(order, ref="ref-eur", provider_ref="notch-eur")
        mock_verify.return_value = _verified(1530, currency="EUR", ref="notch-eur")

        self._webhook("ref-eur", "notch-eur")

        order.refresh_from_db()
        txn.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(txn.raw_response["amount_mismatch"]["kind"], "currency")

    @patch(VERIFY)
    def test_missing_amount_does_not_credit_order(self, mock_verify):
        order = self._create_order()
        txn = self._pending_collect(order, ref="ref-none", provider_ref="notch-none")
        mock_verify.return_value = _verified(None, ref="notch-none")

        self._webhook("ref-none", "notch-none")

        order.refresh_from_db()
        txn.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(txn.raw_response["amount_mismatch"]["kind"], "missing")

    @override_settings(COLLECT_AMOUNT_CHECK="log")
    @patch(VERIFY)
    def test_log_mode_credits_despite_mismatch(self, mock_verify):
        order = self._create_order()
        self._pending_collect(order, ref="ref-logmode", provider_ref="notch-logmode")
        mock_verify.return_value = _verified(100, ref="notch-logmode")

        with self.assertLogs("escrow.services.collect", level="ERROR"):
            self._webhook("ref-logmode", "notch-logmode")

        order.refresh_from_db()
        self.assertEqual(order.status, "paid_escrow")

    @patch(VERIFY)
    def test_reconciliation_applies_the_same_amount_check(self, mock_verify):
        order = self._create_order()
        txn = self._pending_collect(order, ref="ref-rec", provider_ref="notch-rec")
        self._age(txn, minutes=60)
        mock_verify.return_value = _verified(100, ref="notch-rec")

        reconcile_pending_collects()

        order.refresh_from_db()
        self.assertEqual(order.status, "pending")

    @patch("escrow.services.providers.notchpay.requests.request")
    def test_notchpay_verify_payment_reads_amount_and_currency(self, mock_request):
        # Forme documentée de « Retrieve a Payment » (developer.notchpay.co).
        mock_request.return_value = Mock(
            ok=True,
            json=Mock(
                return_value={
                    "code": 202,
                    "status": "OK",
                    "transaction": {
                        "reference": "trx.abc",
                        "status": "complete",
                        "amount": 1530,
                        "currency": "XAF",
                    },
                }
            ),
        )

        result = NotchPayClient().verify_payment("trx.abc")

        self.assertEqual(result.amount, Decimal("1530"))
        self.assertEqual(result.currency, "XAF")


# --------------------------------------------------------------------------------------
# R-28 — montants XAF entiers
# --------------------------------------------------------------------------------------


class XafUnitsTests(TestCase):
    def test_to_xaf_units_refuses_cents(self):
        from escrow.services.providers import to_xaf_units

        with self.assertRaises(PaymentProviderError):
            to_xaf_units(Decimal("1030.50"))

    def test_to_xaf_units_accepts_whole_amounts(self):
        from escrow.services.providers import to_xaf_units

        self.assertEqual(to_xaf_units(Decimal("1030.00")), 1030)

    @patch("escrow.services.providers.notchpay.requests.request")
    def test_notchpay_never_sends_a_truncated_amount(self, mock_request):
        with self.assertRaises(PaymentProviderError):
            NotchPayClient().initialize_payment(
                amount=Decimal("1030.50"),
                phone=None,
                currency="XAF",
                reference="SENTAA-X",
            )
        mock_request.assert_not_called()

    @patch("escrow.services.providers.kpay.requests.request")
    def test_kpay_never_sends_a_truncated_transfer(self, mock_request):
        with self.assertRaises(PaymentProviderError):
            KPayClient().initialize_transfer(
                amount=Decimal("970.50"),
                account_number="+237622300000",
                channel="mtn",
                currency="XAF",
            )
        mock_request.assert_not_called()


@override_settings(PAYMENT_PROVIDER="notchpay")
class OrderAmountsRoundingTests(_OrderFixtures, APITestCase):
    def setUp(self):
        self._base_fixtures("spec03-rounding")
        self.client = APIClient()
        self.client.force_authenticate(user=self.buyer)

    def test_fees_are_rounded_up_to_whole_xaf(self):
        Listing.objects.filter(pk=self.listing.pk).update(price=Decimal("1001"))

        response = self.client.post(
            "/api/orders/",
            {
                "listing": self.listing.id,
                "destination_latitude": "4.060000",
                "destination_longitude": "9.780000",
            },
        )

        self.assertEqual(response.status_code, 201)
        order = Order.objects.get(id=response.data["id"])
        # 3 % de 1001 = 30,03 → 31 (entier supérieur).
        self.assertEqual(order.service_fee, Decimal("31"))
        self.assertEqual(order.shipping_fee, order.shipping_fee.to_integral_value())
        self.assertEqual(order.total_amount, order.total_amount.to_integral_value())
        self.assertEqual(
            order.total_amount,
            order.item_price + order.service_fee + order.shipping_fee,
        )

    def test_order_with_cents_in_price_is_rejected(self):
        Listing.objects.filter(pk=self.listing.pk).update(price=Decimal("1000.50"))

        response = self.client.post("/api/orders/", {"listing": self.listing.id})

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Order.objects.exists())

    def test_accepted_offer_with_cents_is_rejected(self):
        Offer.objects.create(
            listing=self.listing,
            buyer=self.buyer,
            proposed_price=Decimal("900.25"),
            status="accepted",
            expires_at=timezone.now() + timedelta(hours=1),
            last_offered_by=self.seller,
        )

        response = self.client.post("/api/orders/", {"listing": self.listing.id})

        self.assertEqual(response.status_code, 400)


# --------------------------------------------------------------------------------------
# Suites de la revue escrow-reviewer du lot 1
# --------------------------------------------------------------------------------------


@override_settings(
    PAYMENT_PROVIDER="notchpay",
    NOTCHPAY_WEBHOOK_HASH=NOTCH_SECRET,
    COLLECT_AMOUNT_CHECK="enforce",
)
class AmountRefusalFollowUpTests(_OrderFixtures, APITestCase):
    def setUp(self):
        self._base_fixtures("spec03-followup")

    def _webhook(self, ref, provider_ref):
        body = _notch_body(ref, provider_ref)
        return APIClient().post(
            "/api/mobile-money-webhook/",
            data=body,
            content_type="application/json",
            HTTP_X_NOTCH_SIGNATURE=_notch_sig(body),
        )

    @patch(INIT)
    @patch(VERIFY)
    def test_refused_payment_is_traceable_and_never_credited_on_replay(
        self, mock_verify, mock_init
    ):
        order = self._create_order()
        txn = self._pending_collect(order, ref="ref-short", provider_ref="notch-short")
        mock_verify.return_value = _verified(100, ref="notch-short")
        with self.assertLogs("escrow.services.collect", level="ERROR"):
            self._webhook("ref-short", "notch-short")

        # Webhook rejoué (le fournisseur réessaie) : la ligne n'est plus `pending`, rien
        # n'est crédité et le fournisseur n'est même pas rappelé.
        mock_verify.reset_mock()
        response = self._webhook("ref-short", "notch-short")
        self.assertEqual(response.status_code, 200)
        mock_verify.assert_not_called()

        txn.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        # Paiement à rembourser retrouvable par requête, sans relire les logs.
        self.assertEqual(
            list(
                PaymentTransaction.objects.filter(
                    raw_response__has_key="amount_mismatch"
                ).values_list("pk", flat=True)
            ),
            [txn.pk],
        )
        self.assertEqual(txn.raw_response["amount_mismatch"]["kind"], "short")
        self.assertEqual(
            Decimal(txn.raw_response["amount_mismatch"]["received"]), Decimal("100")
        )

        # Choix assumé (décision 1) : le slot est libéré, l'acheteur peut payer à nouveau.
        mock_init.return_value = ProviderResult(
            provider_reference="notch-retry", status=STATUS_PENDING
        )
        buyer_client = APIClient()
        buyer_client.force_authenticate(user=self.buyer)
        retry = buyer_client.post(
            f"/api/orders/{order.id}/initiate_payment/",
            {"phone_number": "+237611300000", "channel": "mtn"},
        )
        self.assertEqual(retry.status_code, 202)
        mock_init.assert_called_once()

    @patch(VERIFY)
    def test_excess_is_recorded_for_refund(self, mock_verify):
        order = self._create_order()
        txn = self._pending_collect(order, ref="ref-excess", provider_ref="notch-ex")
        mock_verify.return_value = _verified(2000, ref="notch-ex")

        with self.assertLogs("escrow.services.collect", level="ERROR"):
            self._webhook("ref-excess", "notch-ex")

        txn.refresh_from_db()
        self.assertEqual(txn.status, "successful")
        self.assertEqual(txn.raw_response["amount_mismatch"]["kind"], "excess")
        self.assertEqual(
            Decimal(txn.raw_response["amount_mismatch"]["to_refund"]), Decimal("470")
        )

    @patch(VERIFY)
    def test_non_finite_amount_in_reconciliation_is_refused_without_crashing(
        self, mock_verify
    ):
        from escrow.services.providers.base import parse_provider_amount

        self.assertIsNone(parse_provider_amount("NaN"))
        self.assertIsNone(parse_provider_amount("Infinity"))

        order = self._create_order()
        txn = self._pending_collect(order, ref="ref-nan", provider_ref="notch-nan")
        self._age(txn, minutes=60)
        mock_verify.return_value = ProviderResult(
            provider_reference="notch-nan",
            status=STATUS_SUCCESSFUL,
            amount=parse_provider_amount("NaN"),
            currency="XAF",
        )

        reconcile_pending_collects()

        order.refresh_from_db()
        txn.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(txn.status, "failed")
