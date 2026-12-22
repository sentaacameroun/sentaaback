"""
NotchPay en mode push (invite sur le téléphone), conforme au skill
`.claude/skills/notchpay-integration`. Les réponses simulées reprennent les formes décrites
par ce skill (vérifiées en sandbox le 10 décembre 2026) ; aucun test ne touche le réseau.
"""

from decimal import Decimal
from unittest.mock import Mock
from unittest.mock import patch

from django.test import override_settings
from django.test import TestCase
from rest_framework.test import APIClient
from rest_framework.test import APITestCase

from escrow.models import Order
from escrow.models import PaymentTransaction
from escrow.serializers import InitiatePaymentSerializer
from escrow.services.providers import FLOW_USSD
from escrow.services.providers import NotchPayClient
from escrow.services.providers import NotchPayError
from escrow.services.providers import PaymentProviderError
from escrow.services.providers import PaymentRejectedError
from escrow.services.providers import STATUS_FAILED
from escrow.services.providers import STATUS_PENDING
from escrow.services.providers import STATUS_SUCCESSFUL
from marketplace.models import Category
from marketplace.models import Listing
from users.models import User

REQUEST = "escrow.services.providers.notchpay.requests.request"
KEYS = dict(
    NOTCHPAY_PUBLIC_KEY="pk_test.public",
    NOTCHPAY_PRIVATE_KEY="sk_test.private",
    PAYMENT_PROVIDER="notchpay",
)


def _response(status_code=200, payload=None):
    response = Mock()
    response.ok = 200 <= status_code < 300
    response.status_code = status_code
    response.json.return_value = payload or {}
    response.text = str(payload or {})
    return response


INIT_OK = _response(
    201,
    {
        "status": "Accepted",
        "transaction": {
            "reference": "trx.abc123",
            "merchant_reference": "SENTAA-1",
            "status": "pending",
        },
    },
)
CHARGE_OK = _response(
    202, {"action": "confirm", "status": "processing", "message": "Payment initiated"}
)


@override_settings(**KEYS)
class NotchPayPushPaymentTests(TestCase):
    @patch(REQUEST)
    def test_push_is_two_calls_with_public_key_only(self, mock_request):
        mock_request.side_effect = [INIT_OK, CHARGE_OK]

        result = NotchPayClient().initialize_payment(
            amount=Decimal("1530.00"),
            phone="+237670000000",
            currency="XAF",
            reference="SENTAA-1",
            channel="mtn",
            return_url="https://app.example/return",  # ignoré : jamais de page hébergée
        )

        first, second = mock_request.call_args_list
        self.assertEqual(first.args[:2], ("POST", "https://api.notchpay.co/payments"))
        self.assertEqual(
            first.kwargs["json"],
            {
                "amount": 1530,
                "currency": "XAF",
                "reference": "SENTAA-1",
                "description": "",
                "customer": {"phone": "+237670000000"},
            },
        )
        # L'invite se déclenche avec l'identifiant NotchPay (trx.…), pas avec notre référence.
        self.assertEqual(
            second.args[:2], ("POST", "https://api.notchpay.co/payments/trx.abc123")
        )
        self.assertEqual(
            second.kwargs["json"],
            {"channel": "cm.mtn", "data": {"phone": "+237670000000"}},
        )
        for call in (first, second):
            self.assertEqual(
                call.kwargs["headers"], {"Authorization": "pk_test.public"}
            )
        self.assertEqual(result.provider_reference, "trx.abc123")
        self.assertEqual(result.status, STATUS_PENDING)
        self.assertEqual(result.payment_flow, FLOW_USSD)
        self.assertIsNone(result.checkout_url)

    @patch(REQUEST)
    def test_orange_channel_code(self, mock_request):
        mock_request.side_effect = [INIT_OK, CHARGE_OK]

        NotchPayClient().initialize_payment(
            amount=1000,
            phone="+237690000000",
            currency="XAF",
            reference="SENTAA-2",
            channel="orange",
        )

        self.assertEqual(
            mock_request.call_args_list[1].kwargs["json"]["channel"], "cm.orange"
        )

    @patch(REQUEST)
    def test_hosted_page_mode_is_refused_without_any_call(self, mock_request):
        with self.assertRaises(NotchPayError):
            NotchPayClient().initialize_payment(
                amount=1000,
                phone=None,
                currency="XAF",
                reference="SENTAA-3",
                return_url="https://app.example/return",
            )
        with self.assertRaises(NotchPayError):
            NotchPayClient().initialize_payment(
                amount=1000, phone="+237670000000", currency="XAF", reference="X"
            )
        mock_request.assert_not_called()

    @patch(REQUEST)
    def test_unknown_channel_is_refused_without_any_call(self, mock_request):
        with self.assertRaises(NotchPayError):
            NotchPayClient().initialize_payment(
                amount=1000,
                phone="+237670000000",
                currency="XAF",
                reference="X",
                channel="cm.mobile",
            )
        mock_request.assert_not_called()

    @patch(REQUEST)
    def test_number_of_another_operator_is_rejected_not_a_failure(self, mock_request):
        # 422 « Invalid CM Mobile Money » : saisie à corriger, pas une panne fournisseur.
        mock_request.side_effect = [
            INIT_OK,
            _response(
                422, {"message": "Invalid CM Mobile Money", "errors": {"phone": []}}
            ),
        ]

        with self.assertRaises(PaymentRejectedError) as ctx:
            NotchPayClient().initialize_payment(
                amount=1000,
                phone="+237690000000",
                currency="XAF",
                reference="SENTAA-4",
                channel="mtn",
            )

        self.assertIsInstance(ctx.exception, NotchPayError)
        self.assertIsInstance(ctx.exception, PaymentProviderError)

    @patch(REQUEST)
    def test_server_error_is_a_plain_provider_error_not_a_rejection(self, mock_request):
        mock_request.return_value = _response(503, {"message": "down"})

        with self.assertRaises(NotchPayError) as ctx:
            NotchPayClient().initialize_payment(
                amount=1000,
                phone="+237670000000",
                currency="XAF",
                reference="SENTAA-5",
                channel="mtn",
            )

        self.assertNotIsInstance(ctx.exception, PaymentRejectedError)

    @patch(REQUEST)
    def test_response_without_transaction_reference_is_an_error(self, mock_request):
        mock_request.return_value = _response(201, {"transaction": {}})

        with self.assertRaises(NotchPayError):
            NotchPayClient().initialize_payment(
                amount=1000,
                phone="+237670000000",
                currency="XAF",
                reference="SENTAA-6",
                channel="mtn",
            )
        self.assertEqual(mock_request.call_count, 1)  # pas d'invite sans identifiant

    @patch(REQUEST)
    def test_fractional_amount_is_never_sent(self, mock_request):
        with self.assertRaises(PaymentProviderError):
            NotchPayClient().initialize_payment(
                amount=Decimal("1030.50"),
                phone="+237670000000",
                currency="XAF",
                reference="X",
                channel="mtn",
            )
        mock_request.assert_not_called()

    @patch(REQUEST)
    def test_verify_payment_uses_public_key_and_reads_amount(self, mock_request):
        mock_request.return_value = _response(
            200,
            {
                "transaction": {
                    "reference": "trx.abc123",
                    "status": "complete",
                    "amount": 1530,
                    "currency": "XAF",
                }
            },
        )

        result = NotchPayClient().verify_payment("trx.abc123")

        self.assertEqual(
            mock_request.call_args.kwargs["headers"],
            {"Authorization": "pk_test.public"},
        )
        self.assertEqual(result.status, STATUS_SUCCESSFUL)
        self.assertEqual(result.amount, Decimal("1530"))
        self.assertEqual(result.currency, "XAF")

    def test_expired_and_canceled_are_failures(self):
        for raw in ("expired", "canceled", "failed"):
            self.assertEqual(NotchPayClient._normalize_status(raw), STATUS_FAILED, raw)
        for raw in ("pending", "processing", "created", None):
            self.assertEqual(NotchPayClient._normalize_status(raw), STATUS_PENDING, raw)


@override_settings(**KEYS)
class NotchPayTransferTests(TestCase):
    @patch(REQUEST)
    def test_transfer_uses_grant_header_and_documented_payload(self, mock_request):
        mock_request.return_value = _response(
            201,
            {
                "transfer": {"reference": "trf.xyz", "status": "processing"},
                "amounts": {"fee": 0},
            },
        )

        result = NotchPayClient().initialize_transfer(
            amount=Decimal("970.00"),
            account_number="+237670000000",
            channel="mtn",
            currency="XAF",
            reference="release:abc",
            description="Reversement vendeur",
            beneficiary_name="Awa Test",
        )

        call = mock_request.call_args
        self.assertEqual(call.args[:2], ("POST", "https://api.notchpay.co/transfers"))
        # Clé publique dans Authorization ET clé privée dans X-Grant.
        self.assertEqual(
            call.kwargs["headers"],
            {"Authorization": "pk_test.public", "X-Grant": "sk_test.private"},
        )
        self.assertEqual(
            call.kwargs["json"],
            {
                "channel": "cm.mtn",
                "beneficiary": {"phone": "+237670000000", "name": "Awa Test"},
                "amount": 970,
                "currency": "XAF",
                "description": "Reversement vendeur",
                # Clé d'idempotence transmise : NotchPay refuse une 2e fois la même.
                "reference": "release:abc",
            },
        )
        self.assertEqual(result.provider_reference, "trf.xyz")
        self.assertEqual(result.status, STATUS_PENDING)

    @patch(REQUEST)
    def test_transfer_description_is_never_empty(self, mock_request):
        mock_request.return_value = _response(201, {"transfer": {"reference": "trf.1"}})

        NotchPayClient().initialize_transfer(
            amount=500, account_number="+237670000000", channel="orange", currency="XAF"
        )

        payload = mock_request.call_args.kwargs["json"]
        self.assertTrue(payload["description"])
        self.assertNotIn("reference", payload)
        self.assertNotIn("name", payload["beneficiary"])

    @patch(REQUEST)
    def test_transfer_reference_already_used_is_not_a_second_payment(
        self, mock_request
    ):
        mock_request.return_value = _response(
            422, {"message": "The reference has already been taken"}
        )

        with self.assertRaises(PaymentRejectedError):
            NotchPayClient().initialize_transfer(
                amount=500,
                account_number="+237670000000",
                channel="mtn",
                currency="XAF",
                reference="release:abc",
            )

    @patch(REQUEST)
    def test_verify_transfer_uses_grant_header(self, mock_request):
        mock_request.return_value = _response(
            200, {"transfer": {"reference": "trf.xyz", "status": "complete"}}
        )

        result = NotchPayClient().verify_transfer("trf.xyz")

        self.assertEqual(
            mock_request.call_args.kwargs["headers"],
            {"Authorization": "pk_test.public", "X-Grant": "sk_test.private"},
        )
        self.assertEqual(result.status, STATUS_SUCCESSFUL)

    @patch(REQUEST)
    def test_cm_mobile_is_refused_for_payouts(self, mock_request):
        with self.assertRaises(NotchPayError):
            NotchPayClient().initialize_transfer(
                amount=500,
                account_number="+237670000000",
                channel="cm.mobile",
                currency="XAF",
            )
        mock_request.assert_not_called()


class PushOnlyInputTests(TestCase):
    @override_settings(PAYMENT_PROVIDER="notchpay")
    def test_notchpay_requires_phone_and_channel(self):
        serializer = InitiatePaymentSerializer(
            data={"return_url": "https://app.example/return"}
        )
        self.assertFalse(serializer.is_valid())

        serializer = InitiatePaymentSerializer(data={})
        self.assertFalse(serializer.is_valid())

        serializer = InitiatePaymentSerializer(
            data={"phone_number": "+237670000000", "channel": "mtn"}
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

    @override_settings(PAYMENT_PROVIDER="kpay", KPAY_ENABLED=True)
    def test_kpay_when_re_enabled_still_offers_hosted_page(self):
        serializer = InitiatePaymentSerializer(
            data={"return_url": "https://app.example/return"}
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)


class _PushFixtures:
    def setUp(self):
        self.buyer = User.objects.create_user(
            phone_number="+237611500000", first_name="Acheteur", last_name="Test"
        )
        seller = User.objects.create_user(
            phone_number="+237622500000", first_name="Vendeur", last_name="Test"
        )
        listing = Listing.objects.create(
            seller=seller,
            title="Objet",
            description="d",
            price=1000,
            category=Category.objects.create(name="Test", slug="push-endpoint"),
        )
        self.order = Order.objects.create(
            buyer=self.buyer,
            listing=listing,
            item_price=Decimal("1000"),
            service_fee=Decimal("30"),
            shipping_fee=Decimal("500"),
            total_amount=Decimal("1530"),
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.buyer)
        self.url = f"/api/orders/{self.order.id}/initiate_payment/"


@override_settings(**KEYS)
class PushPaymentEndpointTests(_PushFixtures, APITestCase):
    @patch(REQUEST)
    def test_initiate_payment_pushes_to_phone(self, mock_request):
        mock_request.side_effect = [INIT_OK, CHARGE_OK]

        response = self.client.post(
            self.url, {"phone_number": "+237670000000", "channel": "mtn"}
        )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.data["payment_flow"], "ussd")
        self.assertNotIn("checkout_url", response.data)
        txn = PaymentTransaction.objects.get(order=self.order)
        self.assertEqual(txn.provider, "notchpay")
        self.assertEqual(txn.provider_reference, "trx.abc123")
        self.assertEqual(txn.status, "pending")

    @patch(REQUEST)
    def test_rejected_number_gives_400_and_frees_the_slot(self, mock_request):
        mock_request.side_effect = [
            INIT_OK,
            _response(422, {"message": "Invalid CM Mobile Money"}),
        ]

        response = self.client.post(
            self.url, {"phone_number": "+237690000000", "channel": "mtn"}
        )

        self.assertEqual(response.status_code, 400)
        txn = PaymentTransaction.objects.get(order=self.order)
        self.assertEqual(txn.status, "failed")
        self.assertEqual(txn.raw_response, {"error": "phone_rejected"})
        # Le slot est libre : l'acheteur peut corriger et réessayer.
        self.assertFalse(
            PaymentTransaction.objects.filter(
                order=self.order, status="pending"
            ).exists()
        )

    @patch(REQUEST)
    def test_provider_outage_still_gives_502(self, mock_request):
        mock_request.return_value = _response(503, {"message": "down"})

        response = self.client.post(
            self.url, {"phone_number": "+237670000000", "channel": "mtn"}
        )

        self.assertEqual(response.status_code, 502)

    @patch(REQUEST)
    def test_hosted_page_request_is_refused_before_any_call(self, mock_request):
        response = self.client.post(
            self.url, {"return_url": "https://app.example/back"}
        )

        self.assertEqual(response.status_code, 400)
        mock_request.assert_not_called()


# --------------------------------------------------------------------------------------
# Suites de la revue escrow-reviewer
# --------------------------------------------------------------------------------------


def _complete_payment(amount=1530):
    return _response(
        200,
        {
            "transaction": {
                "reference": "trx.abc123",
                "status": "complete",
                "amount": amount,
                "currency": "XAF",
            }
        },
    )


@override_settings(**KEYS)
class AmbiguousChargeTests(_PushFixtures, APITestCase):
    """Le 2e appel (celui qui déclenche l'invite) expire ou échoue sans réponse lisible :
    l'invite a pu partir. Libérer le créneau ferait perdre la trace d'un paiement que
    l'acheteur peut valider (webhook ignoré, réconciliation aveugle)."""

    def _ambiguous(self, failure):
        with patch(REQUEST) as mock_request:
            mock_request.side_effect = [INIT_OK, failure]
            response = self.client.post(
                self.url, {"phone_number": "+237670000000", "channel": "mtn"}
            )
        return response

    def _assert_kept_pending(self, response):
        self.assertEqual(response.status_code, 409)
        txn = PaymentTransaction.objects.get(order=self.order)
        self.assertEqual(txn.status, "pending")
        self.assertEqual(txn.provider, "notchpay")
        self.assertEqual(txn.provider_reference, "trx.abc123")
        return txn

    def test_5xx_on_charge_keeps_the_transaction_pending_with_its_reference(self):
        self._assert_kept_pending(self._ambiguous(_response(503, {"message": "down"})))

    def test_timeout_on_charge_keeps_the_transaction_pending_with_its_reference(self):
        import requests

        txn = self._assert_kept_pending(self._ambiguous(requests.Timeout("15s")))
        self.assertEqual(txn.raw_response, {"error": "charge_call_ambiguous"})

    @patch(REQUEST)
    def test_reconciliation_credits_a_payment_the_buyer_validated_anyway(
        self, mock_request
    ):
        from datetime import timedelta

        from django.utils import timezone

        from escrow.tasks import reconcile_pending_collects

        txn = self._assert_kept_pending(self._ambiguous(_response(503)))
        PaymentTransaction.objects.filter(pk=txn.pk).update(
            created_at=timezone.now() - timedelta(minutes=60)
        )
        mock_request.return_value = _complete_payment()

        reconcile_pending_collects()

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "paid_escrow")

    @patch(REQUEST)
    def test_retry_reuses_the_session_without_a_second_push(self, mock_request):
        self._assert_kept_pending(self._ambiguous(_response(503)))

        response = self.client.post(
            self.url, {"phone_number": "+237670000000", "channel": "mtn"}
        )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(
            response.data["reference"], PaymentTransaction.objects.get().external_ref
        )
        mock_request.assert_not_called()  # aucun nouvel appel fournisseur

    def test_422_on_charge_still_frees_the_slot(self):
        response = self._ambiguous(
            _response(422, {"message": "Invalid CM Mobile Money"})
        )

        self.assertEqual(response.status_code, 400)
        txn = PaymentTransaction.objects.get(order=self.order)
        self.assertEqual(txn.status, "failed")
        self.assertEqual(txn.provider_reference, "")


@override_settings(**KEYS)
class PushAccessAndLegacyRowsTests(_PushFixtures, APITestCase):
    @patch(REQUEST)
    def test_only_the_buyer_can_start_a_push(self, mock_request):
        stranger = User.objects.create_user(
            phone_number="+237699500000", first_name="Autre", last_name="Test"
        )
        self.client.force_authenticate(user=stranger)

        response = self.client.post(
            self.url, {"phone_number": "+237670000000", "channel": "mtn"}
        )

        self.assertIn(response.status_code, (403, 404))
        mock_request.assert_not_called()
        self.assertFalse(PaymentTransaction.objects.exists())

    @patch(REQUEST)
    def test_collect_created_in_hosted_page_mode_still_reconciles(self, mock_request):
        # Ligne ouverte avant le passage au push (`payment_flow="redirect"`) : la
        # réconciliation l'interroge toujours par son `trx.…`, avec la clé publique.
        from datetime import timedelta

        from django.utils import timezone

        from escrow.tasks import reconcile_pending_collects

        txn = PaymentTransaction.objects.create(
            order=self.order,
            transaction_type="collect",
            external_ref="SENTAA-OLD",
            provider="notchpay",
            provider_reference="trx.abc123",
            payment_flow="redirect",
            checkout_url="https://pay.notchpay.co/trx.abc123",
            amount=self.order.total_amount,
            channel="mtn",
            phone_number="+237670000000",
            status="pending",
        )
        PaymentTransaction.objects.filter(pk=txn.pk).update(
            created_at=timezone.now() - timedelta(minutes=60)
        )
        mock_request.return_value = _complete_payment()

        reconcile_pending_collects()

        self.assertEqual(
            mock_request.call_args.kwargs["headers"],
            {"Authorization": "pk_test.public"},
        )
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "paid_escrow")


@override_settings(**KEYS)
class PayoutRejectionTests(_PushFixtures, APITestCase):
    """Un 422 « référence déjà utilisée » (le transfert existe chez NotchPay, réponse perdue)
    ne doit jamais provoquer de second paiement, ni boucler sans fin."""

    REJECTED = _response(422, {"message": "The reference has already been taken"})

    def _transfer_calls(self, mock_request):
        return [
            c for c in mock_request.call_args_list if c.args[1].endswith("/transfers")
        ]

    @patch(REQUEST)
    def test_rejected_seller_payout_is_a_failed_row_without_key_and_is_bounded(
        self, mock_request
    ):
        from datetime import timedelta

        from django.utils import timezone

        from escrow.services.payouts import release_escrow_funds
        from escrow.tasks import reconcile_pending_payouts

        Order.objects.filter(pk=self.order.pk).update(status="completed")
        self.order.refresh_from_db()
        mock_request.return_value = self.REJECTED

        release_escrow_funds(self.order, idempotency_key=f"release:{self.order.id}")

        rows = PaymentTransaction.objects.filter(
            order=self.order, transaction_type="withdraw"
        )
        row = rows.get()
        self.assertEqual(row.status, "failed")
        self.assertIsNone(row.idempotency_key)  # la clé n'est pas consommée
        self.assertEqual(row.raw_response["error"], "payout_rejected")
        self.assertIn("already been taken", row.raw_response["detail"])

        # Relances de la réconciliation : une tentative par passage, puis arrêt (bornage).
        for _ in range(8):
            rows.update(created_at=timezone.now() - timedelta(minutes=60))
            reconcile_pending_payouts()

        self.assertEqual(len(self._transfer_calls(mock_request)), 5)
        self.assertFalse(rows.filter(status="successful").exists())
        self.assertFalse(rows.exclude(idempotency_key__isnull=True).exists())

    @patch(REQUEST)
    def test_rejected_courier_payout_is_recorded_for_manual_follow_up(
        self, mock_request
    ):
        from escrow.services.payouts import pay_courier_for_delivery
        from logistics.models import Delivery

        courier = User.objects.create_user(
            phone_number="+237677500000",
            first_name="Coursier",
            last_name="Test",
            is_courier=True,
        )
        delivery = Delivery.objects.create(order=self.order, courier=courier)
        mock_request.return_value = self.REJECTED

        pay_courier_for_delivery(delivery)

        row = PaymentTransaction.objects.get(
            order=self.order, transaction_type="courier_payout"
        )
        self.assertEqual(row.status, "failed")
        self.assertIsNone(row.idempotency_key)
        self.assertEqual(row.raw_response["error"], "payout_rejected")
        self.assertEqual(len(self._transfer_calls(mock_request)), 1)
