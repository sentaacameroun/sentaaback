"""
SPEC-03 lot 2 (R-65) — `CollectService.start`, extrait de la vue `initiate_payment`.

Le comportement HTTP reste couvert par les tests existants de `escrow/tests.py` et
`escrow/test_spec03_collect.py` ; ceux-ci appellent le service directement, sans vue, pour
fixer son contrat (valeur de retour, exceptions, état du slot) indépendamment de HTTP.
"""

from decimal import Decimal
from unittest.mock import patch

from django.test import override_settings
from django.test import TestCase

from escrow.models import PaymentTransaction
from escrow.services.collect import CollectAlreadyInProgress
from escrow.services.collect import CollectInitializationFailed
from escrow.services.collect import CollectService
from escrow.services.collect import CollectVerificationPending
from escrow.services.collect import OrderNotPayable
from escrow.services.providers import FLOW_USSD
from escrow.services.providers import NotchPayError
from escrow.services.providers import ProviderResult
from escrow.services.providers import STATUS_FAILED
from escrow.services.providers import STATUS_PENDING
from escrow.services.providers import STATUS_SUCCESSFUL
from escrow.test_spec03_collect import _OrderFixtures

INIT = "escrow.services.providers.notchpay.NotchPayClient.initialize_payment"
VERIFY = "escrow.services.providers.notchpay.NotchPayClient.verify_payment"


def _init_result(ref="notch-new"):
    return ProviderResult(
        provider_reference=ref,
        status=STATUS_PENDING,
        payment_flow=FLOW_USSD,
        raw={"transaction": {"reference": ref}},
    )


def _verified(status, amount="1530"):
    return ProviderResult(
        provider_reference="notch-ref",
        status=status,
        raw={"transaction": {"status": status}},
        amount=Decimal(amount),
        currency="XAF",
    )


@override_settings(PAYMENT_PROVIDER="notchpay", COLLECT_RECONCILIATION_MINUTES=30)
class CollectServiceStartTests(_OrderFixtures, TestCase):
    def setUp(self):
        self._base_fixtures("collect-service")
        self.order = self._create_order()

    def _start(self):
        return CollectService.start(
            self.order, phone_number="+237611300000", channel="mtn"
        )

    @patch(INIT, return_value=_init_result())
    def test_opens_a_new_session(self, mock_init):
        txn = self._start()

        self.assertEqual(txn.status, "pending")
        self.assertEqual(txn.provider, "notchpay")
        self.assertEqual(txn.provider_reference, "notch-new")
        self.assertEqual(txn.payment_flow, FLOW_USSD)
        self.assertEqual(txn.amount, self.order.total_amount)
        mock_init.assert_called_once()
        self.assertEqual(mock_init.call_args.kwargs["reference"], txn.external_ref)
        self.assertEqual(mock_init.call_args.kwargs["amount"], Decimal("1530"))

    @patch(INIT)
    def test_refuses_an_order_that_is_not_pending(self, mock_init):
        self.order.status = "paid_escrow"
        self.order.save(update_fields=["status"])

        with self.assertRaises(OrderNotPayable):
            self._start()

        mock_init.assert_not_called()
        self.assertFalse(self.order.transactions.exists())

    @patch(INIT)
    def test_returns_the_fresh_pending_session_without_calling_the_provider(
        self, mock_init
    ):
        existing = self._pending_collect(self.order)

        txn = self._start()

        self.assertEqual(txn.pk, existing.pk)
        mock_init.assert_not_called()

    @patch(INIT)
    @patch(VERIFY, side_effect=NotchPayError("timeout"))
    def test_stale_session_unverifiable_stays_pending(self, mock_verify, mock_init):
        existing = self._pending_collect(self.order)
        self._age(existing, 31)

        with self.assertRaises(CollectVerificationPending):
            self._start()

        existing.refresh_from_db()
        self.assertEqual(existing.status, "pending")
        self.assertEqual(self.order.transactions.count(), 1)
        mock_init.assert_not_called()

    @patch(INIT)
    @patch(VERIFY, return_value=_verified(STATUS_SUCCESSFUL))
    def test_stale_session_found_paid_credits_the_order_and_refuses_a_new_one(
        self, mock_verify, mock_init
    ):
        existing = self._pending_collect(self.order)
        self._age(existing, 31)

        with self.assertRaises(OrderNotPayable):
            self._start()

        existing.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(existing.status, "successful")
        self.assertEqual(self.order.status, "paid_escrow")
        mock_init.assert_not_called()

    @patch(INIT, return_value=_init_result())
    @patch(VERIFY, return_value=_verified(STATUS_FAILED))
    def test_stale_session_confirmed_failed_opens_a_new_one(
        self, mock_verify, mock_init
    ):
        existing = self._pending_collect(self.order)
        self._age(existing, 31)

        txn = self._start()

        existing.refresh_from_db()
        self.assertEqual(existing.status, "failed")
        self.assertNotEqual(txn.pk, existing.pk)
        self.assertEqual(txn.status, "pending")
        mock_init.assert_called_once()

    @patch(INIT, return_value=_init_result())
    @patch(VERIFY)
    def test_stale_session_without_provider_reference_is_closed_without_verification(
        self, mock_verify, mock_init
    ):
        existing = self._pending_collect(self.order, provider_ref="")
        self._age(existing, 31)

        txn = self._start()

        existing.refresh_from_db()
        self.assertEqual(existing.status, "failed")
        self.assertNotEqual(txn.pk, existing.pk)
        mock_verify.assert_not_called()
        mock_init.assert_called_once()

    @patch(INIT)
    @patch(VERIFY, return_value=_verified(STATUS_PENDING))
    def test_stale_session_still_pending_at_provider_is_reused(
        self, mock_verify, mock_init
    ):
        existing = self._pending_collect(self.order)
        self._age(existing, 31)

        txn = self._start()

        self.assertEqual(txn.pk, existing.pk)
        self.assertEqual(txn.status, "pending")
        self.assertEqual(self.order.transactions.count(), 1)
        mock_init.assert_not_called()

    @patch(INIT, return_value=_init_result(ref=None))
    def test_session_without_provider_reference_is_kept_and_logged(self, mock_init):
        with self.assertLogs("escrow.services.collect", level="WARNING") as logs:
            txn = self._start()

        self.assertEqual(txn.status, "pending")
        self.assertEqual(txn.provider_reference, "")
        self.assertTrue(any("provider_reference" in line for line in logs.output))

    @patch(INIT)
    def test_concurrent_request_losing_the_slot_never_calls_the_provider(
        self, mock_init
    ):
        # Course réelle sur la contrainte unique : une autre requête a réservé le slot entre
        # la lecture (simulée vide ici) et l'INSERT de celle-ci.
        self._pending_collect(self.order)

        with patch(
            "escrow.services.collect.current_pending_collect", return_value=None
        ):
            with self.assertRaises(CollectAlreadyInProgress):
                self._start()

        mock_init.assert_not_called()
        self.assertEqual(self.order.transactions.filter(status="pending").count(), 1)

    @patch(INIT, side_effect=NotchPayError("refused"))
    def test_provider_refusal_releases_the_slot(self, mock_init):
        with self.assertRaises(CollectInitializationFailed):
            self._start()

        txn = self.order.transactions.get()
        self.assertEqual(txn.status, "failed")
        self.assertEqual(txn.raw_response, {"error": "initialize_payment_failed"})

    @override_settings(PAYMENT_PROVIDER="kpay", KPAY_ENABLED=False)
    @patch(INIT)
    def test_disabled_provider_releases_the_slot(self, mock_init):
        with self.assertRaises(CollectInitializationFailed):
            self._start()

        txn = self.order.transactions.get()
        self.assertEqual(txn.status, "failed")
        self.assertEqual(txn.raw_response, {"error": "payment_provider_unavailable"})
        mock_init.assert_not_called()
        self.assertFalse(
            PaymentTransaction.objects.filter(
                order=self.order, status="pending"
            ).exists()
        )
